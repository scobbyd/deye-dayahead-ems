"""Put the repo on the path for the tests.

  repo root            `import emhasscore`, `import backtest`
  ha/pyscript_helpers  the emhass_core facade the wrapper loads by file path;
                       the tests import it the same way (`import emhass_core`)
  tests/               the golden package (test_golden.py, golden/build.py)
"""
import pathlib
import sys

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT / "ha" / "pyscript_helpers"))
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(ROOT))


# Tests synced from the reference site that need what this repo does not ship:
# its archived plans and writer ticks (real household data), or its internal
# go-live tools. They run on the reference site and skip here.
import pytest  # noqa: E402

HAVE_SITE_DATA = (TESTS / "golden" / "plans").is_dir()
NEEDS_SITE_DATA = {
    "test_writer_day_0905_never_writes_a_dangerous_field_the_plan_did_not_import",
    "test_virtual_day_soc_anchor_resets_the_pack_at_a_step_and_at_zero_equals_soc_start",
    "test_virtual_day_takes_the_measured_pack_meter_and_soc_over_the_past_in_live_mode",
    "test_virtual_day_charges_the_loss_back_only_where_no_meter_settled",
    "test_guard_against_the_archive_of_2026_09_26_saves_exactly_the_six_phantom_writes",
    "test_rolled_slices_and_rehydrate_carry_yesterdays_anchor_and_measured_lanes",
    "test_ladder_actual_rung_takes_the_anchor_and_the_measured_lanes_on_a_live_day",
    # the thermal run_plan tests solve on the golden archive (fixtures.tmp_archive)
    "test_run_plan_disabled_thermal_is_archived_as_disabled",
    "test_run_plan_excludes_the_ac_circuit_of_each_zone_sent",
    "test_run_plan_http_500_relaxes_then_strips_like_an_infeasible_solve",
    "test_run_plan_http_500_then_optimal_is_relaxed",
    "test_run_plan_infeasible_then_transport_error_stops_after_the_relaxed_solve",
    "test_run_plan_input_error_is_archived_and_the_battery_plans",
    "test_run_plan_null_constant_is_not_sent_and_the_battery_plans",
    "test_run_plan_raising_heat_topology_is_not_sent_and_the_battery_plans",
    "test_run_plan_thermal_fallback_strips_after_two_failures",
    "test_run_plan_thermal_fallback_strips_after_two_http_failures",
    "test_run_plan_thermal_http_failure_then_relaxed_optimal",
    "test_run_plan_thermal_not_sent_leaves_load_unreduced",
    "test_run_plan_thermal_relaxed_solve_stops_the_fallback",
    "test_run_plan_thermal_three_http_failures_end_without_a_plan",
    "test_run_plan_transport_error_ends_the_quarter_without_relaxing",
    "test_run_plan_without_thermal_key_adds_no_thermal_keys",
    "test_run_plan_without_thermal_key_ignores_the_ac_histories",
    "test_stripped_fallback_restores_the_ac_circuits_to_the_load_forecast",
    "test_deadline_thermal_solve_carries_a_solver_limit_and_the_battery_solve_none",
    "test_deadline_timed_out_thermal_solve_goes_straight_to_the_battery_solve",
    "test_deadline_passed_sends_nothing_more_and_ends_the_quarter",
    "test_without_deadline_no_solver_limit_goes_out",
    "test_virtual_day_settles_with_the_days_lever_set",
    "test_a_tou_virtual_day_differs_from_the_amps_day_only_by_the_amp_rounding",
    "test_the_ladders_actual_rung_settles_with_the_days_lever_set",
    "test_the_ladder_hands_the_inputs_lever_set_to_the_actual_rung",
    "test_the_ab_executed_lane_and_the_variant_settle_with_the_days_lever_set",
}
NEEDS_SITE_TOOL = {
    "test_writer_entity_map_agrees_with_the_go_live_harness",
    "test_writer_review_flags_an_off_tick_that_left_a_diff_standing",
    "test_walk_tracking_prices_the_gap_between_the_standing_register_and_the_plan",
    "test_walk_tracking_reports_the_signed_value_at_the_step_price",
    "test_tou_entity_map_agrees_with_the_go_live_harness",
    "test_walk_tracks_a_tou_sale_through_program_6_power",
    "test_walk_under_the_tou_levers_keeps_a_small_sale_off_through_the_power_floor",
    "test_walk_under_the_tou_levers_writes_program_6_power_and_never_the_clamp",
}

# Matched on the full test id: the reference site's battery deep-test package
# (not shipped) is one parameter of the YAML sweeps, the writer package the other.
NEEDS_SITE_PACKAGE = {
    "test_every_yaml_program_power_12000_write_comes_after_the_sale_is_closed[parts1]",
    "test_every_yaml_discharge_write_under_240_runs_only_with_the_flag_off[parts1]",
    "test_the_deep_test_cell_guard_sets_the_tou_hold_under_the_flag",
}


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.name in NEEDS_SITE_PACKAGE:
            item.add_marker(pytest.mark.skip(reason="uses a package of the reference site (not shipped)"))
        elif item.originalname in NEEDS_SITE_TOOL:
            item.add_marker(pytest.mark.skip(reason="uses an internal go-live tool of the reference site (not shipped)"))
        elif item.originalname in NEEDS_SITE_DATA and not HAVE_SITE_DATA:
            item.add_marker(pytest.mark.skip(reason="golden data absent (real household data, not shipped)"))
