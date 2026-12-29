"""Check the real-factory case: published cost, rules, search step, lower limit logic and the stored results."""

from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from run_factory_case import DAY, FIRST, PUBLISHED_COST, SECOND, SLOTS, Factory, greedy, reoptimize  # noqa: E402


@pytest.fixture(scope="module")
def factory():
    return Factory()


def test_published_cost_is_reproduced(factory):
    assert sum(factory.runs.values()) == len(factory.published) == 275
    assert factory.cost(factory.published) == pytest.approx(PUBLISHED_COST, abs=1e-9)


def _moved(plan, old, new):
    return [new if run == old else run for run in plan]


def test_every_rule_is_checked(factory):
    plan = factory.published
    by_machine = sorted(r for r in plan if r[0] == "MAQ118")
    with pytest.raises(ValueError, match="number of runs"):
        factory.cost(plan[1:])
    with pytest.raises(ValueError, match="two runs"):
        factory.cost(_moved(plan, by_machine[0], (*by_machine[0][:2], by_machine[1][2])))
    with pytest.raises(ValueError, match="working day"):
        factory.cost(_moved(plan, by_machine[0], (*by_machine[0][:2], DAY - 1)))

    # keep only the runs a rule talks about, so that nothing else can fail first
    small = Factory()
    small.runs = {FIRST: 1, SECOND: 1}
    late, early = DAY, 0
    assert small.cost([("MAQ118", FIRST, early), ("MAQ118", SECOND, late)]) >= 0
    with pytest.raises(ValueError, match="order"):
        small.cost([("MAQ118", FIRST, late), ("MAQ118", SECOND, early)])
    small.runs = {"Sublimation": 1, SECOND: 1, FIRST: 1}
    with pytest.raises(ValueError, match="collision"):
        small.cost([("MAQ119", FIRST, 0), ("MAQ118", SECOND, DAY), ("MAQ120", "Sublimation", DAY + 5)])


def test_cost_counts_only_energy_above_the_solar_power(factory):
    small = Factory()
    small.runs = {"Sublimation": 1}
    for start in (0, 60, 150):
        power = small.power["MAQ120", "Sublimation"]
        by_hand = sum(small.price[start + i] * max(0, w - small.solar[start + i]) for i, w in enumerate(power))
        assert small.cost([("MAQ120", "Sublimation", start)]) == pytest.approx(by_hand)


@pytest.mark.parametrize("keep_machines", [False, True])
def test_search_step_keeps_rules_and_never_gets_worse(factory, keep_machines):
    windows = [(20, 68), (DAY + 100, DAY + 148), (5 * DAY + 60, 5 * DAY + 108)]
    first = reoptimize(factory, factory.published, windows, keep_machines, 0.3, 1)
    assert factory.cost(first) <= PUBLISHED_COST
    assert sorted(first) == sorted(reoptimize(factory, factory.published, windows, keep_machines, 0.3, 1))
    if keep_machines:
        assert sorted(r[:2] for r in first) == sorted(r[:2] for r in factory.published)


def test_simple_rule_is_valid(factory):
    assert factory.cost(greedy(factory, 0, False)) < PUBLISHED_COST


def test_stored_results_match_their_schedules(factory):
    folder = ROOT / "docs" / "results"
    summary = pd.read_csv(folder / "factory_hangtag_summary.csv").set_index("Schedule")
    plans = pd.read_csv(folder / "factory_hangtag_schedules.csv")
    assert set(plans.Schedule) == set(summary.index) - {"Published (genetic algorithm)"}
    for name, plan in plans.groupby("Schedule"):
        runs = list(plan[["Machine", "Task", "Start_Slot"]].itertuples(index=False, name=None))
        cost = factory.cost(runs)
        assert summary.Cost[name] == pytest.approx(cost, abs=5e-5)
        assert summary.Proven_Lower_Limit[name] <= cost
        if "published runs per machine" in name:
            assert sorted(r[:2] for r in runs) == sorted(r[:2] for r in factory.published)
    assert np.isclose(summary.Cost["Published (genetic algorithm)"], PUBLISHED_COST, atol=5e-5) and SLOTS == 6 * DAY
