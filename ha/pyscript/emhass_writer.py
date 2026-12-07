"""EMHASS writer: the plan drives the real Deye. Thin pyscript wrapper.

Every quarter hour (+20 s) the tick reads the mode, the nine lever entities
and the pack voltage, hands them with the plan archive to the native core
(emhasscore/writer.py, under task.executor), and in live mode writes the
ordered diff to the inverter with a 150 s readback per field. The tick
document goes to sensor.emhass_writer and /config/emhass/writer/<date>.jsonl;
sensor.emhass_writer_heartbeat is what the YAML dead man watches.

Modes (input_select.emhass_writer_mode): off (the baseline is enforced every
tick), dry (compile and publish the diff, write nothing except a restore still
pending from leaving live, which writes the baseline, never the plan), live
(write). A failed write never aborts the sequence and is retried next tick;
any failed write notifies (plant.json entities.notify). Without a plant.json,
or with input_boolean.emhass_writer_armed off, the writer never writes and
reads every mode as dry.

Services
  pyscript.emhass_writer_tick(restore=False)   one tick; restore=True also executes
                                               the writes when the mode is not live
                                               (a mode change, the startup baseline);
                                               in dry a restore writes the baseline,
                                               never the plan

The lever set (2026-10-21): input_boolean.emhass_writer_tou_levers off is
the amps writer (the discharge clamp holds and rates the pack), on the TOU
levers (program 6 SOC 100 with grid charging off holds, program 6 power rates a
sale, the SOC-floor kill is that hold, verified by a direct register read). Off,
every tick also publishes what the TOU levers would write (shadow_record,
shadow_diff), written nowhere.

Spec: an internal design note,
an internal design note
"""
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("emhass_core", "/config/pyscript_helpers/emhass_core.py")
core = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(core)

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ARCHIVE = "/config/emhass/plans"
WRITER_DIR = "/config/emhass/writer"
ANCHOR = WRITER_DIR + "/anchor.json"    # the real pack at the live switch; the settled chain re-anchors on it
MODE = "input_select.emhass_writer_mode"
ENTITIES = core.PLANT["entities"]
PACK_V = ENTITIES["batt_voltage"]
PACK_I = ENTITIES["batt_current"]   # + discharges; lets the writer compile at the loaded voltage
STATUS = "sensor.emhass_writer"
HEARTBEAT = "sensor.emhass_writer_heartbeat"
MEMORY = "sensor.emhass_writer_memory"   # the phantom guard's memory (recorder-excluded)
SOC = ENTITIES["soc"]
SOC_FLOOR = "input_number.emhass_soc_kill"   # fraction; the kill's own floor, under the planner's emhass_soc_min
PACK_TEMP_MEAN = "sensor.emhass_pack_temp_1h"   # the heat backstop reads the live 1 h mean, not the ramp's latch
HEAT_CUT_C = "input_number.emhass_heat_cut_c"
HEAT_CUT_KW = "input_number.emhass_heat_cut_kw"   # 0 = backstop off
NOTIFY = ENTITIES["notify"].split(".", 1)[-1]   # the notify service the writer's alerts go to
# No plant file: the writer never writes and the mode reads as dry. The
# reference plant's 240 A clamps must not reach an inverter whose pack nobody
# described (emhasscore/plant.py).
PLANT_SOURCE = core.plant.SOURCE
# The arming switch (emhass_writer.yaml): off, nothing is written in any mode.
ARMED = "input_boolean.emhass_writer_armed"
# The lever set (emhass_writer.yaml): off (or missing) = amps, on = TOU levers.
TOU_LEVERS = "input_boolean.emhass_writer_tou_levers"
# THE HOLD IS VERIFIED ON THE REGISTERS (2026-10-21 07:07): a write through the
# Solarman integration can report success and not land. The entity shows the
# new value at once (optimistic) and the next poll the old one; work_mode and
# program_6_power did not land that morning while the rest of the burst did. A
# normal field is corrected by the next tick (it diffs against the poll); a
# hold that must stop the pack now cannot wait 15 minutes or more (the guard
# holds a reverted read one tick, and a reverted switch restarts the 35-minute
# cap). So under the TOU levers, after a kill write, and after any write of
# the grid charging switch off while program 6 SOC stands at 50 or above (a
# grid charge into the hold: the switch alone stops it, review 2026-10-21),
# the tick reads the two registers that make the hold straight from the
# inverter (deye_p3.yaml: 0x0082 grid charging switch, 1 = on; 0x00AB program
# 6 SOC in %) and rewrites a mismatched field once, in write order. A read that
# fails or times out is "unverified" and rewrites nothing.
HOLD_REGISTERS = {"battery_grid_charging": 0x0082, "program_6_soc": 0x00AB}
HOLD_VERIFY_DELAY_S = 5           # let the Modbus write settle before the read
HOLD_READ_TIMEOUT_S = 10          # a hung read must not stall the tick
HOLD_SOC_PCT = 50.0               # program 6 SOC at or above this with the switch off is the hold
READBACK_S = 150                  # the "up to 2 minutes" allowance; the power moves within 30 s
POLL_S = 3
TZ = ZoneInfo(hass.config.time_zone)

_COUNTS = {"loaded": False, "counts": {}}
_NOTIFIED = {}                     # status -> last notify time; once per hour per status
_PENDING = {"restore": False}     # a restore begun on leaving live that has not fully read back yet
# The phantom guard's memory (what the writer believes stands, and the last raw
# read) lives in an HA entity, not in a module global. From 2026-09-29 22:30
# two copies of this file ran after a reload and took the ticks in turn, each
# with its own memory: every tick guarded against the write before last, and
# the 12:15 tick of 2026-09-30 skipped a planned grid charge. One entity is
# shared by every copy. It is gone after a restart, which reads as "no memory".
_CEIL = {"soc_floor": None, "heat": None}   # the SOC-floor and heat latches; None after a reload (decided without hysteresis)


def _now():
    return datetime.now(TZ)


def _get(entity_id):
    """state.get that reads a MISSING entity as None instead of raising
    NameError (review finding 2: an unloaded integration or a helper that is
    not there yet must not crash a tick)."""
    try:
        return state.get(entity_id)
    except Exception:
        return None


def _armed():
    return _get(ARMED) == "on"


def _levers():
    return "tou" if _get(TOU_LEVERS) == "on" else "amps"


def _mode():
    if PLANT_SOURCE is None or not _armed():
        return "dry"
    m = _get(MODE)
    return str(m) if m in ("off", "dry", "live") else "off"


def _num(entity_id, default):
    try:
        return float(state.get(entity_id))
    except Exception:
        return default


def _read(field):
    """One lever as the core wants it: bool for a switch, float for a number,
    str for a select, None when unavailable."""
    eid = core.WRITER_ENTITY_TOU[field]
    raw = _get(eid)
    if raw in (None, "unknown", "unavailable", ""):
        return None
    if eid.startswith("switch."):
        return raw == "on"
    if eid.startswith("number."):
        try:
            return float(raw)
        except Exception:
            return None
    return str(raw)


def _standing(levers):
    return {f: _read(f) for f in core.writer_fields(levers)}


def _write(field, value):
    """Write one lever and wait for the readback. Returns the latency in
    seconds, or None on a timeout (the core marks the tick degraded and the
    next tick retries, because the standing value still differs)."""
    eid = core.WRITER_ENTITY_TOU[field]
    dom = eid.split(".", 1)[0]
    if _read(field) is None:          # unavailable on entry: do not wait 150 s for a readback that cannot come
        log.warning(f"emhass writer: {field} is unavailable, write skipped")
        return None
    try:
        if dom == "switch":
            service.call("switch", "turn_on" if value else "turn_off", entity_id=eid)
        elif dom == "number":
            service.call("number", "set_value", entity_id=eid, value=float(value))
        elif dom == "select":
            service.call("select", "select_option", entity_id=eid, option=str(value))
    except Exception as e:           # one failed field must not abort the sequence (the YAML script has continue_on_error)
        log.warning(f"emhass writer: {field} -> {value!r} raised {e!r}")
        return None
    waited = 0
    while waited < READBACK_S:
        task.sleep(POLL_S)
        waited += POLL_S
        if core.same(_read(field), value):
            return waited
    log.warning(f"emhass writer: {field} -> {value!r} did not read back within {READBACK_S} s")
    return None


def _soc_floor():
    """(soc %, floor %) as the latch wants them, None when unavailable."""
    soc = _num(SOC, None)
    floor = _num(SOC_FLOOR, None)
    return soc, (floor * 100.0 if floor is not None else None)


def _heat_cut():
    """(1 h mean pack temperature, cut °C, cut kW), None when unavailable."""
    return _num(PACK_TEMP_MEAN, None), _num(HEAT_CUT_C, None), _num(HEAT_CUT_KW, None)


def _memory_load():
    """(standing, seen) from the memory entity; (None, {}) when it is missing or unreadable."""
    try:
        a = state.getattr(MEMORY) or {}
    except NameError:
        return None, {}
    st = a.get("standing")
    return (dict(st) if isinstance(st, dict) else None), dict(a.get("seen") or {})


def _memory_store(standing, seen, tick_ts):
    state.set(MEMORY, tick_ts, new_attributes={"friendly_name": "EMHASS writer guard memory",
                                               "icon": "mdi:memory", "standing": standing, "seen": seen})


def _publish(doc):
    attrs = {k: doc.get(k) for k in ("tick_ts", "plan_ts", "intent", "next_intent", "held", "record", "diff",
                                     "writes", "written", "failed", "write_counts", "status", "unavailable",
                                     "standing", "suspect", "ceilings", "safety_writes", "soc_floor", "heat_cut",
                                     "levers", "shadow_record", "shadow_diff")}
    for k in ("overrides", "hold_verify", "shadow_error"):           # only on a tick that has them
        if k in doc:
            attrs[k] = doc[k]
    attrs.update(friendly_name="EMHASS writer", icon="mdi:pencil-lock", armed=_armed(), plant=PLANT_SOURCE)
    state.set(STATUS, doc["mode"], new_attributes=attrs)
    state.set(HEARTBEAT, doc["tick_ts"], new_attributes={"friendly_name": "EMHASS writer heartbeat",
                                                          "icon": "mdi:heart-pulse"})


def _notify(status, doc, now):
    last = _NOTIFIED.get(status)
    if last is not None and now - last < timedelta(hours=1):
        return
    _NOTIFIED[status] = now
    service.call("notify", NOTIFY, title=f"EMHASS writer {status}",
                 message=f"mode {doc['mode']}, plan {doc.get('plan_ts')}, unavailable {doc.get('unavailable')}, "
                         f"failed {doc.get('failed')}. Inverter at baseline: {not doc['diff']}.")


@service(supports_response="optional")
def emhass_writer_tick(restore=False, yield_to_running=False):
    """One writer tick: compile the plan step in force, diff it against the Deye, write in live and off mode.
    restore: also execute the writes in dry mode (leaving live); a failed restore is retried every tick.
    yield_to_running: the cron tick gives way to a tick already writing (a mode change wins over it instead)."""
    task.unique("emhass_writer", kill_me=bool(yield_to_running))
    now = _now()
    mode = _mode()
    levers = _levers()
    tou = levers == "tou"
    if not _COUNTS["loaded"]:
        _COUNTS["counts"] = task.executor(core.last_counts, WRITER_DIR, now)
        _COUNTS["loaded"] = True
    step = task.executor(core.step_in_force, ARCHIVE, now) if mode != "off" else None
    raw = _standing(levers)
    # The phantom guard (core.guard_standing): a register that reads differently
    # from what the writer last saw, with no write of its own since, is held at
    # the remembered value for one tick. The Solarman settings block returns a
    # cycle of zeros now and then; a forced update does not re-poll it.
    mem_standing, mem_seen = _memory_load()
    standing, suspect = core.guard_standing(mem_standing, mem_seen, raw)
    if suspect:
        log.warning(f"emhass writer: suspect read held against memory {suspect}")
    tick_standing = standing
    if not tou:
        # The amps record never moves program 6 power, so it is read outside the
        # guard and its memory: a value a tou sale left standing (the flag turned
        # off) is taken back to 12 000 by the core, and the shadow reads it.
        tick_standing = dict(standing, program_6_power=_read("program_6_power"))
    # The ceilings (core.writer_ceilings) hold in every mode: the SOC-floor kill
    # holds the discharge clamp at 0 A (amps) or sets the TOU hold and program 6
    # power 12 000 (tou, an override: core.writer_overrides) while the real SOC
    # is under the floor. The heat backstop caps every battery current at the
    # cut power (amps), or the two charge currents and program 6 power (tou,
    # the discharge clamp stays at 240 A), while the 1 h mean pack temperature
    # is at or above the cut (released 1 °C under it). The shadow takes the
    # tou ceilings.
    soc, floor_pct = _soc_floor()
    was = _CEIL["soc_floor"]
    tripped = core.soc_floor_tripped(was, soc, floor_pct)
    _CEIL["soc_floor"] = tripped
    temp, cut_c, cut_kw = _heat_cut()
    heat_was = _CEIL["heat"]
    hot = core.heat_cut_tripped(heat_was, temp, cut_c)
    _CEIL["heat"] = hot
    pack_v = _num(PACK_V, None)
    heat_a = core.heat_cut_amps(cut_kw, pack_v) if hot else {}
    heat_tou = core.heat_cut_amps(cut_kw, pack_v, "tou") if hot else {}
    pack_i = _num(PACK_I, None)
    restoring = bool(restore) or _PENDING["restore"]
    tou_ceil = core.writer_ceilings(soc_floor_tripped=tripped, heat_cut_a=heat_tou, levers="tou")
    tou_over = core.writer_overrides(tripped)
    doc = task.executor(core.writer_tick, mode, tick_standing, step, pack_v, now, _COUNTS["counts"],
                        core.DEYE_CLAMP_DEADBAND_A, suspect, {"levers": "tou"} if tou else None,
                        tou_ceil if tou else core.writer_ceilings(soc_floor_tripped=tripped, heat_cut_a=heat_a),
                        pack_i, restoring, tou_over if tou else None)
    doc["levers"] = levers
    if not tou:
        # The shadow day (spec 2026-10-21 section 9): what the TOU levers would
        # write against the same registers, published and archived, never written.
        # A shadow that raises is logged and never stops the amps tick (review
        # 2026-10-21).
        try:
            doc.update(task.executor(core.writer_shadow, mode, tick_standing, step, pack_v, now, tou_ceil,
                                     tou_over, pack_i, restoring))
        except Exception as e:
            log.warning(f"emhass writer: the TOU shadow raised {e!r}; the amps tick goes on")
            doc["shadow_error"] = repr(e)
    doc["soc_floor"] = {"tripped": tripped, "soc": soc, "floor": floor_pct}
    doc["heat_cut"] = {"tripped": hot, "temp": temp, "cut_c": cut_c, "kw": cut_kw, "active": bool(heat_a)}
    if PLANT_SOURCE is None:
        log.warning("emhass writer: no plant.json found, nothing written (see emhasscore/plant.py)")
    elif not _armed():
        pass                               # disarmed: compile and publish, never write
    elif doc["writes"] and core.wants_writes(mode, restore=restore, pending=_PENDING["restore"]):
        results = []
        for f, v in doc["writes"]:
            results.append((f, v, _write(f, v)))
        doc = core.fold_writes(doc, results)
        _COUNTS["counts"] = doc["write_counts"]
        _PENDING["restore"] = bool(doc["failed"]) and mode != "live"      # retried next tick until it reads back
    elif doc["safety_writes"]:            # dry: only the writes that bring a field down to its ceiling
        doc = core.fold_writes(doc, [(f, v, _write(f, v)) for f, v in doc["safety_writes"]])
        _COUNTS["counts"] = doc["write_counts"]
    elif not doc["writes"]:
        _PENDING["restore"] = False
    if tou:
        want, cause = _hold_writes(doc, tripped)
        if want:
            doc["hold_verify"] = _verify_hold(want, cause, doc)
    believed, seen = core.guard_memory(raw, standing, doc["written"], doc["failed"])
    _memory_store(believed, seen, doc["tick_ts"])
    try:                                   # the previous tick's faults, before _publish replaces them
        prev = state.getattr(STATUS) or {}
    except NameError:
        prev = {}
    _publish(doc)
    task.executor(core.append_tick, WRITER_DIR, now, doc)
    if core.alert_due(doc, prev.get("failed"), prev.get("unavailable")):
        _notify(doc["status"], doc, now)
    if tripped and was is False and _armed():   # the drop only; the release is silent (2026-09-27); disarmed nothing was capped
        _notify_soc_floor(soc, floor_pct, mode, levers)
    if hot and heat_was is False and heat_a and _armed():
        _notify_heat_cut(temp, cut_c, cut_kw, mode)
    log.info(f"emhass writer: {doc['status']} mode {mode} intent {doc['intent']} -> {doc['next_intent']} "
             f"held {doc['held']} record {doc['record']} written {[w[0] for w in doc['written']]} failed {doc['failed']}")
    return {k: doc[k] for k in ("status", "intent", "next_intent", "held", "record", "written", "failed")}


def _notify_soc_floor(soc, floor_pct, mode, levers="amps"):
    until = f"{floor_pct + core.SOC_FLOOR_RELEASE_PTS:.0f} %"
    held = (f"TOU hold (program 6 SOC 100, grid charging off) until {until}." if levers == "tou"
            else f"Discharge clamp held at 0 A until {until}.")
    service.call("notify", NOTIFY, title="Battery SOC floor: discharge stopped",
                 message=f"SOC {soc} % against a floor of {floor_pct:.0f} % (writer {mode}). " + held)


def _solarman_device():
    """The Solarman device id of the inverter (the device of the program 6 SOC
    entity), None when the registry does not know it."""
    try:
        from homeassistant.helpers import entity_registry as er
        ent = er.async_get(hass).async_get(core.WRITER_ENTITY_TOU["program_6_soc"])
        return ent.device_id if ent else None
    except Exception as e:
        log.warning(f"emhass writer: no Solarman device for the kill check: {e!r}")
        return None


def _hold_writes(doc, tripped):
    """([field, value] in write order, cause) of the tick's hold writes to read
    back, ([], None) when there is nothing to check. "kill": the SOC-floor
    kill wrote the switch or program 6 SOC. "grid_charge_exit": the switch was
    written off while program 6 SOC stands at HOLD_SOC_PCT or above, so the
    switch alone stops the import. Attempted writes count, read back or not."""
    attempted = {}
    for f, v, _lat in doc["written"] + doc["failed"]:
        attempted[f] = v
    order = [f for f, _v in doc["writes"] if f in attempted and f in HOLD_REGISTERS]
    for f in attempted:                       # a write outside doc["writes"] (none today) still counts, after
        if f in HOLD_REGISTERS and f not in order:
            order.append(f)
    want = [[f, attempted[f]] for f in order]
    if not want:
        return [], None
    if tripped:
        return want, "kill"
    p6_up = attempted.get("program_6_soc")
    try:
        p6_up = float(p6_up) >= HOLD_SOC_PCT
    except Exception:
        p6_up = False
    if p6_up and not (doc.get("record") or {}).get("battery_grid_charging"):
        # THE HOLD ENTRY (re-review 2026-10-21): program 6 SOC raised to the hold
        # on a record without a grid charge. If the switch that reads off is
        # really on (a phantom-held revert) that 100 is a grid charge, so the
        # switch register is read back too, written or not, the switch first.
        sw = [["battery_grid_charging", False]] if "battery_grid_charging" not in attempted else []
        return sw + want, "hold_entry"
    if attempted.get("battery_grid_charging") is False:
        p6 = attempted.get("program_6_soc", (doc.get("standing") or {}).get("program_6_soc"))
        try:
            if float(p6) >= HOLD_SOC_PCT:
                return want, "grid_charge_exit"
        except Exception:
            return want, "grid_charge_exit"   # program 6 SOC unknown: read it back
    return [], None


def _read_block(device, lo, n):
    return service.call("solarman", "read_holding_registers", blocking=True, return_response=True,
                        device=device, address=lo, count=n)


def _read_hold_registers(device):
    """{field: raw register value} straight from the inverter (one block read
    0x0082..0x00AB), None when the read fails or does not answer within
    HOLD_READ_TIMEOUT_S (the call runs in its own task, cancelled then)."""
    lo = min(HOLD_REGISTERS.values())
    n = max(HOLD_REGISTERS.values()) - lo + 1
    try:
        t = task.create(_read_block, device, lo, n)
        done, pending = task.wait({t}, timeout=HOLD_READ_TIMEOUT_S)
        if t in pending:
            task.cancel(t)
            log.warning(f"emhass writer: the hold register read did not answer within {HOLD_READ_TIMEOUT_S} s")
            return None
        r = t.result()
    except Exception as e:
        log.warning(f"emhass writer: the hold register read raised {e!r}")
        return None
    if not isinstance(r, dict):
        return None
    out = {}
    for f, a in HOLD_REGISTERS.items():
        v = r.get(a, r.get(str(a)))
        try:
            out[f] = int(v)
        except Exception:
            out[f] = None
    return out


def _hold_mismatch(read, want):
    """[field, register, expected] for every hold field whose register does not
    hold the written value (a switch reads 1 on, 0 off)."""
    out = []
    for f, v in want:
        exp = (1 if v else 0) if isinstance(v, bool) else int(round(float(v)))
        got = read.get(f)
        if got != exp:
            out.append([f, got, exp])
    return out


def _verify_hold(want, cause, doc):
    """Read the hold back from the registers after its writes and rewrite a
    field that did not land, once, in write order (the switch before program
    6 SOC). A read that fails is "unverified" and rewrites nothing. Returns
    what the tick archives; status landed, landed_after_retry, did_not_land,
    unverified or no_device."""
    res = {"cause": cause, "want": want, "read": None, "mismatch": [], "retried": [], "after": None,
           "status": "landed"}
    device = _solarman_device()
    if device is None:
        res["status"] = "no_device"
        return res
    task.sleep(HOLD_VERIFY_DELAY_S)
    res["read"] = _read_hold_registers(device)
    if res["read"] is None:
        res["status"] = "unverified"
        log.warning(f"emhass writer: the hold ({cause}) could not be read back from the registers; "
                    f"nothing rewritten, the next tick diffs again")
        return res
    res["mismatch"] = _hold_mismatch(res["read"], want)
    if not res["mismatch"]:
        return res
    log.warning(f"emhass writer: the hold ({cause}) did not land on the inverter registers {res['mismatch']} "
                f"(field, register, expected), rewriting once")
    values = {f: v for f, v in want}
    counts = dict(doc.get("write_counts") or {})
    for f in [m[0] for m in res["mismatch"]]:          # want is in write order: the switch before program 6 SOC
        res["retried"].append([f, values[f], _write(f, values[f])])
        counts[f] = int(counts.get(f, 0)) + 1
    doc["write_counts"] = counts
    _COUNTS["counts"] = counts
    task.sleep(HOLD_VERIFY_DELAY_S)
    res["after"] = _read_hold_registers(device)
    if res["after"] is None:
        res["status"] = "unverified"
        log.warning(f"emhass writer: the hold ({cause}) retry could not be read back from the registers")
        return res
    still = _hold_mismatch(res["after"], [[f, values[f]] for f, _g, _e in res["mismatch"]])
    if not still:
        res["status"] = "landed_after_retry"
        return res
    res["status"] = "did_not_land"
    log.error(f"emhass writer: the hold ({cause}) still did not land after the retry {still}")
    service.call("notify", NOTIFY, title="Battery hold did not land",
                 message=f"Program 6 SOC / grid charging read back {still} (field, register, expected) "
                         f"after a retry ({cause}). The next tick writes again. Check the inverter.")
    return res


def _notify_heat_cut(temp, cut_c, cut_kw, mode):
    service.call("notify", NOTIFY, title="Battery heat backstop: power capped",
                 message=f"Pack {temp} °C (1 h mean) at or above the {cut_c:.1f} °C cut (writer {mode}). "
                         f"Charge and discharge capped at {cut_kw:.1f} kW until {cut_c - core.HEAT_CUT_RELEASE_C:.1f} °C.")


@state_trigger(f"{PACK_TEMP_MEAN}")
def _emhass_writer_heat(value=None, **kwargs):
    # A crossing of the cut acts now, not at the next quarter hour (the SOC-floor pattern).
    temp, cut_c, _kw = _heat_cut()
    if _CEIL["heat"] is None:
        # As the SOC floor: already over the cut after a reload ticks now.
        if core.heat_cut_tripped(None, temp, cut_c):
            emhass_writer_tick(yield_to_running=True)
        return
    if core.heat_cut_tripped(_CEIL["heat"], temp, cut_c) != _CEIL["heat"]:
        emhass_writer_tick(yield_to_running=True)


@state_trigger(f"{SOC}")
def _emhass_writer_soc(value=None, **kwargs):
    # A SOC crossing acts now, not at the next quarter hour. Only a tick whose
    # latch would change runs, so the SOC's own updates cost no writes.
    soc, floor_pct = _soc_floor()
    if _CEIL["soc_floor"] is None:
        # After a reload the latch is unset until a tick sets it. A SOC already
        # under the floor ticks now (2026-12-04: a reload at 19:04 left a
        # planned export running at 3,6 % against a 4 % floor until the 19:15
        # cron); above the floor the next cron tick sets the latch.
        if core.soc_floor_tripped(None, soc, floor_pct):
            emhass_writer_tick(yield_to_running=True)
        return
    if core.soc_floor_tripped(_CEIL["soc_floor"], soc, floor_pct) != _CEIL["soc_floor"]:
        emhass_writer_tick(yield_to_running=True)


@time_trigger("cron(0,15,30,45 * * * *)")
def _emhass_writer_cron():
    task.sleep(20)                 # the plan refresh at :13 and :43 is in force from the boundary
    emhass_writer_tick(yield_to_running=True)   # never cut a restore in flight (review finding 3)


@state_trigger(f"{MODE}")
def _emhass_writer_mode(value=None, old_value=None, **kwargs):
    # Leaving live restores the baseline (and keeps retrying in dry until it
    # reads back); an off tick enforces the baseline every time anyway.
    if old_value == "live" and value != "live":
        _PENDING["restore"] = True
    # Only a real switch from off or dry drops the anchor. After a restart the
    # helper is restored from unknown to live and this trigger fires too; that
    # is not a switch, and overwriting the anchor would move the settled
    # chain's reset point to the restart (12:41 on go-live day, seen live).
    if value == "live" and old_value in ("off", "dry"):
        soc = _num(SOC, None)
        if soc is not None:            # the scoreboard's virtual pack re-anchors here (spec 3.6)
            task.executor(core.write_anchor, ANCHOR, _now(), soc)
            log.info(f"emhass writer: live anchor written at {soc} %")
    emhass_writer_tick(restore=(old_value == "live"))


@time_trigger("startup")
def _emhass_writer_startup():
    # The heartbeat does not survive a restart, and the dead man reads a
    # missing heartbeat as infinitely old: a sale standing across a restart
    # would be taken down at the next 5-minute check, three minutes before
    # this tick could vouch for it. pyscript is alive from here, so say so.
    state.set(HEARTBEAT, _now().isoformat(timespec="seconds"),
              new_attributes={"friendly_name": "EMHASS writer heartbeat", "icon": "mdi:heart-pulse",
                              "startup": True})
    task.sleep(180)                # 60 s after the shadow rehydrate (120 s)
    emhass_writer_tick()
