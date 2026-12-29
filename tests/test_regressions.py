"""Regression tests: status labels, custom machine names, averaged baseline, and warm starts."""

from dataclasses import replace
import json
import math
from pathlib import Path
import shutil

import numpy as np
import pandas as pd
import pytest

from scripts.run_month import result_tag
from src.bound import BoundResult, cost_lower_bound, energy_lower_bound
from src.cli import main as cli_main
from src.costing import validate_schedule_independently
from src.data import Job, Machine, Operation, generate_controlled_dataset, load_tariff, save_dataset_to_csv
from src.export import build_comparison_dataframe
from src.solver import (
    MultiSeedBlindResult,
    min_feasible_kw_cap,
    solve_asap,
    solve_cpsat,
    solve_cpsat_price_blind_multiseed,
    solve_edd,
    solve_lowest_peak,
)

ROOT = Path(__file__).resolve().parents[1]
EU = load_tariff(ROOT / "config" / "tariff_eu_delu.json")


def test_timeout_is_not_reported_as_infeasible():
    machines, jobs, ops, _ = generate_controlled_dataset(seed=2001, target_bottleneck_util=0.6)
    timed_out = solve_cpsat(machines, jobs, ops, EU, 95.0, 288, use_price=False, max_deterministic_time=1e-6)
    assert timed_out.status == "no-schedule"
    assert not timed_out.solved
    # Stage B passes the label on instead of inventing a proof
    assert solve_cpsat(machines, jobs, ops, EU, 95.0, 288, stage_a_result=timed_out).status == "no-schedule"

    multi = solve_cpsat_price_blind_multiseed(machines, jobs, ops, EU, 95.0, 288, seeds=(1, 2), max_deterministic_time=1e-6)
    assert (multi.status, multi.n_infeasible, multi.n_no_schedule) == ("no-schedule", 0, 2)
    # A cap below one running machine really is infeasible
    assert solve_cpsat(machines, jobs, ops, EU, 50.0, 288, use_price=False).status == "infeasible"


def test_edd_running_out_of_room_proves_nothing():
    # J1 is due first, so EDD places its long first operation first and strands J2. Swapping them fits.
    machines = [Machine("M1", "A", 0.0, 10.0, 0.0), Machine("M2", "B", 0.0, 10.0, 0.0)]
    jobs = [Job("J1", "A", 1, 0, 5), Job("J2", "B", 1, 0, 6)]
    ops = [Operation("J1", 0, "M1", 4), Operation("J2", 0, "M1", 2), Operation("J2", 1, "M2", 4)]
    edd = solve_edd(machines, jobs, ops, EU, kw_cap=50.0, fixed_horizon_slots=6)
    assert edd.status == "no-schedule"
    assert solve_cpsat(machines, jobs, ops, EU, 50.0, 6, use_price=False).status == "tardiness-optimal"


def test_run_accepts_machines_with_other_names(tmp_path):
    machines, jobs, ops, _ = generate_controlled_dataset(seed=1001, target_bottleneck_util=0.4)
    names = {"M1": "HEATER", "M2": "FURNACE", "M3": "CNC"}
    save_dataset_to_csv(
        tmp_path / "in",
        [replace(m, machine_id=names[m.machine_id]) for m in machines],
        jobs,
        [replace(o, machine_id=names[o.machine_id]) for o in ops],
    )
    assert cli_main(["run", "--tariff", str(ROOT / "config" / "tariff_eu_delu.json"), "--data-dir", str(tmp_path / "in"),
                     "--cap", "120", "--det-time", "0.5", "--out-dir", str(tmp_path / "out")]) == 0
    load = pd.read_excel(tmp_path / "out" / "schedule_120kw.xlsx", sheet_name="Load_Profile_15min")
    parts = load[["PriceAware_HEATER_kW", "PriceAware_FURNACE_kW", "PriceAware_CNC_kW"]].sum(axis=1)
    assert np.allclose(parts, load["PriceAware_Total_kW"])


def test_unused_machine_does_not_raise_cap_or_bound():
    machines = [Machine("M1", "Press", 0.0, 10.0, 0.0), Machine("BIG", "Idle giant", 0.0, 500.0, 0.0)]
    jobs, ops = [Job("J1", "Part", 1, 0, 96)], [Operation("J1", 0, "M1", 4)]
    assert min_feasible_kw_cap(machines, ops) == 10.0
    res = solve_cpsat(machines, jobs, ops, EU, 600.0, 96)
    assert (res.status, res.peak_kw) == ("optimal", 10.0)
    bound = cost_lower_bound(machines, jobs, ops, EU, 600.0, 96, 0, max_deterministic_time=5.0)
    assert res.total_bill_objective - 0.5 < bound.lower_bound <= res.total_bill_objective + 1e-6


def test_comparison_table_averages_the_demand_charge():
    machines, jobs, ops, _ = generate_controlled_dataset(seed=1001, target_bottleneck_util=0.4)
    edd = solve_edd(machines, jobs, ops, EU, kw_cap=120.0)
    blind = solve_cpsat_price_blind_multiseed(machines, jobs, ops, EU, 120.0, 288, seeds=(101, 202),
                                              max_deterministic_time=1.0, warm_start_ops=edd.scheduled_ops)
    skewed = MultiSeedBlindResult(**{**vars(blind), "mean_monthly_demand_charge": 1234.5})
    table = build_comparison_dataframe(edd, skewed, edd, tariff=EU)
    assert table["Monthly_Demand_Charge_EUR_Measured"].iloc[1] == 1234.5


@pytest.mark.parametrize("peak_floor_kw", [0.0, 110.0])
def test_price_aware_never_loses_to_a_known_schedule(peak_floor_kw):
    machines, jobs, ops, _ = generate_controlled_dataset(seed=2003, target_bottleneck_util=0.6)
    edd = solve_edd(machines, jobs, ops, EU, kw_cap=120.0)
    h = edd.horizon_slots
    blind = solve_cpsat(machines, jobs, ops, EU, 120.0, h, use_price=False, max_deterministic_time=2.0,
                        warm_start_ops=edd.scheduled_ops)
    early = solve_asap(machines, jobs, ops, EU, 120.0, h, blind.total_weighted_tardiness,
                       warm_start_ops=blind.scheduled_ops, max_deterministic_time=2.0)

    def cost(r):
        return r.energy_cost_bdt + 1.5 * h / 288 * max(r.peak_kw, peak_floor_kw)

    # Almost no search time: the result must still be at least as cheap as what was handed in
    for limit in (1e-6, 0.5):
        aware = solve_cpsat(machines, jobs, ops, EU, 120.0, h, stage_a_result=blind, known_schedules=[early],
                            max_deterministic_time=limit, peak_floor_kw=peak_floor_kw)
        assert aware.solved
        assert cost(aware) <= min(cost(blind), cost(early)) + 1e-6
        assert aware.total_weighted_tardiness <= blind.total_weighted_tardiness
        assert validate_schedule_independently(machines, jobs, ops, aware.scheduled_ops, 120.0, h) == []


def test_power_finer_than_the_model_resolution_is_refused():
    # Rounding 66.25 kW to 0.1 kW once produced a "proven" lowest peak above the true one
    machines, jobs, ops, _ = generate_controlled_dataset(seed=1001, target_bottleneck_util=0.4)
    fine = [replace(m, startup_spike_kw=m.startup_spike_kw * 0.75) for m in machines]
    with pytest.raises(ValueError, match="multiple of 0.1"):
        solve_lowest_peak(fine, jobs, ops, EU, 120.0, 288, 1000)
    with pytest.raises(ValueError, match="multiple of 0.1"):
        energy_lower_bound(fine, jobs, ops, EU, 120.0, 288, 1000)
    with pytest.raises(ValueError, match="multiple of 0.1"):
        solve_cpsat(fine, jobs, ops, EU, 120.0, 288, use_price=False)


def test_energy_bound_holds_when_the_search_never_starts(tmp_path):
    prices = tmp_path / "negative.csv"
    prices.write_text("price_eur_per_kwh\n" + "-0.05\n" * 288)
    tariff = replace(EU, price_csv=str(prices), price_csv_granularity_minutes=15)
    machines, jobs, ops, _ = generate_controlled_dataset(seed=1001, target_bottleneck_util=0.4)
    energy = solve_cpsat(machines, jobs, ops, tariff, 120.0, 288, use_price=False, max_deterministic_time=1.0).energy_cost_bdt
    for limit in (1e-6, 1.0):
        assert energy_lower_bound(machines, jobs, ops, tariff, 120.0, 288, 10**6, max_deterministic_time=limit) <= energy + 1e-6


def test_gap_is_undefined_for_a_cost_of_zero_or_less():
    assert math.isnan(BoundResult(-5.0).gap_pct(-1.0)) and math.isnan(BoundResult(-5.0).gap_pct(0.0))
    assert BoundResult(90.0).gap_pct(100.0) == pytest.approx(10.0)


def test_edd_is_not_cut_off_on_long_job_lists():
    machines = [Machine("M1", "A", 0.0, 10.0, 0.0)]
    jobs = [Job(f"J{i}", "A", 1, 0, 100) for i in range(12)]
    ops = [Operation(j.job_id, 0, "M1", 100) for j in jobs]
    edd = solve_edd(machines, jobs, ops, replace(EU, price_csv=None, peak_rate_per_kwh=0.2, off_peak_rate_per_kwh=0.1), kw_cap=20.0)
    assert (edd.status, edd.makespan_slots) == ("heuristic", 1200)


def test_run_below_the_minimum_cap_reports_no_schedule(tmp_path):
    assert cli_main(["run", "--tariff", str(ROOT / "config" / "tariff_eu_delu.json"), "--cap", "60", "--det-time", "0.3",
                     "--verify-determinism", "--out-dir", str(tmp_path)]) == 0
    table = pd.read_csv(tmp_path / "comparison_60kw.csv")
    assert set(table.Status) == {"infeasible"}
    assert table[["Late_Jobs", "Weighted_Tardiness"]].isna().all(axis=None)
    assert set(table.Notes) == {"No schedule"}


def test_demand_charge_sweep_needs_a_measured_peak(tmp_path):
    with pytest.raises(SystemExit, match="measured_peak"):
        cli_main(["sweep", "--tariff", str(ROOT / "config" / "tariff_bd_mt3_11kv.json"), "--demand-charges", "0", "90",
                  "--out-dir", str(tmp_path)])


def test_tariff_file_checks_mode_and_finds_its_csv(tmp_path):
    raw = json.loads((ROOT / "config" / "tariff_eu_delu.json").read_text(encoding="utf-8"))
    shutil.copy(ROOT / raw["price_csv"], tmp_path / "prices.csv")
    (tmp_path / "ok.json").write_text(json.dumps({**raw, "price_csv": "prices.csv"}))
    assert Path(load_tariff(tmp_path / "ok.json").price_csv) == tmp_path / "prices.csv"
    (tmp_path / "typo.json").write_text(json.dumps({**raw, "demand_charge_mode": "measured-peak"}))
    with pytest.raises(ValueError, match="demand_charge_mode"):
        load_tariff(tmp_path / "typo.json")


def test_other_study_settings_never_overwrite_the_published_files():
    names = [result_tag(), result_tag(cap=95.0, loads=[0.4]), result_tag(spike_scale=0.0, markets=["DE-LU"]), result_tag(months=1)]
    assert names == ["month_nov2026", "month_nov2026_cap95_load40", "month_nov2026_spike0_de-lu", "month_nov2026_months1"]


def test_price_aware_is_never_more_tardy_than_a_known_schedule():
    # Stage A gets almost no time, so a schedule known from elsewhere is less tardy and must set the limit
    machines, jobs, ops, _ = generate_controlled_dataset(seed=3002, target_bottleneck_util=0.6)
    edd = solve_edd(machines, jobs, ops, EU, kw_cap=95.0, fixed_horizon_slots=288)
    rushed, better = (
        solve_cpsat(machines, jobs, ops, EU, 95.0, 288, use_price=False, random_seed=101, max_deterministic_time=limit,
                    warm_start_ops=edd.scheduled_ops)
        for limit in (0.02, 2.0)
    )
    assert better.total_weighted_tardiness < rushed.total_weighted_tardiness
    aware = solve_cpsat(machines, jobs, ops, EU, 95.0, 288, stage_a_result=rushed, known_schedules=[better],
                        max_deterministic_time=0.02)
    assert aware.total_weighted_tardiness <= better.total_weighted_tardiness


def test_stage_a_from_a_higher_cap_is_refused():
    machines, jobs, ops, _ = generate_controlled_dataset(seed=1001, target_bottleneck_util=0.4)
    blind = solve_cpsat(machines, jobs, ops, EU, 120.0, 288, use_price=False, max_deterministic_time=0.5)
    with pytest.raises(ValueError, match="higher cap"):
        solve_cpsat(machines, jobs, ops, EU, 95.0, 288, stage_a_result=blind)


def test_machine_that_draws_less_when_running_is_refused():
    machines = [Machine("M1", "A", 10.0, 4.0, 0.0), Machine("M2", "B", 2.0, 20.0, 0.0)]
    jobs, ops = [Job("J1", "A", 1, 0, 8)], [Operation("J1", 0, "M2", 4)]
    with pytest.raises(ValueError, match="below idle_kw"):
        solve_lowest_peak(machines, jobs, ops, EU, 60.0, 8, 0)
