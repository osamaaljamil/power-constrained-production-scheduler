"""Certifies how far a price-aware schedule can be from the cheapest possible one.

Energy is bounded with a time-indexed CP-SAT model (one boolean per operation and start slot), whose
linear relaxation is much tighter for time-varying prices than the interval model in solver.py.
The demand charge is bounded separately: only a few peak levels are attainable, and the solver can
usually prove within seconds that the ones below a certain level are impossible.
"""

from dataclasses import dataclass
import math
from typing import Dict, List, Optional

from ortools.sat.python import cp_model

from .costing import ScheduledOp, build_slot_tariff_arrays, effective_demand_rate_per_kw
from .data import Job, Machine, Operation, TariffConfig
from .solver import attainable_peaks_kw, check_power_resolution, solve_lowest_peak

_COST_SCALE = 10000
_POWER_SCALE = 10


@dataclass(frozen=True)
class BoundResult:
    lower_bound: float  # same basis as ScheduleResult.total_bill_objective

    def gap_pct(self, objective: float) -> float:
        """
        Optimality gap: the largest possible saving still left, as a percentage of the given
        schedule's cost. (Relative to the bound instead, the distance would be slightly larger.)
        A percentage means nothing for a cost of zero or less, which negative prices can produce.
        """
        if objective <= 0:
            return math.nan
        return max(0.0, (objective - self.lower_bound) / objective * 100.0)


def energy_lower_bound(
    machines: List[Machine],
    jobs: List[Job],
    operations: List[Operation],
    tariff: TariffConfig,
    kw_cap: float,
    horizon_slots: int,
    max_weighted_tardiness: int,
    hint: Optional[List[ScheduledOp]] = None,
    max_deterministic_time: float = 15.0,
    random_seed: int = 42,
) -> float:
    """
    Proven lower bound on the energy cost of any schedule that stays under kw_cap and within the
    tardiness limit. Returns infinity when the solver proves there is no such schedule.
    """
    check_power_resolution(machines)
    model = cp_model.CpModel()
    m_map = {m.machine_id: m for m in machines}
    job_map = {j.job_id: j for j in jobs}
    rate, _ = build_slot_tariff_arrays(tariff, horizon_slots)
    price = rate * tariff.slot_minutes / 60.0

    ops_by_job: Dict[str, List[Operation]] = {}
    for op in operations:
        ops_by_job.setdefault(op.job_id, []).append(op)

    starts: Dict[tuple, Dict[int, cp_model.IntVar]] = {}
    cost_terms = []
    cheapest = 0  # every operation at its cheapest start, a valid bound without any search
    busy: Dict[tuple, list] = {}
    load: List[list] = [[] for _ in range(horizon_slots)]
    tardiness = []

    for job_id, job_ops in ops_by_job.items():
        job_ops.sort(key=lambda o: o.op_index)
        job = job_map[job_id]
        earliest = job.release_slot
        remaining = sum(o.duration_slots for o in job_ops)
        previous_end = None
        for op in job_ops:
            m = m_map[op.machine_id]
            dur = op.duration_slots
            extra = m.processing_kw - m.idle_kw
            spike = m.startup_spike_kw
            run_units = int(round(extra * _POWER_SCALE))
            start_units = run_units + int(round(spike * _POWER_SCALE))
            choices = {
                s: model.NewBoolVar(f"x_{job_id}_{op.op_index}_{s}")
                for s in range(earliest, horizon_slots - remaining + 1)
            }
            model.AddExactlyOne(choices.values())
            op_costs = []
            starts[(job_id, op.op_index)] = choices
            for s, chosen in choices.items():
                cost = extra * price[s : s + dur].sum() + spike * price[s]
                op_costs.append(int(round(cost * _COST_SCALE)))
                cost_terms.append(op_costs[-1] * chosen)
                for u in range(s, s + dur):
                    busy.setdefault((op.machine_id, u), []).append(chosen)
                    load[u].append((start_units if u == s else run_units) * chosen)
            cheapest += min(op_costs)
            start = sum(s * chosen for s, chosen in choices.items())
            if previous_end is not None:
                model.Add(start >= previous_end)
            previous_end = start + dur
            earliest += dur
            remaining -= dur
        late = model.NewIntVar(0, horizon_slots, f"tard_{job_id}")
        model.Add(late >= previous_end - job.due_slot)
        tardiness.append(job.weight * late)

    for slot_choices in busy.values():
        model.AddAtMostOne(slot_choices)

    idle_kw = sum(m.idle_kw for m in machines)
    room = int(math.floor((kw_cap - idle_kw) * _POWER_SCALE + 1e-6))
    for terms in load:
        if terms:
            model.Add(sum(terms) <= room)
    model.Add(sum(tardiness) <= max_weighted_tardiness)
    model.Minimize(sum(cost_terms))

    if hint:
        for sop in hint:
            for s, chosen in starts[(sop.job_id, sop.op_index)].items():
                model.AddHint(chosen, s == sop.start_slot)

    solver = cp_model.CpSolver()
    params = solver.parameters
    params.num_workers = 1  # several workers gave a slightly different bound on every run
    params.linearization_level = 2  # the bound comes from the linear relaxation, so use all of it
    params.random_seed = random_seed
    params.max_deterministic_time = max_deterministic_time
    status = solver.Solve(model)
    if status == cp_model.INFEASIBLE:
        return math.inf
    if status == cp_model.MODEL_INVALID:
        raise ValueError(f"Invalid lower-bound model: {model.Validate()}")

    best = solver.BestObjectiveBound()
    if status == cp_model.UNKNOWN and best == 0:
        best = cheapest  # the search never started, and 0 is not a bound when prices are negative

    # Each rounded coefficient can be off by half a unit, so subtract that margin to stay valid.
    rounding_margin = 0.5 * len(operations) / _COST_SCALE
    return best / _COST_SCALE + float(idle_kw * price.sum()) - rounding_margin


def combine_energy_and_peak(
    energy_at_lowest_peak: float,
    energy_at_cap: float,
    lowest_peak_kw: float,
    next_peak_kw: Optional[float],
    demand_rate: float,
) -> float:
    """
    A schedule either has the lowest possible peak, so its energy is bounded under that peak, or it
    reaches at least the next level, where only the plant cap limits its energy.
    """
    at_lowest = energy_at_lowest_peak + demand_rate * lowest_peak_kw
    if next_peak_kw is None:
        return at_lowest
    return min(at_lowest, energy_at_cap + demand_rate * next_peak_kw)


def cost_lower_bound(
    machines: List[Machine],
    jobs: List[Job],
    operations: List[Operation],
    tariff: TariffConfig,
    kw_cap: float,
    horizon_slots: int,
    max_weighted_tardiness: int,
    hint: Optional[List[ScheduledOp]] = None,
    max_deterministic_time: float = 30.0,
    random_seed: int = 42,
) -> BoundResult:
    """
    Proven lower bound on the cost of ANY feasible schedule whose weighted tardiness is at most
    max_weighted_tardiness. The cost is energy plus, in measured_peak mode, the demand charge
    exactly as evaluate_schedule reports it in total_bill_objective.
    """
    def energy(cap: float, time_limit: float) -> float:
        return energy_lower_bound(machines, jobs, operations, tariff, cap, horizon_slots, max_weighted_tardiness,
                                  hint, time_limit, random_seed)

    demand_rate = effective_demand_rate_per_kw(tariff, horizon_slots)
    if demand_rate == 0.0:
        bound = energy(kw_cap, max_deterministic_time)
    else:
        lowest = solve_lowest_peak(machines, jobs, operations, tariff, kw_cap, horizon_slots,
                                   max_weighted_tardiness, random_seed).peak_kw
        higher = [p for p in attainable_peaks_kw(machines, operations, kw_cap) if p > lowest + 1e-6]
        half = max_deterministic_time / 2
        bound = combine_energy_and_peak(
            energy(lowest, half), energy(kw_cap, half) if higher else math.inf,
            lowest, higher[0] if higher else None, demand_rate,
        )
    if bound == math.inf:
        raise ValueError("No schedule satisfies the cap, horizon and tardiness limit")
    return BoundResult(lower_bound=float(bound))
