"""
Real-factory check: public data of a textile company that makes hang tags (data/factory_hangtag/SOURCE.md).

3 machines, 275 task runs, 1,152 five-minute slots (Monday to Saturday, 07:00-23:00), hourly prices, free solar power.
Goal: the lowest cost of the energy bought. There are no due dates, power cap or demand charge, so this script has its
own CP-SAT model and does not use src/solver.py. Compared are the published schedule, a simple greedy rule, and CP-SAT
with and without the published number of runs per machine.

All limits are deterministic and every CP-SAT solve uses one worker, so repeated runs give the same schedules for any
--workers value.
"""

import argparse
import json
import random
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
from ortools.linear_solver import pywraplp
from ortools.sat.python import cp_model

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "factory_hangtag"
PUBLISHED_COST = 36.41559324199997
SLOTS, DAY = 1152, 192
FIRST, SECOND = "Harden[1.5]", "Harden[2]"      # order rule: the n-th SECOND run starts after n FIRST runs have ended
APART = ("Sublimation", "Harden[2]")            # collision rule: never at the same time


class Factory:
    def __init__(self, folder=DATA):
        raw = json.loads((folder / "Input_JSON_Schedule_Optimization.json").read_text(encoding="utf-8-sig"))
        self.price = np.array(next(s["price"] for s in raw["energy_sources"] if "price" in s))
        self.solar = np.array(next(s["availability"] for s in raw["energy_sources"] if "availability" in s))
        power = {m["id"]: m["power"] for m in raw["task_modes"]}
        self.power = {(m["id"], mode.rsplit(" ", 1)[0]): np.array(power[mode]) for m in raw["machines"] for mode in m["task_modes"]}
        self.machines = [m["id"] for m in raw["machines"]]
        per_product = {p["id"]: p["tasks"] for p in raw["products"]}
        self.runs = Counter()
        for request in raw["product_requests"]:
            for task in per_product[request["product"]]:
                self.runs[task["task"]] += request["amount"] * task["runs"]
        rules = {(c["type"], *c["parameter"].values()) for c in raw["constraints"]}
        assert rules == {("Order", FIRST, SECOND), ("Collision", *APART)}
        assert raw["configuration"]["time_leap"] == list(range(DAY, SLOTS, DAY)) and len(self.price) == SLOTS
        # a run must end on the day it starts
        self.starts = {k: [a for a in range(SLOTS) if a % DAY + len(p) <= DAY] for k, p in self.power.items()}
        plan = pd.read_csv(folder / "published_schedule.csv")
        self.published = list(plan.itertuples(index=False, name=None))

    def cost(self, plan):
        """Check every rule, then return the cost of the energy that solar power does not cover."""
        if Counter(task for _, task, _ in plan) != self.runs:
            raise ValueError("wrong number of runs")
        load, busy, active = np.zeros(SLOTS), set(), {task: set() for task in APART}
        for machine, task, start in plan:
            p = self.power[machine, task]
            if start < 0 or start % DAY + len(p) > DAY or start + len(p) > SLOTS:
                raise ValueError("run outside the working day")
            slots = range(start, start + len(p))
            if any((machine, t) in busy for t in slots):
                raise ValueError("two runs on one machine")
            busy.update((machine, t) for t in slots)
            load[start:start + len(p)] += p
            if task in active:
                active[task].update(slots)
        if active[APART[0]] & active[APART[1]]:
            raise ValueError("collision rule broken")
        ends = sorted(a + len(self.power[m, j]) for m, j, a in plan if j == FIRST)
        begins = sorted(a for _, j, a in plan if j == SECOND)
        if any(end > begin for end, begin in zip(ends, begins)):
            raise ValueError("order rule broken")
        return float(self.price @ np.maximum(0, load - self.solar))


def greedy(f, seed, keep_machines):
    """Simple rule: one run after another, each where it adds the least cost. Returns None if a run no longer fits."""
    rng, noise = random.Random(seed), 0.6 if seed else 0.0
    load, free = np.zeros(SLOTS), {m: np.ones(SLOTS, bool) for m in f.machines}
    active, plan, left = {task: np.zeros(SLOTS, bool) for task in APART}, [], Counter((m, j) for m, j, _ in f.published)
    shortest = {j: min(len(p) for (_, task), p in f.power.items() if task == j) for j in f.runs}
    jobs = [j for j in f.runs for _ in range(f.runs[j])]
    jobs.sort(key=lambda j: ({FIRST: 0, SECOND: 1}.get(j, 2), -shortest[j] * rng.uniform(1 - noise, 1 + noise)))
    for job in jobs:
        best = None
        for (machine, task), p in f.power.items():
            if task != job or (keep_machines and not left[machine, task]):
                continue
            slots = np.array(f.starts[machine, task])[:, None] + np.arange(len(p))
            ok = free[machine][slots].all(1)
            if job in active:
                ok &= ~active[APART[1 - APART.index(job)]][slots].any(1)
            if job == SECOND:
                ok &= slots[:, 0] >= sorted(a + len(f.power[m, j]) for m, j, a in plan if j == FIRST)[f.runs[SECOND] - 1]
            slots = slots[ok]
            if len(slots):
                over = load[slots] - f.solar[slots]
                extra = (f.price[slots] * (np.maximum(0, over + p) - np.maximum(0, over))).sum(1)
                i = int(extra.argmin())
                if best is None or extra[i] < best[0]:
                    best = (float(extra[i]), machine, int(slots[i, 0]), p)
        if best is None:
            return None
        _, machine, start, p = best
        load[start:start + len(p)] += p
        free[machine][start:start + len(p)] = False
        if job in active:
            active[job][start:start + len(p)] = True
        left[machine, job] -= 1
        plan.append((machine, job, start))
    return plan


def reoptimize(f, plan, windows, keep_machines, det_time, seed):
    """Free every run that lies inside the windows [(from, to), ...] and reschedule those runs there with CP-SAT."""
    inside = lambda a, p: any(lo <= a and a + len(p) <= hi for lo, hi in windows)
    moved = [r for r in plan if inside(r[2], f.power[r[0], r[1]])]
    fixed = [r for r in plan if not inside(r[2], f.power[r[0], r[1]])]
    count = Counter((m, j) if keep_machines else j for m, j, _ in moved)
    load, busy, held = np.zeros(SLOTS, int), set(), {task: set() for task in APART}
    for m, j, a in fixed:
        p = f.power[m, j]
        load[a:a + len(p)] += p
        busy.update((m, t) for t in range(a, a + len(p)))
        if j in held:
            held[j].update(range(a, a + len(p)))
    model, x = cp_model.CpModel(), {}
    on, parts = {}, {}                       # (machine or rule, slot) -> literals;  slot -> [(power, literal)]
    for (m, j), p in f.power.items():
        if not count[(m, j) if keep_machines else j]:
            continue
        other = held[APART[1 - APART.index(j)]] if j in APART else ()
        for lo, hi in windows:
            for a in range(lo, hi - len(p) + 1):
                slots = range(a, a + len(p))
                if a % DAY + len(p) > DAY or any((m, t) in busy or t in other for t in slots):
                    continue
                v = x[m, j, a] = model.new_bool_var("")
                for t, w in zip(slots, p):
                    on.setdefault((m, t), []).append(v)
                    if j in APART:
                        on.setdefault(("apart", t), []).append(v)
                    if w:
                        parts.setdefault(t, []).append((int(w), v))
    for literals in on.values():
        model.add_at_most_one(literals)
    for key, n in count.items():
        model.add(sum(v for (m, j, _), v in x.items() if ((m, j) if keep_machines else j) == key) == n)
    if count[FIRST] or count[SECOND] or any(count[m, j] for m, j in f.power if j in (FIRST, SECOND)):
        ended = [(a + len(f.power[m, j]), 1) for m, j, a in fixed if j == FIRST] + [(a + len(f.power[m, j]), v) for (m, j, a), v in x.items() if j == FIRST]
        begun = [(a, 1) for _, j, a in fixed if j == SECOND] + [(a, v) for (_, j, a), v in x.items() if j == SECOND]
        for t in sorted({a for a, _ in begun}):
            model.add(sum(v for a, v in begun if a <= t) <= sum(v for e, v in ended if e <= t))
    price, solar = np.rint(f.price * 1e8).astype(int), np.rint(f.solar * 10).astype(int)     # exact integers
    now = load.copy()
    for m, j, a in moved:
        now[a:a + len(f.power[m, j])] += f.power[m, j]
    cost = []
    for t, terms in parts.items():
        most = 10 * (load[t] + sum(max((w for w, _ in terms), default=0) for _ in f.machines)) - solar[t]
        if most > 0:
            bought = model.new_int_var(0, int(most), "")
            model.add(bought >= sum(10 * w * v for w, v in terms) + int(10 * load[t] - solar[t]))
            spare = max(0, int(solar[t] - 10 * load[t]))       # a single run above the spare solar power already needs this much
            model.add(bought >= sum((10 * w - spare) * v for w, v in terms if 10 * w > spare) + max(0, int(10 * load[t] - solar[t])))
            model.add_hint(bought, int(max(0, 10 * now[t] - solar[t])))
            cost.append(int(price[t]) * bought)
    model.minimize(sum(cost))
    chosen = set(moved)
    for key, v in x.items():
        model.add_hint(v, key in chosen)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.linearization_level = 2
    solver.parameters.random_seed = seed
    solver.parameters.max_deterministic_time = det_time
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return plan
    new = fixed + [key for key, v in x.items() if solver.boolean_value(v)]
    return new if f.cost(new) < f.cost(plan) - 1e-9 else plan


def improve(args):
    """One search chain: reschedule randomly chosen windows, always keeping the best schedule."""
    plan, keep_machines, seed, steps, det_time = args
    f, rng = Factory(), random.Random(seed)
    for step in range(steps):
        width, n_days = rng.choice([(32, 4), (32, 6), (48, 3), (64, 2)])
        days = rng.sample(range(SLOTS // DAY), n_days)
        windows = [(d * DAY + (s := rng.randrange(0, DAY - width + 1)), d * DAY + s + width) for d in sorted(days)]
        plan = reoptimize(f, plan, windows, keep_machines, det_time, seed + step)
    return plan


def lower_limit(f, keep_machines):
    """Linear relaxation. Extra rows: what one machine alone draws above the solar power must be bought in any case."""
    s = pywraplp.Solver.CreateSolver("GLOP")
    x = {(k, a): s.NumVar(0, 1, "") for k in f.power for a in f.starts[k]}
    total = 0
    for t in range(SLOTS):
        now = {k: [(float(p[t - a]), x[k, a]) for a in range(max(0, t - len(p) + 1), t + 1) if (k, a) in x] for k, p in f.power.items()}
        for m in f.machines:
            s.Add(sum(v for k in now if k[0] == m for _, v in now[k]) <= 1)
        s.Add(sum(v for k in now if k[1] in APART for _, v in now[k]) <= 1)
        bought, sun = s.NumVar(0, s.infinity(), ""), float(f.solar[t])
        s.Add(bought >= sum(w * v for k in now for w, v in now[k]) - sun)
        s.Add(bought >= sum((w - sun) * v for k in now for w, v in now[k] if w > sun))
        total += float(f.price[t]) * 1e5 * bought                      # scaled so that solver tolerances do not matter
    wanted = Counter((m, j) for m, j, _ in f.published) if keep_machines else f.runs
    for key, n in wanted.items():
        s.Add(sum(x[k, a] for k in f.power if key in (k, k[1]) for a in f.starts[k]) == n)
    s.Minimize(total)
    if s.Solve() != pywraplp.Solver.OPTIMAL:
        raise RuntimeError("lower limit not solved")
    return s.Objective().Value() / 1e5


def _greedy_job(args):
    f = Factory()
    plans = [p for p in (greedy(f, s, args[1]) for s in args[0]) if p]
    return min(plans, key=f.cost) if plans else None


def _limit_job(keep_machines):
    return lower_limit(Factory(), keep_machines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workers", type=int, default=4, help="processes; does not change the results")
    ap.add_argument("--rounds", type=int, default=10, help="rounds of 8 search chains; each round starts from the best schedule")
    ap.add_argument("--steps", type=int, default=10, help="windows rescheduled per chain and round")
    ap.add_argument("--det-time", type=float, default=1.0, help="deterministic limit per CP-SAT solve")
    ap.add_argument("--restarts", type=int, default=400, help="job orders tried by the simple rule")
    ap.add_argument("--out", type=Path, default=ROOT / "docs" / "results")
    a = ap.parse_args()
    f, t0 = Factory(), time.time()
    if abs(f.cost(f.published) - PUBLISHED_COST) > 1e-9:
        raise SystemExit("the published cost is not reproduced")
    rows, plans = [("Published (genetic algorithm)", f.cost(f.published), None)], {"Published": f.published}
    with ProcessPoolExecutor(a.workers) as pool:
        limits = {keep: pool.submit(_limit_job, keep) for keep in (True, False)}
        for keep in (True, False):
            who = "published runs per machine" if keep else "free machine choice"
            found = [p for p in pool.map(_greedy_job, [(range(i, a.restarts, 16), keep) for i in range(16)]) if p]
            simple = min(found, key=f.cost)
            rows.append((f"Simple rule, {who}", f.cost(simple), keep))
            best = simple
            for r in range(a.rounds):
                chains = [(best, keep, 1000 * r + 100 * c + 1, a.steps, a.det_time) for c in range(8)]
                best = min([best, *pool.map(improve, chains)], key=f.cost)
                print(f"{who}, round {r + 1}: {f.cost(best):.4f} ({time.time() - t0:.0f} s)", flush=True)
            rows.append((f"CP-SAT, {who}", f.cost(best), keep))
            plans[f"Simple rule, {who}"], plans[f"CP-SAT, {who}"] = simple, best
        limits = {keep: job.result() for keep, job in limits.items()}
    table = pd.DataFrame([{
        "Schedule": name, "Cost": round(cost, 4), "Change_vs_Published_Pct": round(100 * (cost / PUBLISHED_COST - 1), 2),
        "Proven_Lower_Limit": None if keep is None else np.floor(limits[keep] * 1000) / 1000,
    } for name, cost, keep in rows])
    a.out.mkdir(parents=True, exist_ok=True)
    table.to_csv(a.out / "factory_hangtag_summary.csv", index=False)
    pd.DataFrame([(name, *run) for name, plan in plans.items() if name != "Published" for run in sorted(plan, key=lambda r: (r[0], r[2]))],
                 columns=["Schedule", "Machine", "Task", "Start_Slot"]).to_csv(a.out / "factory_hangtag_schedules.csv", index=False)
    print(table.to_string(index=False), f"\n{time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
