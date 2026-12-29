"""Check the optimizer, the lowest peak and the lower bounds against brute force on tiny random cases."""

from itertools import product
import random

import numpy as np
import pytest

from src.bound import combine_energy_and_peak, cost_lower_bound, energy_lower_bound
from src.costing import ScheduledOp, evaluate_schedule, validate_schedule_independently
from src.data import Job, Machine, Operation, TariffConfig
from src.solver import attainable_peaks_kw, solve_cpsat, solve_lowest_peak

HORIZON, CAP, LIMIT = 8, 40.0, 2


def _case(tmp_path, seed):
    rng = random.Random(seed)
    prices = tmp_path / f"p{seed}.csv"
    prices.write_text("price_eur_per_kwh\n" + "\n".join(f"{rng.uniform(0.02, 0.6):.5f}" for _ in range(HORIZON)))
    tariff = TariffConfig("EUR", True, 15, 17, 23, 0.0, 0.0, rng.choice([0.05, 0.3, 2.0]), 50.0, price_csv=str(prices),
                          price_csv_granularity_minutes=15, demand_charge_mode="measured_peak", prorate_demand_charge=False)
    machines = [Machine(f"M{i}", "m", rng.randint(0, 3), rng.randint(6, 14), rng.randint(0, 6)) for i in (1, 2)]
    jobs = [Job("A", "a", rng.randint(1, 2), 0, rng.randint(4, 7)), Job("B", "b", 1, rng.randint(0, 2), rng.randint(5, 8))]
    ops = [Operation("A", 0, "M1", rng.randint(1, 3)), Operation("A", 1, "M2", rng.randint(1, 2)),
           Operation("B", 0, rng.choice(["M1", "M2"]), rng.randint(1, 3))]
    return machines, jobs, ops, tariff


def _all_schedules(machines, jobs, ops, tariff):
    """Every feasible schedule within the tardiness limit, by trying all start slots."""
    found = []
    for starts in product(range(HORIZON), repeat=len(ops)):
        sops = [ScheduledOp(o.job_id, o.op_index, o.machine_id, s, s + o.duration_slots) for o, s in zip(ops, starts)]
        if any(s.end_slot > HORIZON for s in sops):
            continue
        if validate_schedule_independently(machines, jobs, ops, sops, CAP, HORIZON):
            continue
        r = evaluate_schedule("x", "feasible", False, 0.0, CAP, HORIZON, machines, jobs, sops, tariff)
        if r.total_weighted_tardiness <= LIMIT:
            found.append(r)
    return found


@pytest.mark.parametrize("seed", range(12))
def test_against_brute_force(tmp_path, seed):
    machines, jobs, ops, tariff = _case(tmp_path, seed)
    everything = _all_schedules(machines, jobs, ops, tariff)
    assert everything, "pick a seed with at least one schedule"
    levels = attainable_peaks_kw(machines, ops, CAP)
    assert all(np.isclose(levels, r.peak_kw).any() for r in everything)

    lowest = solve_lowest_peak(machines, jobs, ops, tariff, CAP, HORIZON, LIMIT)
    assert lowest.peak_kw == pytest.approx(min(r.peak_kw for r in everything))
    assert lowest.schedule.peak_kw == pytest.approx(lowest.peak_kw)

    best = min(r.total_bill_objective for r in everything)
    bound = cost_lower_bound(machines, jobs, ops, tariff, CAP, HORIZON, LIMIT, max_deterministic_time=4.0).lower_bound
    assert bound <= best + 1e-6
    # Valid but not always exact: above the lowest peak, energy is bounded under the plant cap only
    assert bound >= 0.9 * best

    # The optimizer finds the true optimum for the tardiness it locks in
    res = solve_cpsat(machines, jobs, ops, tariff, CAP, HORIZON, max_deterministic_time=4.0)
    wt = min(r.total_weighted_tardiness for r in everything)
    if res.total_weighted_tardiness <= LIMIT:
        assert res.status == "optimal"
        assert res.total_bill_objective == pytest.approx(
            min(r.total_bill_objective for r in everything if r.total_weighted_tardiness == wt), abs=1e-3)


@pytest.mark.parametrize("seed", range(6))
def test_month_bound_against_brute_force(tmp_path, seed):
    """Two blocks sharing one peak charge: the bound must not exceed the best pair of schedules."""
    machines, jobs, ops, tariff = _case(tmp_path, seed)
    _, jobs2, ops2, tariff2 = _case(tmp_path, seed + 100)
    rate = tariff.demand_charge_per_kw_month
    blocks = [(jobs, ops, tariff), (jobs2, ops2, tariff2)]
    options = [_all_schedules(machines, *b) for b in blocks]
    assert all(options)
    best = min(a.energy_cost_bdt + b.energy_cost_bdt + rate * max(a.peak_kw, b.peak_kw) for a, b in product(*options))

    lowest = max(solve_lowest_peak(machines, *b, CAP, HORIZON, LIMIT).peak_kw for b in blocks)
    higher = [p for p in attainable_peaks_kw(machines, ops, CAP) if p > lowest + 1e-6]
    at = {cap: sum(energy_lower_bound(machines, *b, cap, HORIZON, LIMIT, max_deterministic_time=4.0) for b in blocks)
          for cap in (lowest, CAP)}
    bound = combine_energy_and_peak(at[lowest], at[CAP], lowest, higher[0] if higher else None, rate)
    assert bound <= best + 1e-6
    assert bound >= 0.7 * best
