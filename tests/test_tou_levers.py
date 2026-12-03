"""The writer's TOU levers (spec an internal design note,
the site's decisions 2026-10-21): the hold is program 6 SOC 100 with the grid
charging switch off, a sale's rate is program 6 power, the discharge clamp is a
limiter at 240 A, the SOC-floor kill is the hold. Everything sits behind the
`levers` knob ("amps" = today's records byte for byte, "tou" = the new ones);
the golden pin proves the amps half, these tests the tou half."""
import pytest

import emhass_core as core
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TOU = {"levers": "tou"}
NOW = datetime(2026, 9, 27, 10, 30, 20, tzinfo=ZoneInfo("Europe/Amsterdam"))
INTENT_ROW = {"export": (-9000.0, 8000.0), "grid_charge": (2000.0, -6000.0), "self_supply": (0.0, 800.0),
              "self_balance": (0.0, -5000.0), "pv_export": (-3000.0, 0.0)}
BASE_TOU = {f: core.DEYE_BASELINE[f] for f in core.WRITER_FIELDS_TOU}


def _step(cur, nxt, sell=0.08, p_max=None):
    def row(intent):
        g, b = INTENT_ROW[intent] if isinstance(intent, str) else intent
        return {"timestamp": "2026-09-27T08:15:00.000Z", "P_grid": g, "P_batt": b, "P_PV_curtailment": 0.0,
                "unit_prod_price": sell, "SOC_opt": 0.5}
    return {"plan_ts": "2026-09-27T10:13:00+02:00", "t0": "2026-09-27T10:15:00+02:00", "n": 8, "index": 0,
            "row": row(cur), "next_row": row(nxt) if nxt else None, "micro_cut": False, "next_micro_cut": False,
            "stale": False, "p_max_w": p_max}


def _st(cmd, fields=None):
    return {f: cmd[f] for f in (fields or core.WRITER_FIELDS_TOU)}


# ---- program 6 power: the measured forward map and its inverse -------------------------
#
# The 2026-10-21 night sweep (Export First, peak shaving off, export surplus
# power 14 500, discharge clamp 240): setting W -> sensor.inverter_battery_power
# (the DC port), plus the Zero Export To Load point at 300 W. The 12 000 W
# point (F4) is clamp-bound and pinned on its own below.
PROGRAM_POWER_SWEEP = [
    # (setting W, port DC W, AC out W, work mode)
    (300.0, 371.0, 295.0, "Export First"),
    (600.0, 674.0, 598.0, "Export First"),
    (1000.0, 1078.0, 985.0, "Export First"),
    (2000.0, 2097.0, 1855.0, "Export First"),
    (5000.0, 5223.0, 4946.0, "Export First"),
    (9000.0, 9495.0, 8887.0, "Export First"),
    (11000.0, 11670.0, 10857.0, "Export First"),
    (300.0, 363.0, None, "Zero Export To Load"),
]


def test_program_power_12000_is_full_power_and_the_240_a_clamp_binds_there():
    """F4, measured 2026-10-21: setting 12 000 moved the port 12 171 W DC (AC
    out 11 294 W, SOC 43 %, 52,0 V). The model would let ~12,8 kW out, so at
    the top the 240 A limiter binds (~234 A at the loaded voltage), not
    program 6 power. The point is not fitted: 12 000 is the full-power value."""
    port, setting = 12171.0, 12000.0
    assert core.program_power_port_w(setting) > port + 500.0
    assert core.program_power_port_w(setting) / 52.0 > 240.0             # past the clamp
    assert core.calibrate_program_power(setting) == setting               # the knob value passes through


@pytest.mark.parametrize("setting, port, ac, mode", PROGRAM_POWER_SWEEP)
def test_calibrate_program_power_inverts_the_measured_sweep(setting, port, ac, mode):
    assert core.calibrate_program_power(port) == pytest.approx(setting, abs=80.0)
    # the fit is much tighter than the 80 W allowance: within 15 W on every point
    assert core.calibrate_program_power(port) == pytest.approx(setting, abs=15.0)
    assert core.program_power_port_w(setting) == pytest.approx(port, abs=15.0)


def test_calibrate_program_power_starts_from_the_loss_map_and_its_constants_live_in_the_plant():
    regs = core.PLANT["registers"]
    assert (regs["program_power_offset_w"], regs["program_power_a"], regs["program_power_b"]) == (51.0, 22.0, 2.6)
    # the loss map v2 battery->AC fit alone (37,9 P + 2,6 P^2) is off by up to 126 W at 11 kW
    p = 11670.0 / 1000.0
    assert abs(11670.0 - (37.9 * p + 2.6 * p * p) * 1.0 - 11000.0) > 80.0


def test_calibrate_program_power_passes_zero_and_the_register_maximum_through():
    assert core.calibrate_program_power(0.0) == 0.0
    assert core.calibrate_program_power(-50.0) == 0.0
    assert core.calibrate_program_power(core.DEYE_PROGRAM_POWER_MAX_W) == core.DEYE_PROGRAM_POWER_MAX_W
    assert core.calibrate_program_power(13000.0) == core.DEYE_PROGRAM_POWER_MAX_W   # never above the register maximum
    assert core.calibrate_program_power(30.0) == 0.0                               # under the fixed part: no negative setting
    assert core.DEYE_PROGRAM_POWER_MAX_W == core.DEYE_BASELINE["program_6_power"] == 12000.0


# ---- the records -------------------------------------------------------------------------

def test_amps_is_the_default_and_compiles_todays_records():
    for g, b in INTENT_ROW.values():
        assert core.deye_command(g, b, 51.2) == core.deye_command(g, b, 51.2, levers="amps")
    with pytest.raises(ValueError):
        core.deye_command(0.0, 0.0, levers="volts")


def test_tou_idle_step_is_the_hold():
    """Decision 1: program 6 SOC 100 with the grid charging switch off holds
    the pack (+6..+9 W measured in Zero Export To Load and in Export First).
    Decision 5: the zero CHARGE clamp stays (it cannot darken an island); only
    the discharge side changes, back to the 240 A limiter."""
    c = core.deye_command(-3000.0, 0.0, 51.2, levers="tou")
    assert c["intent"] == "pv_export"
    assert c["battery_max_charging_current"] == 0.0
    assert c["battery_max_discharging_current"] == 240.0
    assert c["program_6_soc"] == core.DEYE_HOLD_SOC_PCT == 100.0
    assert c["battery_grid_charging"] is False and c["battery_grid_charging_current"] == 0.0
    assert c["export_surplus"] is True and c["work_mode"] == "Zero Export To Load"
    assert c["tier"]["program_6_soc"] == "wasteful"
    assert core.DEYE_TIER["program_6_soc"] == "dangerous"          # the amps tiers are unchanged


def test_tou_export_rates_the_sale_with_program_6_power():
    """Decision 2: the sale's rate is program 6 power, the discharge clamp a
    240 A limiter. deye_command writes the plan's own watts (the twin keeps
    asked = delivered); compile_step calibrates them to the setting."""
    c = core.deye_command(-9000.0, 8000.0, 51.2, levers="tou")
    assert c["intent"] == "export" and c["work_mode"] == "Export First" and c["grid_peak_shaving"] is False
    assert c["battery_max_discharging_current"] == 240.0
    assert c["program_6_power"] == 8000.0
    assert c["program_6_soc"] == 5.0
    cur, _ = core.compile_step(_step("export", "export"), 51.2, knobs=TOU)
    assert cur["program_6_power"] == core.calibrate_program_power(8000.0)
    assert cur["battery_max_discharging_current"] == 240.0


def test_tou_grid_charge_keeps_the_current_as_its_rate_and_program_6_power_at_12000():
    """Decision 4: program 6 power does not cap a grid charge (11,26 kW measured
    with 7 000 standing), so it stays at the 12 000 baseline."""
    a = core.deye_command(2000.0, -6000.0, 51.2)
    t = core.deye_command(2000.0, -6000.0, 51.2, levers="tou")
    assert {k: v for k, v in t.items() if k != "tier"} == {k: v for k, v in a.items() if k != "tier"}
    assert t["program_6_power"] == 12000.0 and t["program_6_soc"] == 100.0


@pytest.mark.parametrize("intent", ["self_supply", "self_balance"])
def test_tou_leaves_the_self_supply_and_self_balance_records_alone(intent):
    g, b = INTENT_ROW[intent]
    a = core.deye_command(g, b, 51.2, sell=0.08, soc_pct=50.0, margin=True)
    t = core.deye_command(g, b, 51.2, sell=0.08, soc_pct=50.0, margin=True, levers="tou")
    assert {k: v for k, v in t.items() if k != "tier"} == {k: v for k, v in a.items() if k != "tier"}


def test_tou_full_power_sale_writes_the_register_maximum():
    cur, _ = core.compile_step(_step((-12000.0, 12300.0), "export", p_max=12330.0), 51.2, knobs=TOU)
    assert cur["program_6_power"] == 12000.0 and cur["battery_max_discharging_current"] == 240.0


def test_tou_segment_mean_averages_program_6_power():
    st = _step("export", "export")
    st["rows"] = [st["row"], dict(st["row"], P_batt=6000.0, P_grid=-7000.0), dict(st["row"], P_grid=0.0, P_batt=0.0)]
    st["cuts"] = [False] * 3
    cur, nxt = core.compile_step(st, 51.2, knobs=dict(TOU, segment_mean=True))
    assert cur["program_6_power"] == nxt["program_6_power"] == core.calibrate_program_power(7000.0)


# ---- the twin -------------------------------------------------------------------------

def test_twin_hold_holds_the_pack_in_every_work_mode_with_the_switch_off():
    hold = core.deye_command(0.0, 0.0, 51.2, levers="tou")
    r = core.deye_response(hold, 0.0, 0.0, 600.0, 0.5)           # night, the house on the grid
    assert r["batt_w"] == 0.0 and r["grid_w"] == 600.0
    sale = dict(core.deye_command(-9000.0, 8000.0, 51.2, levers="tou"), program_6_soc=100.0)
    r = core.deye_response(sale, 0.0, 0.0, 400.0, 0.5)            # F5: the hold stops an Export First sale
    assert r["batt_w"] == 0.0 and r["grid_w"] == 400.0
    # the switch on with the target above the SOC is a grid charge, not a hold
    gc = core.deye_command(2000.0, -6000.0, 51.2, levers="tou")
    assert core.deye_response(gc, 0.0, 0.0, 400.0, 0.5)["batt_w"] < 0.0
    # program 6 SOC under the SOC is no hold: the baseline lives from the battery
    live = dict(hold, program_6_soc=5.0)
    assert core.deye_response(live, 0.0, 0.0, 600.0, 0.5)["batt_w"] == 600.0


def test_twin_hold_still_takes_the_sun_up_to_the_charge_clamp():
    hold = core.deye_command(0.0, -3000.0, 51.2, levers="tou")   # self_balance: clamp open, program 6 SOC 5
    held = dict(hold, program_6_soc=100.0)
    r = core.deye_response(held, 4000.0, 0.0, 500.0, 0.5)
    assert r["batt_w"] == -3500.0 and r["grid_w"] == 0.0
    pv = core.deye_command(-3000.0, 0.0, 51.2, levers="tou")      # the idle record: charge clamp 0
    r = core.deye_response(pv, 4000.0, 0.0, 500.0, 0.5)
    assert r["batt_w"] == 0.0 and r["grid_w"] == -3500.0


def test_twin_zero_export_discharge_is_capped_by_program_6_power():
    """Measured 2026-10-21: program 6 power 300 in Zero Export To Load held the
    pack at 363 W DC against a 586 W house (asked = delivered in the twin)."""
    cmd = dict(core.DEYE_BASELINE, program_6_power=300.0)
    r = core.deye_response(cmd, 0.0, 0.0, 586.0, 0.5)
    assert r["batt_w"] == 300.0 and r["grid_w"] == 286.0


def test_twin_settles_a_tou_day_like_the_amps_day_up_to_the_amp_rounding():
    for plan in ((-4000.0, 3000.0, 1500.0, 400.0, 0.0), (300.0, 0.0, 100.0, 400.0, 0.0),
                 (-2000.0, 0.0, 3000.0, 400.0, 0.0), (0.0, -5000.0, 7000.0, 400.0, 0.0),
                 (2000.0, -3000.0, 1000.0, 400.0, 0.0), (0.0, 600.0, 0.0, 600.0, 0.0)):
        for act in ((5000.0, 700.0, 0.0, 0.0), (0.0, 1200.0, 600.0, 0.0), (0.0, 300.0, 0.0, 0.0)):
            a = core.settle_step(*plan, *act, 0.5, 48.2)
            t = core.settle_step(*plan, *act, 0.5, 48.2, levers="tou")
            for x, y in zip(a, t):
                assert y == pytest.approx(x, abs=0.5 * 51.2 + 0.1), (plan, act)


# ---- the writer tables -----------------------------------------------------------------

def test_tou_writer_fields_add_program_6_power_and_keep_the_never_list():
    assert set(core.WRITER_FIELDS_TOU) | set(core.WRITER_NEVER_TOU) == set(core.DEYE_BASELINE)
    assert core.WRITER_NEVER_TOU == ("energy_pattern", "zero_export_power", "export_surplus_power")
    assert core.WRITER_FIELDS_TOU == (
        "export_surplus", "battery_max_charging_current", "battery_max_discharging_current", "program_6_power",
        "microinverter_export_cut_off", "work_mode", "grid_peak_shaving",
        "battery_grid_charging_current", "battery_grid_charging", "program_6_soc")
    # program 6 power goes back only after the sale is closed (spec 2.2)
    assert core.RESTORE_ORDER_TOU == (
        "program_6_soc", "battery_grid_charging", "battery_grid_charging_current", "work_mode",
        "grid_peak_shaving", "export_surplus", "battery_max_charging_current", "program_6_power",
        "battery_max_discharging_current", "microinverter_export_cut_off")
    # the amps lists are the tou lists without program 6 power, in the same relative order
    assert tuple(f for f in core.WRITER_FIELDS_TOU if f != "program_6_power") == core.WRITER_FIELDS
    assert tuple(f for f in core.RESTORE_ORDER_TOU if f != "program_6_power") == core.RESTORE_ORDER
    assert core.WRITER_ENTITY_TOU["program_6_power"] == "number.inverter_program_6_power"
    assert {f: e for f, e in core.WRITER_ENTITY_TOU.items() if f != "program_6_power"} == core.WRITER_ENTITY
    assert core.writer_fields("tou") == core.WRITER_FIELDS_TOU and core.writer_fields("amps") == core.WRITER_FIELDS


def test_tou_entity_map_agrees_with_the_go_live_harness():
    import importlib.util, pathlib
    p = pathlib.Path(__file__).resolve().parents[1] / "golive" / "levers.py"
    spec = importlib.util.spec_from_file_location("levers", p)
    levers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(levers)
    for f, e in core.WRITER_ENTITY_TOU.items():
        assert levers.ALL[f] == e, f
    assert core.PLANT["writer_entities"]["program_6_power"] == "number.inverter_program_6_power"


def test_tou_knobs_carry_the_power_deadband():
    assert core.WRITER_KNOBS_TOU == dict(core.WRITER_KNOBS, levers="tou", program_power_deadband_w=1000.0)
    assert core.DEYE_PROGRAM_POWER_DEADBAND_W == 1000.0 and core.TRADE_FLOOR_W == 3000.0


# ---- trade floor ----------------------------------------------------------------------------

def test_tou_trade_floor_is_a_power_on_the_sale_and_the_idle_record_is_the_hold():
    small_sale, _ = core.compile_step(_step((-2500.0, 2500.0), "export"), 51.2, knobs=TOU)
    assert small_sale["intent"] == "export" and small_sale["program_6_power"] < 3000.0
    big_sale, _ = core.compile_step(_step((-3500.0, 3400.0), "export"), 51.2, knobs=TOU)
    assert big_sale["program_6_power"] >= 3000.0
    idle = _st(core.deye_command(0.0, 0.0, 51.2, levers="tou"))
    rec, held = core.trade_floor(big_sale, idle, levers="tou")
    assert held is False and rec is big_sale
    rec, held = core.trade_floor(small_sale, idle, levers="tou")
    assert held is True and rec["intent"] == "kept" and set(rec) - {"intent", "tier"} == set(core.WRITER_FIELDS_TOU)
    assert core.writer_diff(idle, rec, knobs=TOU) == {}
    gc = _st(core.deye_command(2000.0, -6000.0, 51.2, levers="tou"))
    rec, held = core.trade_floor(small_sale, gc, levers="tou")       # against a standing grid charge: idle = the hold
    assert held is True and rec["intent"] == "pv_export"
    assert rec["program_6_soc"] == 100.0 and rec["battery_grid_charging"] is False
    assert rec["battery_max_discharging_current"] == 240.0
    sale = _st(big_sale)
    rec, held = core.trade_floor(small_sale, sale, levers="tou")     # continues a standing sale
    assert held is False and rec is small_sale
    # the grid charge keeps its 60 A floor on its current
    small_gc = core.deye_command(2000.0, -2000.0, 51.2, levers="tou")
    assert core.trade_floor(small_gc, idle, levers="tou")[1] is True


# ---- the diff ---------------------------------------------------------------------------------

def test_tou_discharge_clamp_rests_at_240_and_any_move_is_written():
    rec = core.deye_command(0.0, 0.0, 51.2, levers="tou")
    st = _st(rec)
    assert core.writer_diff(st, rec, knobs=TOU) == {}
    # the amps idle record left 0 A standing: the tou hold takes it back to 240 through no deadband
    d = core.writer_diff(dict(st, battery_max_discharging_current=0.0), rec, knobs=TOU)
    assert d == {"battery_max_discharging_current": [0.0, 240.0]}
    d = core.writer_diff(dict(st, battery_max_discharging_current=230.0), rec, knobs=TOU)
    assert d == {"battery_max_discharging_current": [230.0, 240.0]}


def test_tou_program_power_moves_to_and_from_12000_always_and_through_the_deadband_between():
    sale = core.deye_command(-9000.0, 8000.0, 51.2, levers="tou")
    st = _st(sale)
    d = core.writer_diff(dict(st, program_6_power=12000.0), dict(sale, program_6_power=11500.0), knobs=TOU)
    assert d["program_6_power"] == [12000.0, 11500.0]                    # off the baseline: always
    d = core.writer_diff(dict(st, program_6_power=11500.0), dict(sale, program_6_power=12000.0), knobs=TOU)
    assert d["program_6_power"] == [11500.0, 12000.0]                    # back to it: always
    assert core.writer_diff(dict(st, program_6_power=5000.0), dict(sale, program_6_power=5900.0), knobs=TOU) == {}
    d = core.writer_diff(dict(st, program_6_power=5000.0), dict(sale, program_6_power=6000.0), knobs=TOU)
    assert d["program_6_power"] == [5000.0, 6000.0]                      # exactly the deadband is written
    d = core.writer_diff(dict(st, program_6_power=5000.0), dict(sale, program_6_power=6000.0),
                         knobs=dict(TOU, program_power_deadband_w=2000.0))
    assert d == {}


def _writes(frm, to):
    st = _st(frm)
    return [f for f, _v in core.order_writes(core.writer_diff(st, to, knobs=TOU))]


def test_tou_transitions_write_in_the_spec_order():
    """Spec 2.2, HOLD = 100."""
    idle = core.deye_command(0.0, 0.0, 51.2, levers="tou")
    sale, _ = core.compile_step(_step("export", "export"), 51.2, knobs=TOU)
    gc, _ = core.compile_step(_step("grid_charge", "grid_charge"), 51.2, knobs=TOU)
    supply, _ = core.compile_step(_step("self_supply", "self_supply"), 51.2, knobs=TOU)
    assert _writes(idle, sale) == ["program_6_soc", "battery_max_charging_current", "program_6_power",
                                   "work_mode", "grid_peak_shaving"]
    assert _writes(sale, idle) == ["work_mode", "grid_peak_shaving", "program_6_power",
                                   "battery_max_charging_current", "program_6_soc"]
    assert _writes(idle, gc) == ["battery_max_charging_current", "battery_grid_charging_current",
                                 "battery_grid_charging"]
    assert _writes(gc, idle) == ["battery_grid_charging", "battery_grid_charging_current",
                                 "battery_max_charging_current"]
    assert _writes(idle, supply) == ["program_6_soc", "battery_max_charging_current"]


# ---- the tick ---------------------------------------------------------------------------------

def test_tou_tick_lists_program_6_power_and_amps_tick_does_not():
    doc = core.writer_tick("live", BASE_TOU, _step("export", "export"), 51.2, NOW, knobs=TOU)
    assert "program_6_power" in doc["standing"] and doc["record"]["program_6_power"] < 12000.0
    assert "battery_max_discharging_current" not in doc["record"]
    assert [w[0] for w in doc["writes"]] == ["program_6_power", "work_mode", "grid_peak_shaving"]
    amps = core.writer_tick("live", {f: core.DEYE_BASELINE[f] for f in core.WRITER_FIELDS},
                            _step("export", "export"), 51.2, NOW)
    assert "program_6_power" not in amps["standing"]
    assert amps == core.writer_tick("live", {f: core.DEYE_BASELINE[f] for f in core.WRITER_FIELDS},
                                    _step("export", "export"), 51.2, NOW, knobs={"levers": "amps"})


def test_tou_tick_degrades_when_program_6_power_is_unavailable():
    doc = core.writer_tick("live", dict(BASE_TOU, program_6_power=None), _step("export", "export"), 51.2, NOW,
                           knobs=TOU)
    assert doc["status"] == "degraded" and "program_6_power" in doc["unavailable"]


def test_amps_tick_takes_a_leftover_program_power_back_to_12000_after_the_sale_is_closed():
    """Rollback (spec 9.5): the boolean off with a tou sale standing. The amps
    record does not carry program 6 power, so a standing value under 12 000
    would cap every amps sale; it goes back after the work mode."""
    st = dict(_st(core.compile_step(_step("export", "export"), 51.2, knobs=TOU)[0]))
    doc = core.writer_tick("live", st, _step("pv_export", "pv_export"), 51.2, NOW)
    order = [w[0] for w in doc["writes"]]
    assert ["program_6_power", 12000.0] in doc["writes"]
    assert order.index("work_mode") < order.index("program_6_power") < order.index("battery_max_discharging_current")
    assert "program_6_power" not in doc["standing"]            # the amps tick still lists the amps fields only
    # unread (None) or at the baseline: nothing to do
    for v in (None, 12000.0, "12000.0"):
        doc = core.writer_tick("live", dict(st, program_6_power=v), _step("pv_export", "pv_export"), 51.2, NOW)
        assert "program_6_power" not in doc["diff"]


# ---- the SOC-floor kill as the hold ---------------------------------------------------------

def test_tou_ceilings_keep_the_heat_cut_and_drop_the_zero_amp_kill():
    heat = core.heat_cut_amps(6.0, 53.0, "tou")
    assert core.writer_ceilings(soc_floor_tripped=True, heat_cut_a=heat, levers="tou") == heat
    assert core.writer_ceilings(soc_floor_tripped=True, levers="tou") == {}
    assert core.writer_ceilings(soc_floor_tripped=True) == {"battery_max_discharging_current": 0.0}


def test_writer_overrides_of_the_soc_floor_kill():
    assert core.writer_overrides(False) == {}
    assert core.writer_overrides(True) == {"program_6_soc": 100.0, "battery_grid_charging": False,
                                           "battery_grid_charging_current": 0.0,
                                           "work_mode": "Zero Export To Load", "grid_peak_shaving": True,
                                           "program_6_power": core.DEYE_PROGRAM_POWER_MAX_W}
    assert core.writer_overrides(True)["program_6_power"] == 12000.0


def test_tou_kill_stops_a_sale_with_the_hold_and_leaves_the_clamp_at_240():
    sale = _st(core.compile_step(_step("export", "export"), 51.2, knobs=TOU)[0])
    doc = core.writer_tick("live", sale, _step("export", "export"), 51.2, NOW, knobs=TOU,
                           overrides=core.writer_overrides(True))
    assert doc["overrides"] == core.writer_overrides(True)
    assert doc["record"].get("battery_max_discharging_current", 240.0) == 240.0
    assert doc["record"]["program_6_soc"] == 100.0
    # 2026-10-21: the sale's rate does not stay standing as a cap under the
    # kill (a grid loss in the hold finds the full 12 000). It goes back after the
    # work mode and peak shaving close the sale, so it never opens one.
    assert sale["program_6_power"] < 12000.0
    assert doc["writes"] == [["work_mode", "Zero Export To Load"], ["grid_peak_shaving", True],
                             ["program_6_power", 12000.0], ["program_6_soc", 100.0]]
    assert doc["safety_writes"] == doc["writes"]


def test_tou_kill_leaves_a_grid_charge_alone():
    gc = core.compile_step(_step("grid_charge", "grid_charge"), 51.2, knobs=TOU)[0]
    st = _st(gc)
    doc = core.writer_tick("live", st, _step("grid_charge", "grid_charge"), 51.2, NOW, knobs=TOU,
                           overrides=core.writer_overrides(True))
    assert doc["record"]["battery_grid_charging"] is True and doc["writes"] == [] and doc["safety_writes"] == []


def test_tou_kill_in_dry_turns_a_hand_set_switch_off_before_it_raises_program_6_soc():
    """Without that order a switch left on by hand plus a safety write of 100
    would start a grid charge."""
    st = dict(BASE_TOU, battery_grid_charging=True, battery_grid_charging_current=50.0)
    doc = core.writer_tick("dry", st, _step("export", "export"), 51.2, NOW, knobs=TOU,
                           overrides=core.writer_overrides(True))
    order = [w[0] for w in doc["safety_writes"]]
    assert order == ["battery_grid_charging", "battery_grid_charging_current", "program_6_soc"]
    assert doc["status"] == "dry"


def test_tou_kill_holds_in_every_mode_and_on_every_fallback_record():
    ov = core.writer_overrides(True)
    for mode, step, v in (("off", None, 51.2), ("live", None, 51.2), ("live", _step("export", "export"), None),
                          ("dry", _step("export", "export"), 51.2)):
        doc = core.writer_tick(mode, BASE_TOU, step, v, NOW, knobs=TOU, overrides=ov)
        assert doc["safety_writes"] == [["program_6_soc", 100.0]], (mode, doc["status"])


def test_no_overrides_leave_the_tick_exactly_as_before():
    a = core.writer_tick("live", BASE_TOU, _step("export", "export"), 51.2, NOW, knobs=TOU)
    b = core.writer_tick("live", BASE_TOU, _step("export", "export"), 51.2, NOW, knobs=TOU, overrides={})
    assert a == b


# ---- the shadow -----------------------------------------------------------------------------

def test_shadow_of_an_amps_tick_shows_the_hold_on_an_idle_step():
    amps_idle = {f: core.deye_command(0.0, 0.0, 51.2)[f] for f in core.WRITER_FIELDS}
    st = dict(amps_idle, program_6_power=12000.0)
    sh = core.writer_shadow("live", st, _step("pv_export", "pv_export"), 51.2, NOW)
    assert sh["shadow_record"]["program_6_soc"] == 100.0
    assert sh["shadow_diff"] == {"battery_max_discharging_current": [0.0, 240.0], "program_6_soc": [5.0, 100.0]}
    sale = core.writer_shadow("live", st, _step("export", "export"), 51.2, NOW)
    assert sale["shadow_record"]["program_6_power"] == core.calibrate_program_power(8000.0)
    # program 6 power unread (None): the shadow reads it as the baseline it would find
    sh2 = core.writer_shadow("live", amps_idle, _step("pv_export", "pv_export"), 51.2, NOW)
    assert sh2 == sh


# ---- review 2026-10-21 -------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["dry", "off"])
def test_review1_a_kill_outside_live_never_exempts_the_plans_grid_charge(mode):
    """Review finding 1: dry (and off) never write the plan's record, so its
    grid charge cannot exempt the switch. A switch on by hand at 100 A with
    program 6 SOC 5 must go off BEFORE program 6 SOC goes to 100, or the
    safety writes start a grid charge."""
    st = _st(core.baseline_record("tou"))
    st.update(battery_grid_charging=True, battery_grid_charging_current=100.0)
    doc = core.writer_tick(mode, st, _step("grid_charge", "grid_charge"), 51.2, NOW, knobs=TOU,
                           overrides=core.writer_overrides(True))
    assert doc["safety_writes"] == [["battery_grid_charging", False], ["battery_grid_charging_current", 0.0],
                                    ["program_6_soc", 100.0]]
    assert doc["record"].get("battery_grid_charging", False) is False


def test_review1_live_keeps_the_grid_charge_exemption():
    gc = core.compile_step(_step("grid_charge", "grid_charge"), 51.2, knobs=TOU)[0]
    doc = core.writer_tick("live", _st(gc), _step("grid_charge", "grid_charge"), 51.2, NOW, knobs=TOU,
                           overrides=core.writer_overrides(True))
    assert doc["record"]["battery_grid_charging"] is True and doc["safety_writes"] == []


AMPS_IDLE = {f: core.deye_command(0.0, 0.0, 51.2)[f] for f in core.WRITER_FIELDS}


def test_review3_a_kept_record_never_keeps_a_zero_amp_discharge():
    """Review finding 3: the flag on while the amps idle record (0 A) or the
    flag-off backstop's 0 A stands. A small sale keeps what stands, and what
    stands was a hold: under the TOU levers it is kept as the TOU hold, the
    clamp back at 240."""
    st = dict(AMPS_IDLE, program_6_power=12000.0)
    small, _ = core.compile_step(_step((-2500.0, 2500.0), "export"), 51.2, knobs=TOU)
    rec, held = core.trade_floor(small, st, levers="tou")
    assert held is True and rec["intent"] == "kept"
    assert rec["battery_max_discharging_current"] == 240.0 and rec["program_6_soc"] == 100.0
    d = core.writer_diff(st, rec, knobs=TOU)
    assert d == {"battery_max_discharging_current": [0.0, 240.0], "program_6_soc": [5.0, 100.0]}
    # a 0 A clamp under a standing grid charge: the clamp opens, the charge stays
    gc_zero = dict(st, battery_grid_charging=True, battery_grid_charging_current=50.0, program_6_soc=100.0)
    small_gc = core.deye_command(2000.0, -2000.0, 51.2, levers="tou")
    rec, _ = core.trade_floor(small_gc, gc_zero, levers="tou")
    assert rec["battery_max_discharging_current"] == 240.0 and rec["battery_grid_charging"] is True


def test_review9_a_kept_0_a_hold_is_the_tou_idle_record_with_the_grid_current_at_0():
    """Re-review: the switch reads off (possibly a phantom-held revert) with
    100 A of grid current standing. The kept hold is the TOU idle record, so
    the current goes to 0 as well, not only the clamp and program 6 SOC."""
    st = dict(_st(core.idle_record("amps"), core.WRITER_FIELDS), program_6_power=12000.0,
              battery_grid_charging=False, battery_grid_charging_current=100.0)
    doc = core.writer_tick("live", st, _step((-1500.0, 2500.0), (-1500.0, 2500.0)), 51.2, NOW, knobs=TOU)
    assert doc["held"] is True
    assert doc["writes"] == [["battery_grid_charging_current", 0.0], ["battery_max_discharging_current", 240.0],
                             ["program_6_soc", 100.0]]
    rec, _ = core.trade_floor(core.compile_step(_step((-1500.0, 2500.0), "export"), 51.2, knobs=TOU)[0], st,
                              levers="tou")
    idle = core.idle_record("tou")
    assert rec["intent"] == "kept" and {f: rec[f] for f in core.WRITER_FIELDS_TOU} == \
        {f: idle[f] for f in core.WRITER_FIELDS_TOU}


ZERO_STANDINGS = {
    "amps_idle": dict(AMPS_IDLE, program_6_power=12000.0),
    "backstop_0a": dict(BASE_TOU, battery_max_discharging_current=0.0),
    "amps_sale_0a": dict(BASE_TOU, battery_max_discharging_current=0.0, work_mode="Export First",
                         grid_peak_shaving=False),
    "amps_gc_0a": dict(BASE_TOU, battery_max_discharging_current=0.0, battery_grid_charging=True,
                       battery_grid_charging_current=80.0, program_6_soc=100.0),
    "baseline": BASE_TOU,
}
PLAN_ROWS = [(-9000.0, 8000.0), (-2500.0, 2500.0), (2000.0, -6000.0), (2000.0, -2000.0), (0.0, 800.0),
             (0.0, -5000.0), (-3000.0, 0.0), (0.0, 0.0), (-12000.0, 12300.0)]


@pytest.mark.parametrize("sname", sorted(ZERO_STANDINGS))
@pytest.mark.parametrize("mode", ["off", "dry", "live"])
@pytest.mark.parametrize("kill", [False, True])
def test_review3_under_the_flag_no_record_carries_a_zero_amp_discharge(sname, mode, kill):
    """Property over every intent, the trade floor's paths (kept, idle,
    continued), the fallbacks (stale, degraded, restore) and the kill: under
    the TOU levers the discharge clamp the record wants is never 0 A."""
    st = ZERO_STANDINGS[sname]
    steps = [_step(r, n, p_max=12330.0) for r in PLAN_ROWS for n in (r, (0.0, 0.0))]
    steps += [None, dict(_step("export", "export"), stale=True)]
    for step in steps:
        for pv, restore in ((51.2, False), (None, False), (51.2, True)):
            doc = core.writer_tick(mode, st, step, pv, NOW, knobs=TOU, restore=restore,
                                   ceilings=core.writer_ceilings(soc_floor_tripped=kill, levers="tou"),
                                   overrides=core.writer_overrides(kill))
            want = doc["record"].get("battery_max_discharging_current", 240.0)
            assert want == 240.0, (sname, mode, kill, step and step["row"], pv, restore, doc["status"])


# ---- no safety path caps the discharge clamp under the flag (2026-10-21) ----------------
#
# "The whole point is to not cap the amps on the battery anymore." The kill takes
# program 6 power back to 12 000 too; the heat cut caps the discharge side through
# program 6 power; the charge fields keep their amp ceilings. Off-grid is the
# exception: the Deye ignores program 6 SOC there, and that is accepted.

CHARGE_HEAT_FIELDS = ("battery_max_charging_current", "battery_grid_charging_current")


def test_tou_heat_cut_caps_program_6_power_and_the_charge_currents_never_the_discharge_clamp():
    amps = core.heat_cut_amps(6.0, 53.0)
    tou = core.heat_cut_amps(6.0, 53.0, "tou")
    assert set(tou) == set(CHARGE_HEAT_FIELDS) | {"program_6_power"}
    for f in CHARGE_HEAT_FIELDS:
        assert tou[f] == amps[f]
    # the cut is a port power; the setting that lets it out, down to 100 W
    assert core.HEAT_CUT_STEP_W == 100.0
    assert tou["program_6_power"] == (core.calibrate_program_power(6000.0) // 100.0) * 100.0 == 5700.0
    assert core.heat_cut_amps(6.0, 53.0, "amps") == amps                  # amps unchanged
    assert "battery_max_discharging_current" in amps


def test_tou_heat_cut_program_power_does_not_move_with_the_pack_voltage():
    w = [core.heat_cut_amps(6.0, v, "tou")["program_6_power"] for v in (48.0, 53.0, 56.5, None)]
    assert w == [5700.0] * 4


def test_tou_heat_cut_power_zero_or_missing_disables_it():
    assert core.heat_cut_amps(0.0, 53.0, "tou") == {} and core.heat_cut_amps(None, 53.0, "tou") == {}


def test_tou_ceilings_never_hold_the_discharge_clamp_even_when_handed_amps_heat():
    ceil = core.writer_ceilings(soc_floor_tripped=True, heat_cut_a=core.heat_cut_amps(6.0, 53.0), levers="tou")
    assert "battery_max_discharging_current" not in ceil
    amps = core.writer_ceilings(soc_floor_tripped=True, heat_cut_a=core.heat_cut_amps(6.0, 53.0))
    assert amps["battery_max_discharging_current"] == 0.0                  # amps: the 0 A kill stands


def test_tou_heat_cut_caps_a_sale_through_program_6_power_and_leaves_the_clamp_at_240():
    heat = core.heat_cut_amps(6.0, 53.0, "tou")
    doc = core.writer_tick("live", BASE_TOU, _step("export", "export"), 51.2, NOW, knobs=TOU,
                           ceilings=core.writer_ceilings(heat_cut_a=heat, levers="tou"))
    assert doc["record"]["program_6_power"] == 5700.0
    assert "battery_max_discharging_current" not in doc["record"]          # the 240 A baseline
    assert ["program_6_power", 5700.0] in doc["writes"]
    assert "battery_max_discharging_current" not in [w[0] for w in doc["writes"]]


def test_tou_heat_cut_lowers_a_standing_full_program_power_in_every_mode():
    heat = core.heat_cut_amps(6.0, 53.0, "tou")
    for mode, step in (("off", None), ("dry", _step("pv_export", "pv_export")), ("live", None)):
        doc = core.writer_tick(mode, BASE_TOU, step, 51.2, NOW, knobs=TOU,
                               ceilings=core.writer_ceilings(heat_cut_a=heat, levers="tou"))
        assert ["program_6_power", 5700.0] in doc["safety_writes"], mode


def test_the_kill_never_lifts_program_6_power_over_the_heat_cut():
    """Kill and heat at once: the override's 12 000 does not undo the heat
    ceiling (an override never exceeds a ceiling on the same field)."""
    heat = core.heat_cut_amps(6.0, 53.0, "tou")
    sale = _st(core.compile_step(_step("export", "export"), 51.2, knobs=TOU)[0])
    for mode in ("off", "dry", "live"):
        doc = core.writer_tick(mode, sale, _step("export", "export"), 51.2, NOW, knobs=TOU,
                               ceilings=core.writer_ceilings(soc_floor_tripped=True, heat_cut_a=heat, levers="tou"),
                               overrides=core.writer_overrides(True))
        assert doc["record"]["program_6_power"] == 5700.0, mode
        assert [w for w in doc["writes"] if w[0] == "program_6_power"] == [["program_6_power", 5700.0]], mode
        assert doc["record"]["program_6_soc"] == 100.0


def test_the_shadow_kill_takes_a_sale_rate_back_to_12000():
    st = dict(BASE_TOU, program_6_power=5000.0)
    sh = core.writer_shadow("live", st, _step("export", "export"), 51.2, NOW,
                            ceilings=core.writer_ceilings(soc_floor_tripped=True, levers="tou"),
                            overrides=core.writer_overrides(True))
    assert sh["shadow_diff"]["program_6_power"] == [5000.0, 12000.0]
    assert "program_6_power" not in sh["shadow_record"]                    # 12 000 is the baseline


def test_the_shadow_heat_cut_caps_program_6_power_not_the_discharge_clamp():
    heat = core.heat_cut_amps(6.0, 53.0, "tou")
    amps_st = {f: core.DEYE_BASELINE[f] for f in core.WRITER_FIELDS}
    sh = core.writer_shadow("live", amps_st, _step("export", "export"), 51.2, NOW,
                            ceilings=core.writer_ceilings(heat_cut_a=heat, levers="tou"))
    assert sh["shadow_record"]["program_6_power"] == 5700.0
    assert "battery_max_discharging_current" not in sh["shadow_record"]
    assert "battery_max_discharging_current" not in sh["shadow_diff"]


@pytest.mark.parametrize("sname", sorted(ZERO_STANDINGS))
@pytest.mark.parametrize("mode", ["off", "dry", "live"])
@pytest.mark.parametrize("kill", [False, True])
@pytest.mark.parametrize("hot", [False, True])
def test_under_the_flag_no_safety_path_writes_the_discharge_clamp_below_240(sname, mode, kill, hot):
    """Property over the intents, the trade floor, the fallbacks, the kill and
    the heat cut: under the TOU levers no record wants, and no tick writes, a
    discharge clamp under 240 A. Under the kill program 6 power stands at
    12 000, or at the heat cut when that is lower."""
    st = ZERO_STANDINGS[sname]
    heat = core.heat_cut_amps(6.0, 53.0, "tou") if hot else {}
    steps = [_step(r, n, p_max=12330.0) for r in PLAN_ROWS for n in (r, (0.0, 0.0))]
    steps += [None, dict(_step("export", "export"), stale=True)]
    for step in steps:
        for pv, restore in ((51.2, False), (None, False), (51.2, True)):
            doc = core.writer_tick(mode, st, step, pv, NOW, knobs=TOU, restore=restore,
                                   ceilings=core.writer_ceilings(soc_floor_tripped=kill, heat_cut_a=heat, levers="tou"),
                                   overrides=core.writer_overrides(kill))
            ctx = (sname, mode, kill, hot, step and step["row"], pv, restore)
            assert doc["record"].get("battery_max_discharging_current", 240.0) == 240.0, ctx
            for f, v in doc["writes"] + doc["safety_writes"]:
                assert f != "battery_max_discharging_current" or float(v) == 240.0, ctx
            if kill:
                assert doc["record"].get("program_6_power", 12000.0) == (5700.0 if hot else 12000.0), ctx


# ---- a sub-240 clamp left standing goes back to 240 (coordinator 2026-10-21, item 5c) -------
#
# The flag goes on while an amps heat cut (115 A) or an amps sale (150 A) stands.
# Under the TOU levers the clamp is a limiter only: every record, the kept record
# of the trade floor included, wants 240, so the next tou tick writes 240.

SUB_240 = {
    "heat_115": dict(BASE_TOU, battery_max_discharging_current=115.0),
    "heat_115_charges": dict(BASE_TOU, battery_max_discharging_current=115.0, battery_max_charging_current=115.0,
                             program_6_soc=100.0),
    "sale_150_ended": dict(BASE_TOU, battery_max_discharging_current=150.0),
}


def test_a_kept_record_takes_a_standing_115_a_clamp_back_to_240():
    st = SUB_240["heat_115"]
    small, _ = core.compile_step(_step((-2500.0, 2500.0), "export"), 51.2, knobs=TOU)
    rec, held = core.trade_floor(small, st, levers="tou")
    assert held is True and rec["intent"] == "kept"
    assert rec["battery_max_discharging_current"] == 240.0
    # amps keeps what stands, as before
    amps_rec, _ = core.trade_floor(core.compile_step(_step((-2500.0, 2500.0), "export"), 51.2)[0],
                                   {f: st[f] for f in core.WRITER_FIELDS})
    assert amps_rec["battery_max_discharging_current"] == 115.0


def test_the_next_tou_tick_after_an_amps_heat_cut_writes_240():
    st = SUB_240["heat_115"]
    doc = core.writer_tick("live", st, _step((-2500.0, 2500.0), (-2500.0, 2500.0)), 51.2, NOW, knobs=TOU)
    assert doc["held"] is True
    assert ["battery_max_discharging_current", 240.0] in doc["writes"]


def test_the_shadow_shows_the_240_a_write_after_an_amps_heat_cut():
    amps_st = {f: SUB_240["heat_115"][f] for f in core.WRITER_FIELDS}
    sh = core.writer_shadow("live", amps_st, _step((-2500.0, 2500.0), (-2500.0, 2500.0)), 51.2, NOW)
    assert sh["shadow_diff"]["battery_max_discharging_current"] == [115.0, 240.0]


@pytest.mark.parametrize("sname", sorted(SUB_240))
@pytest.mark.parametrize("mode", ["off", "dry", "live"])
@pytest.mark.parametrize("kill", [False, True])
def test_under_the_flag_a_sub_240_clamp_is_always_taken_back_to_240(sname, mode, kill):
    st = SUB_240[sname]
    steps = [_step(r, n, p_max=12330.0) for r in PLAN_ROWS for n in (r, (0.0, 0.0))]
    steps += [None, dict(_step("export", "export"), stale=True)]
    for step in steps:
        for pv, restore in ((51.2, False), (None, False), (51.2, True)):
            doc = core.writer_tick(mode, st, step, pv, NOW, knobs=TOU, restore=restore,
                                   ceilings=core.writer_ceilings(soc_floor_tripped=kill, levers="tou"),
                                   overrides=core.writer_overrides(kill))
            ctx = (sname, mode, kill, step and step["row"], pv, restore, doc["status"])
            assert doc["record"].get("battery_max_discharging_current", 240.0) == 240.0, ctx
            assert doc["diff"].get("battery_max_discharging_current", [None, 240.0])[1] == 240.0, ctx


# ---- the settled lane compiles the writer's lever set ---------------------------------
#
# settle_step takes `levers`; the lanes that call it (virtual_day, so the display
# slices, plan_soc's settled SOC and the ladder's actual rung, and the A/B
# tester) take the day's lever set from DayActuals.levers. None is amps, so
# every amps lane and every golden stays byte for byte.

def _spy_settle(monkeypatch, fn):
    """Record the `levers` of every settle_step call made from `fn`'s module."""
    seen = []
    real = fn.__globals__["settle_step"]

    def spy(*a, **k):
        seen.append(k.get("levers", "amps"))
        return real(*a, **k)
    monkeypatch.setitem(fn.__globals__, "settle_step", spy)
    return seen


def test_day_actuals_carry_the_lever_set_and_amps_leaves_inp_unchanged():
    assert core.DayActuals().levers is None
    tou = core.DayActuals.of({"pv_w": [1.0]}, False, levers="tou")
    assert tou.levers == "tou"
    assert tou.to_inp("actual_")["levers"] == "tou" and tou.to_inp("prev_")["prev_levers"] == "tou"
    assert core.DayActuals.from_inp(tou.to_inp("prev_"), "prev_").levers == "tou"
    amps = core.DayActuals.of({"pv_w": [1.0]}, False)
    assert "levers" not in amps.to_inp("actual_") and "prev_levers" not in amps.to_inp("prev_")


@pytest.mark.parametrize("levers, want", [(None, "amps"), ("amps", "amps"), ("tou", "tou")])
def test_virtual_day_settles_with_the_days_lever_set(monkeypatch, levers, want):
    from golden import fixtures as F
    seen = _spy_settle(monkeypatch, core.virtual_day)
    act = F.actuals_for_day(core, date(2026, 9, 5))
    vd = core.virtual_day(F.PLANS, date(2026, 9, 5), F.TZ, F.local(2026, 9, 6),
                          core.DayActuals.of(act, False, levers=levers))
    assert vd is not None and seen and set(seen) == {want}


def test_a_tou_virtual_day_differs_from_the_amps_day_only_by_the_amp_rounding():
    from golden import fixtures as F
    act = F.actuals_for_day(core, date(2026, 9, 5))
    a = core.virtual_day(F.PLANS, date(2026, 9, 5), F.TZ, F.local(2026, 9, 6), core.DayActuals.of(act, False))
    t = core.virtual_day(F.PLANS, date(2026, 9, 5), F.TZ, F.local(2026, 9, 6),
                         core.DayActuals.of(act, False, levers="tou"))
    for k in ("p_grid_w", "p_batt_w"):
        for x, y in zip(a[k], t[k]):
            assert (x is None) == (y is None) and (x is None or y == pytest.approx(x, abs=0.5 * 51.2 + 0.2)), k


def test_the_ladders_actual_rung_settles_with_the_days_lever_set(monkeypatch):
    from golden import fixtures as F
    run_actual = core.ladder_day.__globals__["_run_actual"]
    seen = _spy_settle(monkeypatch, core.virtual_day)
    act = F.actuals_for_day(core, date(2026, 9, 5))
    run_actual(F.PLANS, date(2026, 9, 5), F.TZ, act, core.CAPACITY_KWH, 0.05, levers="tou")
    assert seen and set(seen) == {"tou"}


def test_the_ladder_hands_the_inputs_lever_set_to_the_actual_rung(monkeypatch):
    from golden import fixtures as F
    got = {}

    def fake(*a, **k):
        got.update(k)
        return {"status": "no_chain", "solves": 0}
    monkeypatch.setitem(core.ladder_day.__globals__, "_run_actual", fake)
    n = core.expected_steps(date(2026, 9, 5), F.TZ)
    act = {k: [0.0] * n for k in ("pv_w", "load_w", "grid_w", "batt_dc_w")}
    core.ladder_day(F.PLANS, "http://stub", "2026-09-05", F.TZ, [], {"day": act, "levers": "tou"}, None,
                    rungs=("actual",))
    assert got.get("levers") == "tou"


def test_the_ab_executed_lane_and_the_variant_settle_with_the_days_lever_set(monkeypatch):
    from golden import fixtures as F
    day = date(2026, 9, 5)
    seen_vd = _spy_settle(monkeypatch, core.virtual_day)
    ab_inputs = core.ab_walk.__globals__["_ab_inputs"]
    act = dict(F.actuals_for_day(core, day))
    midnight = core.local_midnight(day, F.TZ)
    n = core.expected_steps(day, F.TZ)
    executed, _solves, _err = ab_inputs(F.PLANS, day, F.TZ, {}, act, 30, n, midnight, levers="tou")
    assert executed is not None and set(seen_vd) == {"tou"}
    ab_settle = core.ab_walk.__globals__["_ab_settle"]
    seen = _spy_settle(monkeypatch, core.ab_walk)
    rows = [{"P_grid": -3000.0, "P_batt": 2500.0, "P_PV": 0.0, "P_Load": 500.0, "P_PV_curtailment": 0.0,
             "unit_prod_price": 0.2, "unit_load_cost": 0.3, "SOC_opt": 0.5}]
    lanes = {k: [None] * n for k in ("soc_pct", "p_grid_w", "p_batt_w", "pv_curtail_w", "micro_cut_w",
                                      "p_pv_w", "p_load_w", "believed_soc_pct", "buy", "sell", "clamp_a")}
    t = midnight + timedelta(hours=20)
    ab_settle(rows, [0.0], [False], [t], t, t + timedelta(minutes=15), day, midnight, [0.0] * n, [600.0] * n,
              [0.0] * n, 0.5, "closed", core.CAPACITY_KWH, core.ETA_C, core.ETA_D, lanes, levers="tou")
    assert seen == ["tou"]


def test_day_levers_reads_the_writer_archive(tmp_path):
    from golden import fixtures as F
    wd = str(tmp_path / "writer")
    assert core.day_levers(wd, date(2026, 9, 6)) is None                        # no file: amps
    core.append_tick(wd, F.local(2026, 9, 6, 1, 0), {"mode": "live", "levers": "amps"})
    core.append_tick(wd, F.local(2026, 9, 6, 2, 0), {"mode": "live"})            # a tick from before the flag
    assert core.day_levers(wd, date(2026, 9, 6)) is None
    core.append_tick(wd, F.local(2026, 9, 6, 20, 0), {"mode": "dry", "levers": "tou"})
    assert core.day_levers(wd, date(2026, 9, 6)) == "tou"


# ---- the write-budget walk (an internal tool) under the TOU levers ----------

def _walk_mod():
    import importlib.util, pathlib
    p = pathlib.Path(__file__).resolve().parents[1] / "writer_walk.py"
    spec = importlib.util.spec_from_file_location("writer_walk_tou", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_walk_tracks_a_tou_sale_through_program_6_power():
    """Under the TOU levers the sale's rate is program 6 power: the standing
    setting lets program_power_port_w(setting) out of the port, up to what
    the 240 A clamp delivers. The amps account stays on the clamp."""
    wm = _walk_mod()
    row = {"P_grid": -9000.0, "P_batt": 8000.0, "unit_prod_price": 0.10, "unit_load_cost": 0.25}
    rec = core.deye_command(-9000.0, 8000.0, 51.2, levers="tou")
    rec["program_6_power"] = core.calibrate_program_power(8000.0)
    st = _st(rec)
    assert wm.track(rec, st, row, 51.2, levers="tou") == (0.0, 0.0, 0.0)            # the setting lets 8 000 W out
    low = dict(st, program_6_power=6000.0)
    kwh, eur, net = wm.track(rec, low, row, 51.2, levers="tou")
    assert kwh == pytest.approx((8000.0 - core.program_power_port_w(6000.0)) * 0.25 / 1000.0, abs=1e-6)
    assert eur == pytest.approx(kwh * 0.10, abs=1e-6) and net < 0.0
    full = dict(st, program_6_power=12000.0)                                         # the clamp binds at 12 000
    big = dict(row, P_batt=12330.0)
    kwh, _eur, _net = wm.track(rec, full, big, 51.2, levers="tou")
    port = core.deye_delivered_a("battery_max_discharging_current", 240.0) * 51.2
    assert kwh == pytest.approx((12330.0 - port) * 0.25 / 1000.0, abs=1e-6)


def _walk_ticks(rows):
    seq = [{"P_grid": g, "P_batt": b, "unit_prod_price": 0.2, "unit_load_cost": 0.25, "P_PV_curtailment": 0.0,
            "SOC_opt": 0.5} for g, b in rows]
    ticks = []
    for i, r in enumerate(seq):
        nxt = seq[i + 1] if i + 1 < len(seq) else None
        ticks.append((f"t{i}", {"row": r, "next_row": nxt, "micro_cut": False, "next_micro_cut": False,
                                "stale": False, "plan_ts": "x", "index": i}, 51.2))
    return ticks


def test_walk_under_the_tou_levers_keeps_a_small_sale_off_through_the_power_floor():
    """The TOU trade floor is 3 000 W on program 6 power: a 2 kW sale from idle stays unwritten."""
    wm = _walk_mod()
    counts, _a, _l, _s = wm.walk(_walk_ticks([(0.0, 0.0), (-2400.0, 2000.0), (0.0, 0.0)]), {"levers": "tou"})
    assert "program_6_power" not in counts and "work_mode" not in counts


def test_walk_under_the_tou_levers_writes_program_6_power_and_never_the_clamp():
    wm = _walk_mod()
    ticks = _walk_ticks([(0.0, 0.0), (-9000.0, 8000.0), (-7000.0, 6000.0), (0.0, 0.0), (0.0, 800.0),
                         (2000.0, -6000.0), (0.0, 0.0)])
    counts, acct, _log, switches = wm.walk(ticks, {"levers": "tou"})
    assert counts.get("program_6_power", 0) >= 3 and "battery_max_discharging_current" not in counts
    assert counts.get("program_6_soc", 0) >= 2                                       # in and out of the hold
    amps, _a, _l, _s = wm.walk(ticks)
    assert "program_6_power" not in amps and amps.get("battery_max_discharging_current", 0) >= 3
