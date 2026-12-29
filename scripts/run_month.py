"""
30-day study: ten consecutive 3-day blocks sharing one monthly peak demand charge.

The default 120 kW cap only forbids starting M1 and M2 in the same slot while M3 runs (all three
machines together draw 98 kW), so use --cap 95 to study a cap that really binds, and --spike-scale
to see how much of the result rests on the assumed start-up spikes.

Two price-aware methods are compared where demand is billed on the measured peak:
- Price-aware: block by block, knowing only the peak already reached this month.
- Month plan: also knows the month's orders in advance, so it computes the lowest monthly peak those
  orders allow and never pays energy to stay below it. It still uses only each block's own prices.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.bound import combine_energy_and_peak, energy_lower_bound
from src.costing import validate_schedule_independently
from src.data import generate_controlled_dataset, load_tariff
from src.solver import (
    DEFAULT_BLIND_SEEDS,
    attainable_peaks_kw,
    solve_asap,
    solve_cpsat,
    solve_cpsat_price_blind_multiseed,
    solve_edd,
    solve_lowest_peak,
)

BLOCK, BLOCKS = 288, 10
TARIFFS = {"DE-LU": "tariff_eu_delu_nov2026.json", "BD-MT3": "tariff_bd_mt3_11kv.json"}
BLIND = [f"Price-blind {s}" for s in DEFAULT_BLIND_SEEDS]  # one full month per solver seed
METHODS = ["EDD", "Start-early", *BLIND, "Price-aware", "Month plan"]


def run_month(task):
    market, load, rep, cap, spike_scale = task
    base = load_tariff(ROOT / "config" / TARIFFS[market])
    measured = base.demand_charge_mode == "measured_peak"
    # A method that misses any block has no monthly result: NaN carries through every total
    energy = {m: 0.0 for m in METHODS}
    peak = {m: 0.0 for m in METHODS}
    late = {m: 0.0 for m in METHODS}
    proven = {m: 0 for m in METHODS}  # blocks where the method's own goal was proven optimal
    same_blind = 0  # blocks where all price-blind seeds returned the same schedule
    tardiness = {m: 0.0 for m in METHODS}

    def record(name, r, inputs):
        if r is None or not r.solved:
            energy[name] = peak[name] = late[name] = tardiness[name] = float("nan")
            return
        assert validate_schedule_independently(*inputs, r.scheduled_ops, cap, BLOCK) == []
        energy[name] += r.energy_cost_bdt
        peak[name] = float(np.maximum(peak[name], r.peak_kw))
        late[name] += r.late_jobs
        proven[name] += r.is_proven_optimal
        tardiness[name] += r.total_weighted_tardiness

    # Pass 1: baselines, and the lowest peak each block's orders allow
    blocks, jobs_total = [], 0
    for k in range(BLOCKS):
        tariff = replace(base, price_offset_slots=k * BLOCK)
        seed = 10000 * rep + 100 * round(load * 100) + k
        machines, jobs, ops, _ = generate_controlled_dataset(seed=seed, target_bottleneck_util=load)
        machines = [replace(m, startup_spike_kw=m.startup_spike_kw * spike_scale) for m in machines]
        inputs = (machines, jobs, ops)
        jobs_total += len(jobs)
        edd = solve_edd(*inputs, tariff, kw_cap=cap, fixed_horizon_slots=BLOCK)
        blind = solve_cpsat_price_blind_multiseed(*inputs, tariff, cap, BLOCK, max_deterministic_time=5.0,
                                                  warm_start_ops=edd.scheduled_ops or None)
        record("EDD", edd, inputs)
        for name, run in zip(BLIND, blind.runs):
            record(name, run, inputs)
        if not blind.solved:
            print(f"{task}: block {k} ended {blind.status}, no month result", flush=True)
            for name in ("Start-early", "Price-aware", "Month plan"):
                record(name, None, inputs)
            continue
        same_blind += len({tuple(r.scheduled_ops) for r in blind.runs}) == 1
        limit = blind.best_run.total_weighted_tardiness
        early = solve_asap(*inputs, tariff, cap, BLOCK, limit, warm_start_ops=blind.best_run.scheduled_ops)
        # Its own goal is only proven if the tardiness limit it works under is
        early.is_proven_optimal = early.is_proven_optimal and blind.best_run.is_proven_optimal
        record("Start-early", early, inputs)
        if early.solved:
            limit = min(limit, early.total_weighted_tardiness)
        lowest = solve_lowest_peak(*inputs, tariff, cap, BLOCK, limit) if measured else None
        blocks.append((inputs, tariff, blind.best_run, limit, lowest, [edd, early, *blind.runs]))

    # Pass 2: price-aware schedules and the month's lower bound. The monthly peak is at least the
    # lowest peak of every block, so either it sits at that level or it reaches the next one.
    complete = len(blocks) == BLOCKS
    lowest_peak = max(b[4].peak_kw for b in blocks) if measured and complete else float("nan")
    energy_at_lowest = energy_at_cap = 0.0
    for inputs, tariff, best_blind, limit, lowest, known in blocks if complete else []:
        if lowest is not None and lowest.schedule is not None:
            known = [*known, lowest.schedule]
        aware = solve_cpsat(*inputs, tariff, cap, BLOCK, stage_a_result=best_blind, known_schedules=known,
                            max_deterministic_time=5.0, peak_floor_kw=peak["Price-aware"])
        record("Price-aware", aware, inputs)
        hint = aware.scheduled_ops
        if measured:
            plan = solve_cpsat(*inputs, tariff, cap, BLOCK, stage_a_result=best_blind, known_schedules=[*known, aware],
                               max_deterministic_time=5.0, peak_floor_kw=max(lowest_peak, peak["Month plan"]))
            record("Month plan", plan, inputs)
            hint = plan.scheduled_ops
            energy_at_lowest += energy_lower_bound(*inputs, tariff, lowest_peak, BLOCK, limit, hint,
                                                   max_deterministic_time=10.0)
        energy_at_cap += energy_lower_bound(*inputs, tariff, cap, BLOCK, limit, hint, max_deterministic_time=10.0)

    rate = base.demand_charge_per_kw_month
    if not complete:
        bound = float("nan")
    elif measured:
        higher = [p for b in blocks for p in attainable_peaks_kw(b[0][0], b[0][2], cap) if p > lowest_peak + 1e-6]
        bound = combine_energy_and_peak(energy_at_lowest, energy_at_cap, lowest_peak, min(higher, default=None), rate)
    else:
        bound = energy_at_cap + rate * base.sanctioned_load_kw
    demand = {m: base.demand_charge_per_kw_month * (peak[m] if measured else base.sanctioned_load_kw) for m in METHODS}
    bill = {m: energy[m] + demand[m] for m in METHODS}
    if complete:
        for name in ["Start-early", "Price-aware"] + ["Month plan"] * measured:
            assert bound <= bill[name] + 1e-6, f"{task}: bound {bound} above the {name} bill {bill[name]}"

    rows = []
    groups = {"EDD": ["EDD"], "Start-early": ["Start-early"], "Price-blind": BLIND, "Price-aware": ["Price-aware"]}
    if measured:
        groups["Month plan"] = ["Month plan"]
    for name, members in groups.items():
        def avg(values):
            return round(float(np.mean([values[m] for m in members])), 2)
        rows.append({"Market": market, "Load_Pct": round(load * 100), "kW_Cap": cap, "Spike_Scale": spike_scale,
                     "Month": rep, "Jobs": jobs_total, "Method": name, "Runs_Averaged": len(members),
                     "Currency": base.currency, "Energy_Cost": avg(energy), "Peak_kW": avg(peak),
                     "Demand_Charge": avg(demand) if not np.isnan(avg(bill)) else float("nan"),
                     "Total_Bill": avg(bill),
                     "Total_Bill_Min": round(float(np.min([bill[m] for m in members])), 2),
                     "Total_Bill_Max": round(float(np.max([bill[m] for m in members])), 2),
                     "Late_Jobs": avg(late), "Late_Jobs_Min": float(np.min([late[m] for m in members])),
                     "Late_Jobs_Max": float(np.max([late[m] for m in members])), "Weighted_Tardiness": avg(tardiness),
                     "Blocks_Proven_Optimal": avg(proven),
                     "Blocks_All_Seeds_Same": same_blind if name == "Price-blind" else None,
                     "Lowest_Possible_Peak_kW": lowest_peak if name in ("Price-aware", "Month plan") else None,
                     "Lower_Bound": round(bound, 2) if name in ("Price-aware", "Month plan") else None})
    print("done", task, flush=True)
    return rows


def summarise(raw):
    out = []
    for (market, load, cap, spike), group in raw.groupby(["Market", "Load_Pct", "kW_Cap", "Spike_Scale"]):
        def table(column):
            return group.pivot(index="Month", columns="Method", values=column)
        bill, late, demand = table("Total_Bill"), table("Late_Jobs"), table("Demand_Charge")
        aware = group[group.Method == "Price-aware"].set_index("Month")
        peaks = table("Peak_kW").mean()
        row = {"Market": market, "Load_Pct": load, "kW_Cap": cap, "Spike_Scale": spike,
               "Months": int(bill["Price-aware"].notna().sum())}
        for base in ["Price-blind", "Start-early", "EDD"]:
            saving = (bill[base] - bill["Price-aware"]) / bill[base] * 100
            key = base.replace("-", "_")
            row.update({f"Months_vs_{key}": int(saving.notna().sum()),
                        f"Saving_vs_{key}_Mean_Pct": round(saving.mean(), 2),
                        f"Saving_vs_{key}_Min_Pct": round(saving.min(), 2),
                        f"Saving_vs_{key}_Max_Pct": round(saving.max(), 2)})
        gap = (aware.Total_Bill - aware.Lower_Bound) / aware.Total_Bill * 100
        row.update({"Mean_Saving_vs_Price_blind": round((bill["Price-blind"] - bill["Price-aware"]).mean(), 2),
                    "Of_Which_Demand_Charge": round((demand["Price-blind"] - demand["Price-aware"]).mean(), 2),
                    "Gap_Mean_Pct": round(gap.mean(), 2), "Gap_Max_Pct": round(gap.max(), 2),
                    "Peak_kW_Blind": round(peaks["Price-blind"], 1), "Peak_kW_Early": round(peaks["Start-early"], 1),
                    "Peak_kW_Aware": round(peaks["Price-aware"], 1),
                    "Late_Jobs_Blind": round(late["Price-blind"].mean(), 2),
                    "Late_Jobs_Early": round(late["Start-early"].mean(), 2),
                    "Late_Jobs_Aware": round(late["Price-aware"].mean(), 2)})
        if "Month plan" in bill:
            plan = bill["Month plan"]
            row.update({"Plan_Saving_vs_Price_blind_Mean_Pct": round(((bill["Price-blind"] - plan) / bill["Price-blind"] * 100).mean(), 2),
                        "Plan_Gap_Mean_Pct": round(((plan - aware.Lower_Bound) / plan * 100).mean(), 2),
                        "Plan_Gap_Max_Pct": round(((plan - aware.Lower_Bound) / plan * 100).max(), 2),
                        "Peak_kW_Lowest_Possible": round(aware.Lowest_Possible_Peak_kW.mean(), 1)})
        out.append(row)
    return pd.DataFrame(out)


def result_tag(cap=120.0, spike_scale=1.0, markets=tuple(TARIFFS), loads=(0.4, 0.6), months=3):
    """The published study keeps the plain name. Every other setting is named, so it cannot overwrite it."""
    tag = "month_nov2026"
    if cap != 120.0:
        tag += f"_cap{cap:g}"
    if spike_scale != 1.0:
        tag += f"_spike{spike_scale:g}"
    if set(markets) != set(TARIFFS):
        tag += "_" + "-".join(markets).lower()
    if set(loads) != {0.4, 0.6}:
        tag += "_load" + "-".join(str(round(x * 100)) for x in loads)
    if months != 3:
        tag += f"_months{months}"
    return tag


def save_partial(rows, tag):
    """Keep finished months if a long run is interrupted."""
    folder = ROOT / "output"
    folder.mkdir(exist_ok=True)
    pd.DataFrame(rows).to_csv(folder / f"{tag}_partial.csv", index=False)


def write_results(raw, tag):
    out = ROOT / "docs" / "results"
    out.mkdir(parents=True, exist_ok=True)
    raw.to_csv(out / f"{tag}_runs.csv", index=False)
    summary = summarise(raw)
    summary.to_csv(out / f"{tag}_summary.csv", index=False)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=int, default=3, help="Independent synthetic job months per setting")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--cap", type=float, default=120.0, help="Hard plant kW cap")
    parser.add_argument("--spike-scale", type=float, default=1.0, help="Multiplier on the assumed start-up spikes")
    parser.add_argument("--markets", nargs="+", choices=list(TARIFFS), default=list(TARIFFS))
    parser.add_argument("--loads", nargs="+", type=float, default=[0.4, 0.6], help="Bottleneck load as a fraction")
    args = parser.parse_args()
    tasks = [(m, load, rep, args.cap, args.spike_scale)
             for m in args.markets for load in args.loads for rep in range(1, args.months + 1)]
    tag = result_tag(args.cap, args.spike_scale, args.markets, args.loads, args.months)
    rows = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for month_rows in pool.map(run_month, tasks):
            rows += month_rows
            save_partial(rows, tag)
    print(write_results(pd.DataFrame(rows), tag).T.to_string())
