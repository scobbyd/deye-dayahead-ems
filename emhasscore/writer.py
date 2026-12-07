"""The writer: the plan step in force compiled into the register record and
diffed against what stands on the real Deye. Pure functions only; the pyscript
wrapper (pyscript/emhass_writer.py) reads entities, calls these, and writes.

Spec: an internal design note. Measured
semantics: an internal design note."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from .grid import _parse_ts, STEP_MIN
from .deye import (clamp_write, deye_command, DEYE_BASELINE, DEYE_CLAMP_DEADBAND_A, DEYE_CURRENT_MAX_A,
                   DEYE_CHARGE_SHORT_A, DEYE_CURRENT_QUANT_A, DEYE_DISCHARGE_DEADBAND_A,
                   DEYE_DISCHARGE_SHORT_ICPT_A, DEYE_DISCHARGE_SHORT_KNEE_A, DEYE_DISCHARGE_SHORT_SLOPE,
                   DEYE_GRID_CHARGE_DEADBAND_A, DEYE_GRID_CHARGE_GAIN, DEYE_HOLD_SOC_PCT, DEYE_PACK_R_OHM,
                   DEYE_PACK_V, DEYE_PROGRAM_POWER_A, DEYE_PROGRAM_POWER_B, DEYE_PROGRAM_POWER_DEADBAND_W,
                   DEYE_PROGRAM_POWER_MAX_W, DEYE_PROGRAM_POWER_OFFSET_W, DEYE_TIER, DEYE_TIER_TOU, LEVERS,
                   DEYE_BATT_DEADBAND_W, DEYE_GRID_DEADBAND_W, loaded_voltage, quantise_amps, setpoint_write)
from .archive import ARCHIVE_REACH, iter_organic_plans
from .objective import bus_to_port_w, ETA_D
from .plant import PLANT


# The plan refreshes at :13, :28, :43 and :58 and a tick runs at :00, :15, :30
# and :45 (+20 s). plan_ts is the solve START, so the :13 plan is 47 min 20 s
# old at the :00:20 tick when the :28, :43 and :58 solves are all lost
# (Infeasible, add-on timeout): 60 minutes tolerates three missed refreshes in
# a row (review 2026-09-26, when the refresh was :13 and :43 and 45 did not
# survive one miss), and older than that the writer holds the baseline.
WRITER_STALE_MIN = 60.0


def _plan_bus_etas(doc: dict) -> tuple[float, float] | None:
    """(eta_c, eta_d) the plan's own solve posted, so the writer turns the bus
    into the port with the physics the plan was solved on; None for a payload
    without them (a plan archived before 2026-09-30, where P_batt is the port)."""
    pay = doc.get("payload") or {}
    if "battery_charge_efficiency" not in pay:
        return None
    return (float(pay["battery_charge_efficiency"]), float(pay.get("battery_discharge_efficiency", ETA_D)))


def step_in_force(archive_dir: str, now: datetime, stale_min: float = WRITER_STALE_MIN) -> dict | None:
    """The row at `now` and the row after it, from the newest organic plan whose
    horizon covers `now`, or None when no plan does. Replays and failed solves
    are not the chain (iter_organic_plans), and a plan solved after `now` is
    not in force yet. Index arithmetic goes through UTC (the DST fold)."""
    now_utc = now.astimezone(timezone.utc)
    for doc in iter_organic_plans(archive_dir, since=now - ARCHIVE_REACH, until=now):
        t0 = _parse_ts(doc["t0"]).astimezone(timezone.utc)
        n = int(doc.get("n") or 0)
        i = int((now_utc - t0).total_seconds() // (STEP_MIN * 60))
        if i < 0 or i >= n:
            continue
        rows = doc["rows"]
        cuts = doc.get("micro_cut") or []
        age = now_utc - _parse_ts(doc["plan_ts"]).astimezone(timezone.utc)
        return {"plan_ts": doc["plan_ts"], "t0": doc["t0"], "n": n, "index": i,
                "row": rows[i], "next_row": rows[i + 1] if i + 1 < n else None,
                "micro_cut": bool(cuts[i]) if i < len(cuts) else False,
                "next_micro_cut": bool(cuts[i + 1]) if i + 1 < len(cuts) else False,
                "rows": rows, "cuts": [bool(cuts[j]) if j < len(cuts) else False for j in range(n)],
                "etas": _plan_bus_etas(doc),
                "p_max_w": _as_float((doc.get("knobs") or {}).get("batt_power_max_w")),
                "stale": age > timedelta(minutes=float(stale_min))}
    return None


# The registers the writer never touches. They stay at the baseline so the
# discharge clamp is the only pack lever on a sale (a sell setpoint or a TOU
# power below nameplate would silently cap it, measured 2026-09-25).
WRITER_NEVER = ("energy_pattern", "zero_export_power", "export_surplus_power", "program_6_power")


# ENTRY ORDER: wasteful, then costly, then dangerous; within the dangerous
# tier the cap, the permission, and the TOU command last, so a grid charge
# starts only when everything else already stands. A dead controller that
# stops mid-sequence has set nothing that spends money.
WRITER_FIELDS = ("export_surplus", "battery_max_charging_current", "battery_max_discharging_current",
                 "microinverter_export_cut_off", "work_mode", "grid_peak_shaving",
                 "battery_grid_charging_current", "battery_grid_charging", "program_6_soc")


# RESTORE ORDER: the TOU command and the permission first (either one alone
# stops the import), then the cap; then the sale (work mode before peak
# shaving); then the wasteful fields. An interrupted restore has stopped the
# spending before it stopped the waste.
RESTORE_ORDER = ("program_6_soc", "battery_grid_charging", "battery_grid_charging_current",
                 "work_mode", "grid_peak_shaving",
                 "export_surplus", "battery_max_charging_current", "battery_max_discharging_current",
                 "microinverter_export_cut_off")


# record field -> the Solarman entity (deye_p3 profile). The go-live harness
# keeps the same map in an internal tool; a test pins them equal.
WRITER_ENTITY = {f: PLANT["writer_entities"][f] for f in WRITER_FIELDS}


# THE TOU LEVERS' TABLES (2026-10-21, spec 2026-10-21 section 2). Program 6
# power leaves the never list: it is the sale's rate. Entry: it stands before
# Export First opens the sale, as the discharge clamp does on amps. Restore: it
# goes back to 12 000 only after the sale is closed (work mode and peak shaving
# first), so a restore cut between the two leaves Zero Export with peak shaving
# on, which cannot sell from the pack. The amps tables above are these without
# program 6 power, in the same relative order (a test pins it), so order_writes
# reads these for both lever sets.
WRITER_NEVER_TOU = ("energy_pattern", "zero_export_power", "export_surplus_power")


WRITER_FIELDS_TOU = ("export_surplus", "battery_max_charging_current", "battery_max_discharging_current",
                     "program_6_power", "microinverter_export_cut_off", "work_mode", "grid_peak_shaving",
                     "battery_grid_charging_current", "battery_grid_charging", "program_6_soc")


RESTORE_ORDER_TOU = ("program_6_soc", "battery_grid_charging", "battery_grid_charging_current",
                     "work_mode", "grid_peak_shaving",
                     "export_surplus", "battery_max_charging_current", "program_6_power",
                     "battery_max_discharging_current", "microinverter_export_cut_off")


WRITER_ENTITY_TOU = {f: PLANT["writer_entities"][f] for f in WRITER_FIELDS_TOU}


def writer_fields(levers: str = "amps") -> tuple:
    """The writer fields of a lever set (deye.LEVERS)."""
    if levers not in LEVERS:
        raise ValueError(f"levers {levers!r}: not one of {LEVERS}")
    return WRITER_FIELDS_TOU if levers == "tou" else WRITER_FIELDS


def _as_bool(v) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in ("on", "true", "1")


def _as_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def same(standing, wanted) -> bool:
    """Whether what stands is what the record wants. Switches read back as
    "on"/"off", numbers as strings; a current register resolves to 1 A, so
    anything within half an amp is the same value. None (unavailable) is
    never the same, so it is always a write."""
    if standing is None:
        return False
    if isinstance(wanted, bool):
        return _as_bool(standing) is wanted
    if isinstance(wanted, (int, float)):
        s = _as_float(standing)
        return s is not None and abs(s - float(wanted)) < 0.5
    return str(standing) == str(wanted)


CURRENT_FIELDS = ("battery_max_charging_current", "battery_max_discharging_current",
                  "battery_grid_charging_current")


def calibrate_amps(a: float, field: str = "battery_max_discharging_current") -> float:
    """The register value on `field` that DELIVERS `a` (the inverse of
    deye_delivered_a), rounded to the register's 1 A. 0 A (hold the pack) and
    the nameplate are not currents to deliver and pass through; the result
    never exceeds nameplate."""
    a = float(a)
    if a <= 0.0 or a >= DEYE_CURRENT_MAX_A:
        return a
    if field == "battery_max_discharging_current":
        knee_short = DEYE_DISCHARGE_SHORT_SLOPE * DEYE_DISCHARGE_SHORT_KNEE_A - DEYE_DISCHARGE_SHORT_ICPT_A
        if a >= DEYE_DISCHARGE_SHORT_KNEE_A - knee_short:
            reg = a + knee_short
        else:
            reg = max(a, (a - DEYE_DISCHARGE_SHORT_ICPT_A) / (1.0 - DEYE_DISCHARGE_SHORT_SLOPE))
    elif field == "battery_grid_charging_current":
        reg = a / DEYE_GRID_CHARGE_GAIN
    else:
        reg = a + DEYE_CHARGE_SHORT_A
    return min(float(round(reg)), DEYE_CURRENT_MAX_A)


def calibrate_program_power(port_w: float) -> float:
    """The program 6 power setting that lets the plan's PORT power `port_w` out
    (the inverse of deye.program_power_port_w): port - (offset + a P + b P^2),
    P the port in kW, to the watt. 0 W and the 12 000 W register maximum (the
    baseline, and a full-power step) pass through; the result is never under 0
    nor above the maximum (a 12 330 W knob asks for more than the register
    holds, which is the full-power step anyway)."""
    w = float(port_w)
    if w <= 0.0:
        return 0.0
    if abs(w - DEYE_PROGRAM_POWER_MAX_W) < 0.5:
        return DEYE_PROGRAM_POWER_MAX_W
    p = w / 1000.0
    s = w - (DEYE_PROGRAM_POWER_OFFSET_W + DEYE_PROGRAM_POWER_A * p + DEYE_PROGRAM_POWER_B * p * p)
    return float(min(max(round(s), 0.0), DEYE_PROGRAM_POWER_MAX_W))


# The write budget knobs (handoff 2026-09-26). The defaults ARE today's
# behaviour; an internal tool sweeps candidates over the plan and
# the site picks the values, which then move into the deye.py constants.
WRITER_KNOBS = {"charge_deadband_a": DEYE_CLAMP_DEADBAND_A, "discharge_deadband_a": DEYE_DISCHARGE_DEADBAND_A,
                "grid_deadband_a": DEYE_GRID_CHARGE_DEADBAND_A, "quant_a": DEYE_CURRENT_QUANT_A,
                "segment_mean": False}


# The TOU lever set (2026-10-21): knobs={"levers": "tou"} selects it, and
# the sale's deadband is in W on program 6 power. The amps knobs above stay as
# they are, so "amps" (or no levers key) is today's writer byte for byte.
WRITER_KNOBS_TOU = dict(WRITER_KNOBS, levers="tou", program_power_deadband_w=DEYE_PROGRAM_POWER_DEADBAND_W)


def _knobs(knobs: dict | None) -> dict:
    base = WRITER_KNOBS_TOU if (knobs or {}).get("levers") == "tou" else WRITER_KNOBS
    return dict(base, **(knobs or {}))


def _levers(k: dict) -> str:
    lv = k.get("levers", "amps")
    if lv not in LEVERS:
        raise ValueError(f"levers {lv!r}: not one of {LEVERS}")
    return lv


def quantise_record(cmd: dict, step_a: float) -> dict:
    """The record's currents on the quantisation grid: UP for the grid charge
    and the clamp that caps it (a charge that must land), DOWN for the
    discharge clamp and the plateau clamp (ceilings)."""
    if float(step_a) <= 1.0:
        return cmd
    grid = bool(cmd.get("battery_grid_charging"))
    cmd["battery_grid_charging_current"] = quantise_amps(cmd["battery_grid_charging_current"], step_a, up=True)
    cmd["battery_max_charging_current"] = quantise_amps(cmd["battery_max_charging_current"], step_a, up=grid)
    cmd["battery_max_discharging_current"] = quantise_amps(cmd["battery_max_discharging_current"], step_a, up=False)
    return cmd


# The intents whose currents the segment mean replaces: a sale's discharge
# clamp, a grid charge's current and cap. A self-balance plateau keeps its own
# per-step clamp (the margin and the charge deadband already cover it), and
# pv_export has no current to average.
SEGMENT_MEAN_INTENTS = {"export": ("battery_max_discharging_current",),
                        "self_supply": ("battery_max_discharging_current",),
                        "grid_charge": ("battery_grid_charging_current", "battery_max_charging_current")}


# Under the TOU levers a sale's rate is program 6 power (in W, the plan's port
# power before calibration), so that is what a run averages.
SEGMENT_MEAN_INTENTS_TOU = dict(SEGMENT_MEAN_INTENTS, export=("program_6_power",), self_supply=("program_6_power",))


def segment_of(intents: list, i: int) -> tuple[int, int]:
    """[start, end) of the run of the same intent around index i."""
    a = i
    while a > 0 and intents[a - 1] == intents[i]:
        a -= 1
    b = i + 1
    while b < len(intents) and intents[b] == intents[i]:
        b += 1
    return a, b


# A FULL-POWER STEP TAKES THE NAMEPLATE (2026-10-02). On 2 October the
# plan sold at the 12 kW knob from 18:30 to 19:30; at the measured voltage
# that came to 233-235 A, and the 20 A deadband held the 216 A of an earlier
# step for the whole run, ~0,9 kW short at the day's best price. A step at
# the knob is not a current to track but "everything the pack has": its
# setpoint goes to the nameplate, one write for the run however the voltage
# sags, and writer_diff moves TO the nameplate through any deadband (down from
# it through the deadband, the site 2026-10-03).
# The register delivers ~236 A there, a few % over the knob; the next solve
# starts from the real SOC. The heat ceiling still caps it. A plan archived
# without the knob compiles as before. Only the two SETPOINTS: a full-power
# solar charge already compiles to the nameplate (the margin is +20 %), and a
# grid charge lifts its clamp to it.
FULL_POWER_FRAC = 0.99      # the port power at the bound is the knob to ~10 W (solver slack)
FULL_POWER_FIELD = {"export": "battery_max_discharging_current",
                    "self_supply": "battery_max_discharging_current",
                    "grid_charge": "battery_grid_charging_current"}


# Under the TOU levers a full-power sale writes program 6 power 12 000, the
# register maximum the writer uses (spec section 7 F4: whether 12 000 reaches
# the 12,33 kW port ceiling is being measured). The grid charge is unchanged.
FULL_POWER_FIELD_TOU = dict(FULL_POWER_FIELD, export="program_6_power", self_supply="program_6_power")
FULL_POWER_TOP = {"program_6_power": DEYE_PROGRAM_POWER_MAX_W}


def compile_step(step: dict, pack_v: float | None, margin: bool = True,
                 knobs: dict | None = None, pack_i: float | None = None) -> tuple[dict, dict | None]:
    """The step in force and the step after it, each through deye_command with
    the writer's margin, the current fields calibrated for the register's
    offset and put on the knobs' quantisation grid. pack_v None (sensor
    unavailable) compiles at nominal.

    With the segment_mean knob (lever 5 of the write budget, 2026-09-26) a run
    of steps with one intent is written ONCE, at the mean of the run's
    currents: the plan's power is a sawtooth quarter by quarter (the LP
    follows the 15-minute price shape), so a deadband saves little, while the
    energy of the run at its mean is the same energy. The run is anchored at
    its start through the plan's own rows (`rows`, `index`), so every tick in
    it computes the same value; a refresh that moves the mean goes through the
    deadbands like any other change.

    With the measured pack current `pack_i` (plan sign, + discharges) each row
    compiles at the port voltage its own power will pull (loaded_voltage from
    the open-circuit voltage pack_v + R * pack_i), so the pack delivers the
    plan's watts rather than the watts at whatever the voltage read at the
    tick. Without it (offline callers, tests) pack_v is used as is.

    The `levers` knob "tou" (2026-10-21) compiles the TOU records: the
    sale's program 6 power goes through calibrate_program_power, the
    loaded voltage no longer touches it (it is in W)."""
    v = float(pack_v) if pack_v else DEYE_PACK_V
    v_oc = v + DEYE_PACK_R_OHM * float(pack_i) if (pack_v and pack_i is not None) else None
    k = _knobs(knobs)
    levers = _levers(k)
    tou = levers == "tou"
    full_field = FULL_POWER_FIELD_TOU if tou else FULL_POWER_FIELD
    p_max = step.get("p_max_w")

    def raw(row, cut):
        sell = row.get("unit_prod_price")
        soc = row.get("SOC_opt")          # the plan's SOC after the step, a fraction; drives the export rule
        p_batt = float(row["P_batt"])
        if step.get("etas"):
            # P_batt is the DC bus; the pack moves the port power that puts the
            # PLANNED cell power through the cells, so the SOC follows the plan
            # and the quadratic loss lands on the grid, where the stress cost
            # already prices it, with the etas the plan was solved on. A step
            # without them (a plan from before 2026-09-30) planned the port.
            p_batt = bus_to_port_w(p_batt, *step["etas"])
        v_row = loaded_voltage(v_oc, p_batt) if v_oc is not None else v
        cmd = deye_command(float(row["P_grid"]), p_batt, v_row, micro_cut=bool(cut),
                           pv_curtail_w=float(row.get("P_PV_curtailment") or 0.0),
                           sell=float(sell) if sell is not None else None, margin=margin,
                           soc_pct=float(soc) * 100.0 if soc is not None else None, levers=levers)
        f = full_field.get(cmd["intent"])
        if f and p_max and abs(p_batt) >= FULL_POWER_FRAC * p_max:
            cmd[f] = FULL_POWER_TOP.get(f, DEYE_CURRENT_MAX_A)
        return cmd

    def finish(cmd):
        for f in CURRENT_FIELDS:
            cmd[f] = calibrate_amps(cmd[f], f)
        if tou:
            cmd["program_6_power"] = calibrate_program_power(cmd["program_6_power"])
        return quantise_record(cmd, k["quant_a"])

    cur = raw(step["row"], step.get("micro_cut"))
    nxt = raw(step["next_row"], step.get("next_micro_cut")) if step.get("next_row") else None
    rows = step.get("rows")
    if k.get("segment_mean") and rows and step.get("index") is not None:
        cuts = step.get("cuts") or [False] * len(rows)
        cmds = [raw(r, cuts[j] if j < len(cuts) else False) for j, r in enumerate(rows)]
        intents = [c["intent"] for c in cmds]
        i = int(step["index"])
        a, b = segment_of(intents, i)
        fields = (SEGMENT_MEAN_INTENTS_TOU if tou else SEGMENT_MEAN_INTENTS).get(intents[i], ())
        if b - a > 1 and fields:
            for f in fields:
                mean = round(sum(float(cmds[j][f]) for j in range(a, b)) / (b - a))
                cur[f] = float(mean)
                if nxt is not None and i + 1 < b:
                    nxt[f] = float(mean)
    return finish(cur), (finish(nxt) if nxt is not None else None)


def baseline_record(levers: str = "amps") -> dict:
    rec = dict(DEYE_BASELINE)
    rec["intent"] = "baseline"
    rec["tier"] = DEYE_TIER_TOU if levers == "tou" else DEYE_TIER
    return rec


# THE TRADE FLOOR (2026-10-03), in place of the hold rule. The hold rule
# wrote the baseline for every step whose NEXT step had another intent: the last
# quarter of every run and every single-step trade, 7-10 kW ones included (the
# 09:00 sale of 10-03 at 7,5 kW ran as baseline and charged 2,2 kW from the sun;
# 85 quarters, ~76 kWh of planned grid charges and sales in the first live
# week). Every step is now written, except a small trade: a sale or a grid
# charge under TRADE_FLOOR_A is not worth a mode switch, so what stands stays.
# A small trade that continues a standing trade of its own kind is written
# (the deadbands decide); a small trade against a standing trade of the other
# kind, or after a standing grid charge, goes to the idle record (pack at 0 A,
# the house on the grid), so a grid charge never outlives the plan's charge.
# The baseline is never used as a "do nothing": it is "live from battery".
TRADE_FLOOR_A = 60.0


TRADE_FLOOR_FIELD = {"export": "battery_max_discharging_current", "grid_charge": "battery_grid_charging_current"}


# Under the TOU levers the sale's floor is a power on program 6 power (
# 2026-10-21, spec 2.3): 3 000 W, the 60 A floor at ~51 V, so the same small
# sales stay unwritten. The setting is the AC side (calibrate_program_power),
# ~150 W under the port at 3 kW, so the floor sits a little higher in port
# power than 60 A did: a ~3,15 kW port sale is the smallest one written. The
# grid charge keeps 60 A on its current.
TRADE_FLOOR_W = 3000.0


TRADE_FLOOR_FIELD_TOU = {"export": "program_6_power", "grid_charge": "battery_grid_charging_current"}
TRADE_FLOOR_TOU = {"program_6_power": TRADE_FLOOR_W}


# THE SLOW NIGHT CHARGE (2026-11-21). The plan of 21 November charged
# 13 kWh from 23:30 to 07:45 at 0,6-2,5 kW, 12-49 A a quarter: every step was
# under the 60 A floor, so the writer held all of them and the pack did not
# charge. A grid charge under the floor is written when the run it starts
# needs GRID_RUN_FLOOR_KWH or more (the plan's consecutive grid-charge
# quarters from this one on, 2 kWh = one hour at 2 kW), or when a grid charge
# already stands. Its current goes up to GRID_RUN_MIN_A (~2 kW at 51 V): the
# pack charges a little faster than the plan, the run ends at the first
# quarter without a charge, and the next solve starts from the real SOC. A
# short small charge with no charge standing is still held.
GRID_RUN_FLOOR_KWH = 2.0
GRID_RUN_MIN_A = 40.0


def _row_grid_charge(row: dict) -> bool:
    """deye_command's grid_charge test on a plan row (P_batt + discharges, P_grid + imports)."""
    return float(row["P_batt"]) < -DEYE_BATT_DEADBAND_W and float(row["P_grid"]) > DEYE_GRID_DEADBAND_W


def grid_run_kwh(step: dict | None) -> float:
    """The energy (kWh, the plan's P_batt) of the run of grid-charge quarters
    that starts at the step in force; 0 when the step is no grid charge or
    the plan's rows are missing."""
    rows = (step or {}).get("rows")
    i = (step or {}).get("index")
    if not rows or i is None:
        return 0.0
    kwh = 0.0
    for row in rows[int(i):]:
        if not _row_grid_charge(row):
            break
        kwh += -float(row["P_batt"]) * STEP_MIN / 60.0 / 1000.0
    return kwh


def standing_trade(standing: dict) -> str | None:
    """The trade a standing record carries: 'grid_charge' (grid charging on),
    'export' (Export First), else None."""
    if _as_bool(standing.get("battery_grid_charging")):
        return "grid_charge"
    if str(standing.get("work_mode")) == "Export First":
        return "export"
    return None


def idle_record(levers: str = "amps") -> dict:
    """The pack held and the house on the grid (the pv_export record): 0 A both
    ways on amps, the TOU hold (program 6 SOC 100, switch off) on tou."""
    return deye_command(0.0, 0.0, levers=levers)


def trade_floor(cmd: dict, standing: dict, floor_a: float = TRADE_FLOOR_A,
                levers: str = "amps", run_kwh: float = 0.0) -> tuple[dict, bool]:
    """(record, skipped): the compiled step, or for a small trade the record
    that stands (or idle, see above). `skipped` is True when the step's own
    record is not the one written. On tou the sale's floor is TRADE_FLOOR_W
    on program 6 power. `run_kwh` (grid_run_kwh) lets a small grid charge
    through at GRID_RUN_MIN_A or more (the slow night charge, above)."""
    tou = levers == "tou"
    f = (TRADE_FLOOR_FIELD_TOU if tou else TRADE_FLOOR_FIELD).get(cmd.get("intent"))
    floor = TRADE_FLOOR_TOU.get(f, floor_a) if tou else floor_a
    if f is None or float(cmd[f]) >= float(floor):
        return cmd, False
    st = standing_trade(standing)
    if cmd["intent"] == "grid_charge" and (st == "grid_charge" or float(run_kwh) >= GRID_RUN_FLOOR_KWH):
        cmd = dict(cmd)
        cmd[f] = max(float(cmd[f]), GRID_RUN_MIN_A)
        return cmd, False
    if st == cmd["intent"]:
        return cmd, False
    if st is not None:
        return idle_record(levers), True
    kept = {fld: standing.get(fld) for fld in writer_fields(levers)}
    if tou and _as_float(kept.get("battery_max_discharging_current")) == 0.0:
        # A 0 A CLAMP IS NEVER KEPT UNDER THE TOU LEVERS (review 2026-10-21): it
        # is an amps hold (the idle record, the flag-off backstop) left standing
        # when the flag went on. What stands was a hold, so it is kept as the
        # TOU hold, the whole idle record: the clamp back to the 240 A limiter,
        # program 6 SOC 100, and the switch off with the grid current at 0, so
        # a grid current left standing under a switch that only READS off (a
        # phantom-held revert) cannot turn the 100 into a grid charge. Only
        # reached with no trade standing (standing_trade None: the switch off).
        kept = {fld: v for fld, v in idle_record(levers).items() if fld in WRITER_FIELDS_TOU}
    elif tou and not same(kept.get("battery_max_discharging_current"), DEYE_CURRENT_MAX_A):
        # ANY OTHER CLAMP UNDER 240 IS NOT KEPT EITHER (coordinator 2026-10-21):
        # under the TOU levers the clamp is a limiter only and stands at 240 A
        # (no heat cut, no kill, no sale holds it lower). A 115 A left by an
        # amps heat cut, or an amps sale's clamp, when the flag went on goes
        # back to 240; the rest of what stands is kept.
        kept["battery_max_discharging_current"] = DEYE_CURRENT_MAX_A
    kept["intent"] = "kept"
    kept["tier"] = DEYE_TIER_TOU if tou else DEYE_TIER
    return kept, True


def off_baseline(record: dict, levers: str = "amps") -> dict:
    """The writer fields on which the record differs from the baseline."""
    return {f: record[f] for f in writer_fields(levers) if not same(DEYE_BASELINE[f], record[f])}


def writer_diff(standing: dict, record: dict, deadband_a: float = DEYE_CLAMP_DEADBAND_A,
                knobs: dict | None = None) -> dict:
    """field -> [standing, wanted] for every writer field that has to move.
    The charge clamp goes through clamp_write (the charge deadband, and the
    lift on a grid charge), the discharge clamp through its own deadband, the
    grid charging current through setpoint_write (its deadband, a move to or
    from 0 A always written); every other field moves on any difference.
    `deadband_a` is the charge deadband (kept for its callers); the knobs
    carry the other two.

    Under the TOU levers (knobs levers "tou", the site 2026-10-21) the discharge
    clamp rests at its 240 A baseline and moves only between 240 and the heat
    cut, so any difference is written (the 0 A rest rule below is gone with
    the 0 A hold); program 6 power goes through setpoint_write with 12 000 as
    both baseline and top and the knobs' program_power_deadband_w between."""
    k = _knobs(knobs)
    tou = _levers(k) == "tou"
    out = {}
    for f in writer_fields(_levers(k)):
        s, w = standing.get(f), record[f]
        if f == "battery_max_charging_current":
            # the charge clamp rests at 0 A too (pv_export banks nothing), so
            # a small solar charge (7 A seen 2026-10-02 11:15) starts and stops
            sa = _as_float(s)
            if sa is not None and (abs(sa) < 0.5) != (abs(float(w)) < 0.5):
                v, wrote = float(w), True
            else:
                v, wrote = clamp_write(sa, float(w), deadband_a, lift=bool(record.get("battery_grid_charging")))
            if wrote:
                out[f] = [s, v]
        elif f == "battery_max_discharging_current" and tou:
            if not same(s, w):
                out[f] = [s, float(w)]
        elif f == "program_6_power":
            v, wrote = setpoint_write(_as_float(s), float(w), k["program_power_deadband_w"],
                                      baseline=DEYE_PROGRAM_POWER_MAX_W, top=DEYE_PROGRAM_POWER_MAX_W)
            if wrote:
                out[f] = [s, v]
        elif f == "battery_max_discharging_current":
            # 0 A is the discharge clamp's rest (an idle step holds the pack
            # there), so a move to or from it is always written: a 20 A band
            # would otherwise keep a small self-supply (6-12 A at night) from
            # ever starting, or from ever stopping on the next idle step.
            # A move TO the nameplate is always written too (a full-power step,
            # compile_step); down from it goes through the deadband.
            v, wrote = setpoint_write(_as_float(s), float(w), k["discharge_deadband_a"], baseline=0.0,
                                      top=DEYE_CURRENT_MAX_A)
            if wrote:
                out[f] = [s, v]
        elif f == "battery_grid_charging_current":
            v, wrote = setpoint_write(_as_float(s), float(w), k["grid_deadband_a"],
                                      baseline=float(DEYE_BASELINE[f]), top=DEYE_CURRENT_MAX_A)
            if wrote:
                out[f] = [s, v]
        elif not same(s, w):
            out[f] = [s, w]
    return out


def order_writes(diff: dict) -> list[tuple[str, object]]:
    """The diff as an ordered write list: first the fields going BACK to the
    baseline in restore order (the old intent is taken down, dangerous
    first), then the fields leaving it in entry order (the new intent is set
    up, dangerous last). The TOU tables are the amps tables with program 6
    power in its place, so they order an amps diff exactly as the amps tables
    did, and a program 6 power left by a tou sale after a rollback too."""
    back = [f for f in RESTORE_ORDER_TOU if f in diff and same(DEYE_BASELINE[f], diff[f][1])]
    fwd = [f for f in WRITER_FIELDS_TOU if f in diff and f not in back]
    return [(f, diff[f][1]) for f in back] + [(f, diff[f][1]) for f in fwd]


# ---- the phantom guard (2026-09-26) -----------------------------------------------
#
# The Solarman settings block (the 300 s poll of the deye_p3 profile) returned
# option zero for every register in it for one cycle at 10:25, 16:11 and 17:44
# on the first live day: work mode Export First, export surplus off, peak
# shaving off, program 6 SOC 0, with no service context, and the registers the
# writer never touches recovered by themselves at the next poll. The writer
# "restored" values that already stood (six of the day's 24 writes), and a
# phantom zero on a clamp the plan wants at zero would make it skip a needed
# write. A forced entity update does not re-poll the block (the integration
# schedules a group only when its counter hits the interval), so the guard is
# pure: a standing value that differs from what the writer last saw, with no
# write of its own since, is held against the writer's memory for one tick and
# accepted when the next tick reads the same value again. A real change from
# outside (the kill switch, a hand on the inverter) is therefore acted on one
# tick late; a phantom costs nothing.

def guard_standing(memory: dict | None, seen_last: dict, standing: dict) -> tuple[dict, list]:
    """(the standing record to diff against, the suspect fields as [field,
    read, memory]). `memory` is what the writer believes stands (its last used
    record, updated by its own writes; None on the first tick after a reload),
    `seen_last` is the raw read of the previous tick. An unavailable lever
    (None) is never suspect: that is the degraded path."""
    if memory is None:
        return dict(standing), []
    used, suspect = {}, []
    for f, raw in standing.items():
        mem = memory.get(f)
        if raw is None or mem is None or same(raw, mem):
            used[f] = raw
        elif f in seen_last and seen_last[f] is not None and same(seen_last[f], raw):
            used[f] = raw                      # the second sighting: it is real
        else:
            used[f] = mem
            suspect.append([f, raw, mem])
    return used, suspect


def guard_memory(raw: dict, standing: dict, written: list, failed: list) -> tuple[dict, dict]:
    """(believed, seen) for the guard memory after a tick. A write that read
    back is what stands now. A write that did not read back may still have
    landed late (2026-10-01 21:30: a poll in flight put the old value back and
    the block did not re-poll inside the readback), so its field is forgotten
    (None) and the next tick takes its read as it is instead of holding it."""
    seen, believed = dict(raw), dict(standing)
    for f, v, _lat in written:
        seen[f] = v
        believed[f] = v
    for f, _v, _lat in failed:
        believed[f] = None
    return believed, seen


# ---- the ceilings (2026-09-27) ----------------------------------------------------
#
# A ceiling is a safety cap above the plan: the writer takes the lower of the
# record's value and the ceiling on a current field, in EVERY mode and on
# every fallback record (off, stale, degraded, held), because the baseline
# stands the clamps at nameplate. A standing value above a ceiling is always
# written, through any deadband, and the wrapper executes those writes
# (`safety_writes`) even in dry mode. The first ceiling is the SOC-floor kill:
# the real SOC under the planner's floor holds the discharge clamp at 0 A
# (2026-09-27 02:00: the pack sat at 6 % against a 10 % floor, discharging to
# the house, after an FCC miscount and a 30-minute drift).

SOC_FLOOR_RELEASE_PTS = 2.0


def soc_floor_tripped(prev: bool | None, soc_pct: float | None, floor_pct: float | None,
                      release_pts: float = SOC_FLOOR_RELEASE_PTS) -> bool:
    """The SOC-floor latch. It trips when the SOC falls below the floor and
    releases at floor + `release_pts`. `prev` None (the first tick after a
    reload) decides without hysteresis. An unavailable SOC or floor keeps the
    previous state; a floor of 0 never trips."""
    if floor_pct is not None and float(floor_pct) <= 0:
        return False
    if soc_pct is None or floor_pct is None:
        return bool(prev)
    soc, floor = float(soc_pct), float(floor_pct)
    if soc < floor:
        return True
    if prev and soc < floor + float(release_pts):
        return True
    return False


# The second ceiling is the HEAT BACKSTOP (2026-09-30): at a pack
# temperature at or above the cut (the live 1 h mean, not the conservatism
# ramp's latched value) every battery current field is capped at the cut
# power, charge and discharge, released 1 °C under the cut. A last resort
# behind the temperature ramp (objective.conservatism); both the cut and the
# power are helpers. A power of 0 or less disables it, so a helper that was
# never seeded (it sits at its minimum) cannot stop the pack.
HEAT_CUT_RELEASE_C = 1.0
HEAT_CUT_FALLBACK_V = 56.0        # no pack voltage: a high V gives fewer amps, so the cap errs low
HEAT_CUT_STEP_A = 5.0             # rounded DOWN to 5 A: the pack voltage's drift does not cost a write a tick
HEAT_CUT_FIELDS = ("battery_max_charging_current", "battery_grid_charging_current",
                   "battery_max_discharging_current")
# UNDER THE TOU LEVERS THE HEAT CUT CAPS THE DISCHARGE SIDE THROUGH PROGRAM 6
# POWER (2026-10-21: "not cap the amps on the battery anymore"). Program 6
# power caps the pack in Export First and in Zero Export To Load (measured
# 2026-10-21) and not a grid charge, so the two charge fields keep their amp
# ceilings and the discharge clamp gets none: it stays the 240 A limiter. The
# setting is calibrate_program_power of the cut (W to W, no pack voltage in it),
# rounded DOWN to 100 W.
HEAT_CUT_FIELDS_TOU = ("battery_max_charging_current", "battery_grid_charging_current", "program_6_power")
HEAT_CUT_STEP_W = 100.0


def heat_cut_tripped(prev: bool | None, temp_c: float | None, cut_c: float | None,
                     release_c: float = HEAT_CUT_RELEASE_C) -> bool:
    """The heat-backstop latch. It trips at a temperature at or above the cut
    and releases under cut - `release_c`. `prev` None (the first tick after a
    reload) decides without hysteresis. An unavailable temperature or cut
    keeps the previous state."""
    if temp_c is None or cut_c is None:
        return bool(prev)
    t, cut = float(temp_c), float(cut_c)
    if t >= cut:
        return True
    if prev and t > cut - float(release_c):
        return True
    return False


def heat_cut_amps(power_kw: float | None, pack_v: float | None, levers: str = "amps") -> dict:
    """field -> register ceiling in A that holds the pack PORT at `power_kw`
    or just under it (through calibrate_amps, so the delivered current is the
    cap, then down to a HEAT_CUT_STEP_A step). {} when the power is missing or
    0 (disabled). Under the TOU levers the discharge side is program 6 power
    in W (calibrate_program_power of the cut, down to HEAT_CUT_STEP_W) and the
    discharge clamp has no ceiling."""
    if power_kw is None or float(power_kw) <= 0.0:
        return {}
    v = float(pack_v) if pack_v else HEAT_CUT_FALLBACK_V
    a = float(power_kw) * 1000.0 / v
    if levers == "tou":
        out = {f: float(int(calibrate_amps(a, f) // HEAT_CUT_STEP_A) * HEAT_CUT_STEP_A)
               for f in HEAT_CUT_FIELDS_TOU if f != "program_6_power"}
        w = calibrate_program_power(float(power_kw) * 1000.0)
        out["program_6_power"] = float(int(w // HEAT_CUT_STEP_W) * HEAT_CUT_STEP_W)
        return out
    return {f: float(int(calibrate_amps(a, f) // HEAT_CUT_STEP_A) * HEAT_CUT_STEP_A) for f in HEAT_CUT_FIELDS}


def writer_ceilings(soc_floor_tripped: bool = False, heat_cut_a: dict | None = None,
                    levers: str = "amps") -> dict:
    """field -> ceiling (A on a current, W on program 6 power), from the
    latched safety conditions. Where two ceilings hold the same field the
    lower one wins. Under the TOU levers the SOC-floor kill is not a ceiling
    (writer_overrides), the heat cut is, and no ceiling ever holds the
    discharge clamp (2026-10-21): one handed in is dropped."""
    out = {f: float(a) for f, a in (heat_cut_a or {}).items()}
    if levers == "tou":
        out.pop("battery_max_discharging_current", None)
    elif soc_floor_tripped:
        out["battery_max_discharging_current"] = 0.0
    return out


# ---- the overrides (2026-10-21) -----------------------------------------------------
#
# THE SOC-FLOOR KILL IS THE HOLD UNDER THE TOU LEVERS (2026-10-21, decision
# 3). A ceiling only lowers numbers, and the hold RAISES program 6 SOC to 100, so
# the kill is an override: field values set after the ceilings, in every mode
# and on every fallback record, written through any deadband and executed in
# every mode (safety_writes), like a ceiling. The discharge clamp stays at 240:
# with the clamp at 0 A a grid loss could find no source. The hold stopped an
# Export First sale of 5 kW within 15 s (P1); the Deye's own shutdown near 5 %
# protects the bottom. A grid-charge record keeps its switch and current: a
# charge from under the floor is welcome, and its program 6 SOC is 100 already.
# The order is order_writes': the switch goes off (back to the baseline,
# restore order) BEFORE program 6 SOC goes up (entry order, last), so a switch
# left on by hand plus a safety write of 100 cannot start a grid charge.
# THE KILL ALSO TAKES PROGRAM 6 POWER BACK TO 12 000 (2026-10-21): a sale's
# rate must not stay standing as a cap when the grid fails during the hold, so
# the island finds the whole pack. It goes back to the baseline, so it is written
# in restore order: after the work mode and peak shaving have closed the sale,
# and before program 6 SOC goes up. Zero Export To Load with peak shaving on
# cannot sell from the pack, so 12 000 never opens a sale; the hold carries the
# stop. A heat ceiling on program 6 power still wins (writer_tick: an override
# never exceeds a ceiling on its field).

GRID_CHARGE_FIELDS = ("battery_grid_charging", "battery_grid_charging_current")


def writer_overrides(soc_floor_tripped: bool = False) -> dict:
    """field -> value the latched safety conditions set (the TOU levers' kill)."""
    if not soc_floor_tripped:
        return {}
    return {"program_6_soc": DEYE_HOLD_SOC_PCT, "battery_grid_charging": False,
            "battery_grid_charging_current": float(DEYE_BASELINE["battery_grid_charging_current"]),
            "work_mode": DEYE_BASELINE["work_mode"], "grid_peak_shaving": True,
            "program_6_power": DEYE_PROGRAM_POWER_MAX_W}


def cap_overrides(overrides: dict | None, ceilings: dict | None) -> dict:
    """The overrides with every number at most the ceiling on its field: a
    safety value set by one condition never lifts a cap set by another (the
    kill's program 6 power 12 000 under a heat cut stays at the cut)."""
    out = dict(overrides or {})
    for f, cap in (ceilings or {}).items():
        v = out.get(f)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[f] = min(float(v), float(cap))
    return out


def _applied_overrides(record: dict, overrides: dict | None, exempt: bool = True) -> dict:
    """The overrides that apply to `record`: all, less the grid-charge fields
    on a grid-charge record when `exempt` (the record's own writes run)."""
    ov = dict(overrides or {})
    if exempt and _as_bool(record.get("battery_grid_charging")):
        for f in GRID_CHARGE_FIELDS:
            ov.pop(f, None)
    return ov


def apply_overrides(record: dict, overrides: dict | None, exempt: bool = True) -> dict:
    """The record with the applicable overrides set."""
    rec = dict(record)
    rec.update(_applied_overrides(record, overrides, exempt))
    return rec


def override_writes(standing: dict, record: dict, overrides: dict | None, exempt: bool = True) -> list:
    """[field, value] for every applicable override that does not stand (or is
    unknown): the writes a tick executes in any mode. `record` is the record
    before the overrides (it decides the grid-charge exemption)."""
    return [[f, v] for f, v in _applied_overrides(record, overrides, exempt).items()
            if not same(standing.get(f), v)]


def apply_ceilings(record: dict, ceilings: dict | None) -> dict:
    """The record with every ceilinged field at most its ceiling."""
    rec = dict(record)
    for f, cap in (ceilings or {}).items():
        rec[f] = min(float(rec[f]), float(cap))
    return rec


def ceiling_writes(standing: dict, ceilings: dict | None) -> list:
    """[field, ceiling] for every ceilinged field that stands above its
    ceiling or is unknown: the writes a tick executes in any mode."""
    out = []
    for f, cap in (ceilings or {}).items():
        s = _as_float(standing.get(f))
        if s is None or s > float(cap) + 0.5:
            out.append([f, float(cap)])
    return out


def writer_tick(mode: str, standing: dict, step: dict | None, pack_v: float | None, now: datetime,
                counts: dict | None = None, deadband_a: float = DEYE_CLAMP_DEADBAND_A,
                suspect: list | None = None, knobs: dict | None = None, ceilings: dict | None = None,
                pack_i: float | None = None, restore: bool = False, overrides: dict | None = None) -> dict:
    """One tick, everything but the reads and the writes. `standing` is the
    writer fields as read from HA (None = unavailable), `step` is
    step_in_force's answer. The document is what the wrapper publishes and
    archives; `writes` is the ordered list it executes in live mode (and on a
    restore), `written`/`failed` are filled by fold_writes afterwards.
    `standing` is what the tick diffed against (after guard_standing) and
    `suspect` what the guard held back, so the archive can be replayed.
    `ceilings` (field -> A, W on program 6 power) cap the record whatever the
    mode or the fallback, the overrides included;
    `safety_writes` are the writes that bring a field down to its ceiling,
    which the wrapper executes in every mode.
    `restore` (dry only: leaving live, or a restore still pending) diffs
    against the baseline like off. The plan's intent is still reported, but
    a restore never writes the plan's values (bug 2026-09-30: 188 A grid
    charge written at 00:54 after a live -> dry switch).

    The `levers` knob picks the lever set (2026-10-21): "amps" (or none)
    is this tick as it always was; "tou" compiles the TOU records over the
    tou fields. `overrides` (field -> value, writer_overrides: the tou kill)
    are set after the ceilings on every record and written like them.
    An amps tick that finds program 6 power off 12 000 in `standing` (a tou
    sale left standing by a rollback; the amps record never moves it) takes
    it back to 12 000 in restore order; unread (None) it does nothing."""
    k = _knobs(knobs)
    levers = _levers(k)
    fields = writer_fields(levers)
    doc = {"tick_ts": now.isoformat(timespec="seconds"), "mode": mode, "plan_ts": None,
           "intent": None, "next_intent": None, "held": False, "record": {}, "diff": {}, "writes": [],
           "written": [], "failed": [], "write_counts": dict(counts or {}), "status": "ok",
           "unavailable": [f for f in fields if standing.get(f) is None],
           "standing": {f: standing.get(f) for f in fields}, "suspect": [list(x) for x in (suspect or [])]}
    if mode != "off" and (pack_v is None or not float(pack_v)):
        doc["unavailable"].append("pack_v")      # spec section 4: an unavailable entity is a baseline attempt
    record, status = baseline_record(levers), "ok"
    if mode == "off":
        status = "off"
    elif step is None or step.get("stale"):
        status = "stale"
        doc["plan_ts"] = step["plan_ts"] if step else None
    else:
        cmd, nxt = compile_step(step, pack_v, margin=True, knobs=knobs, pack_i=pack_i)
        run_kwh = grid_run_kwh(step) if cmd["intent"] == "grid_charge" else 0.0
        record, held = trade_floor(cmd, standing, levers=levers, run_kwh=run_kwh)
        if cmd["intent"] == "grid_charge":
            doc["grid_run_kwh"] = round(run_kwh, 2)
        doc.update(plan_ts=step["plan_ts"], intent=cmd["intent"], next_intent=nxt["intent"] if nxt else None,
                   held=held)
    if doc["unavailable"] and mode != "off":
        record, status = baseline_record(levers), "degraded"
    if mode == "dry" and restore:
        record = baseline_record(levers)
        status = "restore" if status == "ok" else status
    if mode == "dry" and status == "ok":
        status = "dry"
    ceilings = dict(ceilings or {})
    if overrides:
        overrides = cap_overrides(overrides, ceilings)
    pre = apply_ceilings(record, ceilings)
    # THE GRID-CHARGE EXEMPTION ONLY WHERE THE RECORD IS WRITTEN (review
    # 2026-10-21): dry (and a pending restore) executes the safety writes
    # alone, so a plan grid charge there would leave a switch set by hand on
    # while the kill raises program 6 SOC to 100 - a grid charge. Outside live
    # the kill is the full hold, the switch off first.
    exempt = mode == "live"
    record = apply_overrides(pre, overrides, exempt)
    doc["ceilings"] = ceilings
    if overrides:
        doc["overrides"] = dict(overrides)
    doc["record"] = off_baseline(record, levers)
    diff = writer_diff(standing, record, deadband_a, knobs=knobs)
    p6 = standing.get("program_6_power")
    if levers == "amps" and p6 is not None and not same(p6, DEYE_PROGRAM_POWER_MAX_W):
        diff["program_6_power"] = [p6, DEYE_PROGRAM_POWER_MAX_W]
    safety = ceiling_writes(standing, ceilings) + override_writes(standing, pre, overrides, exempt)
    for f, cap in safety:                      # through any deadband: a ceiling is never left exceeded
        diff[f] = [standing.get(f), cap]
    doc["diff"] = diff
    doc["writes"] = [[f, v] for f, v in order_writes(diff)]
    doc["safety_writes"] = [[f, v] for f, v in doc["writes"] if f in dict(safety)]
    doc["status"] = status
    return doc


# THE SHADOW (2026-10-21, spec section 9 step 3). With the writer on amps,
# each tick also compiles what the TOU levers WOULD write against the same
# standing registers and publishes it beside the real tick: every idle step must
# show the hold, every sale a program 6 power. Nothing of it is written.

def writer_shadow(mode: str, standing: dict, step: dict | None, pack_v: float | None, now: datetime,
                  ceilings: dict | None = None, overrides: dict | None = None, pack_i: float | None = None,
                  restore: bool = False, knobs: dict | None = None) -> dict:
    """{"shadow_record", "shadow_diff"}: the tou tick's record (off the
    baseline) and diff for the same inputs. `ceilings` and `overrides` are
    the tou ones (writer_ceilings(levers="tou"), writer_overrides). Program
    6 power unread (None) reads as the 12 000 the amps writer keeps."""
    st = dict(standing)
    if st.get("program_6_power") is None:
        st["program_6_power"] = DEYE_PROGRAM_POWER_MAX_W
    doc = writer_tick(mode, st, step, pack_v, now, None, DEYE_CLAMP_DEADBAND_A, None,
                      dict(knobs or {}, levers="tou"), ceilings, pack_i, restore, overrides)
    return {"shadow_record": doc["record"], "shadow_diff": doc["diff"]}


def fold_writes(doc: dict, results: list) -> dict:
    """Fold the wrapper's write results [(field, value, latency_s | None)] into
    the tick document. Every attempt counts (the EEPROM question is about
    writes sent); a None latency is a readback timeout and degrades the tick."""
    counts = dict(doc.get("write_counts") or {})
    written, failed = [], []
    for f, v, lat in results:
        counts[f] = int(counts.get(f, 0)) + 1
        (written if lat is not None else failed).append([f, v, lat])
    doc.update(written=written, failed=failed, write_counts=counts)
    if failed:
        doc["status"] = "degraded"
    return doc


# AN ALERT NEEDS TWO TICKS IN A ROW (2026-11-21). A readback timeout
# alone is not a failed write: the Solarman settings block polls every 300 s
# (deye_p3.yaml), the readback waits 150 s, and a poll begun before the write
# can land just after it and show the old value until the next poll. From
# 2026-11-07 to 11-21 all 9 timeouts had landed (the next tick read the
# target and wrote nothing), and the 2 pack_v gaps cleared within 30 s. The
# next tick diffs against the poll and rewrites, so a one-tick fault heals
# itself. A field that fails again on the next tick, or an entity that stays
# unavailable, is the fault worth a phone alert. A stale plan alerts at once:
# no tick heals it.
def alert_due(doc: dict, prev_failed: list | None, prev_unavailable: list | None) -> bool:
    """True when this tick's fault repeats the previous tick's: a field in
    `failed` on both, an entity in `unavailable` on both (live only), or a
    stale plan in live. `prev_*` are the previous tick's published lists."""
    live = doc.get("mode") == "live"
    if live and doc.get("status") == "stale":
        return True
    was_failed = {x[0] for x in (prev_failed or []) if x}
    if any(x[0] in was_failed for x in doc.get("failed") or [] if x):
        return True
    if live and doc.get("status") == "degraded":
        return bool(set(doc.get("unavailable") or []) & set(prev_unavailable or []))
    return False


def _tick_path(writer_dir: str, day) -> str:
    return os.path.join(writer_dir, day.strftime("%Y-%m-%d") + ".jsonl")


def append_tick(writer_dir: str, now_local: datetime, doc: dict) -> str:
    """One line per tick, one file per local day. A file whose tail is torn
    (no closing newline) gets one first, so the new tick starts its own line."""
    os.makedirs(writer_dir, exist_ok=True)
    path = _tick_path(writer_dir, now_local.date())
    torn = False
    try:
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            torn = f.read(1) != b"\n"
    except OSError:                    # no file yet, or an empty one
        pass
    with open(path, "a", encoding="utf-8") as f:
        f.write(("\n" if torn else "") + json.dumps(doc, separators=(",", ":"), default=str) + "\n")
    return path


def _read_ticks(path: str) -> list:
    """The parseable ticks of one day file, in order. A power cut mid-append
    leaves a torn last line, NUL-padded to the block (2026-10-21 02:30: the
    10 good ticks, then 30 NULs); that line is skipped, not fatal. OSError
    propagates (no file)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    ticks = []
    for ln in text.replace("\x00", "").splitlines():
        if not ln.strip():
            continue
        try:
            doc = json.loads(ln)
        except ValueError:
            continue
        if isinstance(doc, dict):
            ticks.append(doc)
    return ticks


def last_counts(writer_dir: str, now_local: datetime) -> dict:
    """The write counters of the last archived tick, from today's file or
    yesterday's (the first tick of a day), so a pyscript reload resumes the
    count instead of restarting it."""
    for back in (0, 1):
        path = _tick_path(writer_dir, (now_local - timedelta(days=back)).date())
        try:
            ticks = _read_ticks(path)
        except OSError:
            continue
        if ticks:
            return dict(ticks[-1].get("write_counts") or {})
    return {}


def day_was_live(writer_dir: str, day) -> bool:
    """Whether the writer drove the inverter on `day`: any archived tick of
    that day in live mode. The ledger and the yesterday slice key the real
    pack on this, not on the mode NOW (2026-09-27: a switch to dry at 02:01
    turned the first live day's lanes back into the virtual pack)."""
    try:
        return any(t.get("mode") == "live" for t in _read_ticks(_tick_path(writer_dir, day)))
    except OSError:
        return False


def day_levers(writer_dir: str, day) -> str | None:
    """The writer's lever set on a PAST `day` for the settled lane: "tou" when
    any archived tick of that day carries levers "tou" (live or dry: both
    compile the record), else None (amps). A day on both sets settles whole on
    tou; the effect is the 1 A rounding of a sale (deye.settle_step)."""
    try:
        return "tou" if any(t.get("levers") == "tou" for t in _read_ticks(_tick_path(writer_dir, day))) else None
    except OSError:
        return None


def wants_writes(mode: str, restore: bool = False, pending: bool = False) -> bool:
    """Whether a tick executes its ordered writes. Live and off always do: in
    off the baseline is ENFORCED every tick, not merely published, so a
    restore that failed on the way out of live is retried until the diff is
    empty (review 2026-09-26: a one-shot restore left a sale standing with a
    fresh heartbeat, so the dead man could not see it). Dry writes only a
    restore that is still pending after leaving live, or an explicit one."""
    return mode in ("live", "off") or bool(restore) or bool(pending)


# ---- the live anchor of the settled chain (spec 3.6) -----------------------------
#
# The scoreboard's virtual pack and the real pack part company the moment the
# writer goes live mid-day (2026-09-26 11:51: virtual 19 %, real 85 %, and the
# settled lane booked the evening sale away at the 10 % floor). The writer
# drops this file on the live switch; the settled chain re-anchors at that
# step on that day, and at midnight on the real midnight SOC on every later
# live day.

def day_step(now: datetime) -> int:
    """15-minute step of `now` counted from its LOCAL midnight through UTC (the
    DST fold: the long day has 100 steps, the second 02:30 is step 14)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    return int((now.astimezone(timezone.utc) - midnight.astimezone(timezone.utc)).total_seconds() // (STEP_MIN * 60))


def write_anchor(path: str, now: datetime, soc_pct: float) -> dict:
    doc = {"date": now.date().isoformat(), "step": day_step(now), "soc_pct": float(soc_pct),
           "ts": now.isoformat(timespec="seconds")}
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.replace(tmp, path)
    return doc


def read_anchor(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def soc_anchor_for_day(anchor: dict | None, day, midnight_soc_pct: float | None) -> tuple | None:
    """(step, soc_pct) the settled chain anchors on for `day` in live mode: the
    switch step on the switch day, else midnight on the real midnight SOC,
    else None (the archive's own anchor stands)."""
    if anchor and anchor.get("date") == day.isoformat() and anchor.get("soc_pct") is not None:
        return int(anchor.get("step") or 0), float(anchor["soc_pct"])
    if midnight_soc_pct is not None:
        return 0, float(midnight_soc_pct)
    return None
