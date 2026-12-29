# Power-Constrained Job-Shop Scheduler (OR-Tools CP-SAT)

[![CI](https://github.com/osamaaljamil/power-constrained-jobshop-scheduler/actions/workflows/ci.yml/badge.svg)](https://github.com/osamaaljamil/power-constrained-jobshop-scheduler/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![Solver](https://img.shields.io/badge/Solver-OR--Tools%20CP--SAT-orange)

A deterministic **power-constrained job-shop scheduler** for a 3-machine auto-parts cell (**Induction Heater `M1`**, **Heat-Treatment Furnace `M2`**, **CNC Machining Center `M3`**). Using Google OR-Tools CP-SAT, it enforces hard routing, machine capacity, release-time, and 15-minute plant kW-cap constraints (including idle load and operation start-up spikes), minimizes total weighted tardiness first, and then minimizes electricity cost—supporting both fixed Time-of-Use (TOU) tariffs and real public hourly/15-minute wholesale spot-price CSVs with optional measured peak-kW demand charges.

> **Simulation Notice:** All scheduling results below are **simulated**. Except for the real-factory check, they use synthetic auto-parts job sets with assumed machine power profiles. Schedules labeled `feasible` or `tardiness-feasible` hit the deterministic time limit and are **not** proven optimal; `optimal` means both steps (tardiness, then cost) were proven. `infeasible` means proven impossible for the given cap and horizon; `no-schedule` means the search ended without finding one, which proves nothing.

---

## Key Results: 30-day study (simulated)

100 jobs per month, scheduled as ten consecutive 3-day blocks, 120 kW cap, three independent job months per row. Bottleneck load is the share of each block that the busiest machine needs for its jobs. Total bill = energy for 30 days plus one monthly demand charge. Germany uses real November 2026 day-ahead prices; Bangladesh uses the official BERC 11 kV industrial tariff.

| Market | Bottleneck load | Saving vs. price-blind: mean (min / max) | vs. start-early | Mean saving per month | Largest possible remaining saving: mean / max |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Germany (DE-LU) | 40% | **5.70%** (5.47 / 6.02) | 5.83% | EUR 542 | 0.34% / 0.51% |
| Germany (DE-LU) | 60% | **2.69%** (2.46 / 3.14) | 2.61% | EUR 326 | 0.77% / 0.97% |
| Bangladesh (MT-3) | 40% | **3.88%** (3.50 / 4.17) | 3.99% | BDT 16,306 | 0.00% / 0.00% |
| Bangladesh (MT-3) | 60% | **2.23%** (2.02 / 2.45) | 2.39% | BDT 12,553 | 0.51% / 0.58% |

- **Same tardiness:** Weighted tardiness equals price-blind in every month. Late jobs were also no higher (mean 1.7 of 100 at 40% load, 9.7 at 60%), but the method does not guarantee that.
- **Peak power in Germany:** The mean monthly peak fell from 119 to 108 kW at 40% load, and to 117 kW at 60%. In all six months this is the lowest peak possible within the tardiness limit.
- **Most of the saving is cheaper energy:** The lower peak gives EUR 165 of the EUR 542 at 40% load, and EUR 30 of EUR 326 at 60%.
- **Knowing the whole month's orders adds little:** A "month plan" that knows them in advance saves 5.92% and 2.91% in Germany.
- **Bangladesh MT-3** bills demand on the sanctioned load, so scheduling can only save energy cost there.
- **Earliest due date (EDD):** At 60% load this rule could not fit every job inside its block, so it has no result.
- **Largest possible remaining saving** is a proven limit, as a share of the bill, on what any other schedule with the same blocks and tardiness limit could still save (`src/bound.py`).

### Tighter cap, and no start-up spikes

| Setting | Bottleneck load | Saving vs. price-blind: mean (min / max) | vs. start-early | Mean saving per month | Largest possible remaining saving: mean / max |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 95 kW cap, Germany (DE-LU) | 40% | **2.64%** (2.54 / 2.75) | 2.54% | EUR 240 | 2.47% / 3.58% |
| 95 kW cap, Bangladesh (MT-3) | 40% | **2.37%** (2.07 / 2.92) | 2.32% | BDT 9,947 | 1.58% / 2.03% |
| No spikes, Germany (DE-LU) | 40% | **4.31%** (3.99 / 4.49) | 4.48% | EUR 388 | 0.26% / 0.40% |
| No spikes, Germany (DE-LU) | 60% | **2.63%** (2.51 / 2.77) | 2.57% | EUR 305 | 0.58% / 0.80% |

- **95 kW cap:** The three machines draw 98 kW together, so they can never all run at once. Jobs have less room to move, and the saving drops from 5.70% to 2.64% in Germany and from 3.88% to 2.37% in Bangladesh. The peak stays at 94 kW for every method. This case was run at 40% load only: at 60%, a pre-test found no schedule for 3 of 30 blocks.
- **No start-up spikes:** The spikes are assumed values. Without them the German saving in EUR is 28% smaller at 40% load and 6% smaller at 60%.

Raw results: [`docs/results/`](docs/results/). All 24 job months took 15 minutes with 8 workers on a 6-core PC. Reproduce with:

```bash
python scripts/run_month.py --workers 4
python scripts/run_month.py --workers 4 --cap 95 --loads 0.4
python scripts/run_month.py --workers 4 --spike-scale 0 --markets DE-LU
```

Results were computed with OR-Tools 9.15.6755 and a deterministic limit of 5 per scheduling solve and 10 per energy bound. Repeated runs on the same PC gave identical costs. Other solver versions or machines can differ slightly.

---

## What was improved, why and how (December 2026)

The savings are almost the same as in the first version. What improved is how reliable the scheduler is, how well its results are proven, and how widely they are tested.

| What | Why | How | Result |
| :--- | :--- | :--- | :--- |
| **Price-aware search** | On hard job sets it could end with a higher bill than the simple start-early schedule. | It starts from the cheapest schedule already known within the tardiness limit, and returns that one if it finds nothing better. | Worst 3-day case vs. start-early: −0.92% → 0.00% |
| **Lower bound** | The old bound was too loose to show how good the schedules are, and it could change between runs. | It combines the energy model with a proof of which peak power levels are possible, and runs on one worker. | Germany, 60% load, largest possible remaining saving: 4.16% → 0.97% |
| **Baseline** | Many price-blind schedules tie on tardiness, so a single run is arbitrary. | The 30-day study now averages five solver seeds, as the 3-day study does. | 30-day savings changed by at most 0.07 percentage points |
| **Status labels** | A search that ran out of time was reported as `infeasible`, which means proven impossible. | New label `no-schedule`. | No false proof claims |
| **Input checks** | Other machine names crashed the `run` command, and some power values were silently rounded. | Any machine names work; power data the model cannot represent is refused with a clear message. | Clear errors instead of crashes or silently changed numbers |
| **Robustness studies** | The 120 kW cap is loose and the start-up spikes are assumed. | New 30-day studies with a 95 kW cap and without spikes. | Germany, 40% load: 5.70% → 2.64% (95 kW), 4.31% (no spikes) |
| **Real data** | All job sets were synthetic. | [Real-factory check](#real-factory-check-public-data) on public production data, with small parts of the week rescheduled again and again by CP-SAT. | 38.5% below the published cost, 70.6% with free machine choice |
| **Tests** | Few checks covered the solver's proofs. | Brute-force comparison on small cases, plus regression tests for the fixes. | 16 → 60 tests |

**Old and new values**

| Study | Mean saving vs. price-blind | Largest possible remaining saving: mean / max |
| :--- | :---: | :---: |
| 30-day, Germany, 40% load | 5.71% → 5.70% | 0.83% / 1.45% → **0.34% / 0.51%** |
| 30-day, Germany, 60% load | 2.76% → 2.69% | 2.18% / 4.16% → **0.77% / 0.97%** |
| 30-day, Bangladesh, 40% load | 3.89% → 3.88% | 0.00% / 0.00% → **0.00% / 0.00%** |
| 30-day, Bangladesh, 60% load | 2.23% → 2.23% | 0.56% / 0.64% → **0.51% / 0.58%** |
| 3-day, Germany, 40% load | 5.75% → 5.72% | 1.85% / 5.19% → **0.85% / 2.30%** |
| 3-day, Germany, 60% load | 4.15% → 4.32% | 3.66% / 10.91% → **2.59% / 11.00%** |

**What did not improve:** The largest 3-day gap is still about 11%; it comes from one very full job set. A second search method was also tested at the 95 kW cap, but it saved only about 0.2% more in Germany and nothing in Bangladesh, so it was left out.

---

## Quick Start & Reproduction Commands

```bash
pip install -r requirements.txt
pytest -v
```

### 1. Single-Instance Comparison & Gantt Chart (Real Public DE-LU Spot CSV + Measured Peak)
```bash
python -m src.cli run   --tariff config/tariff_eu_delu.json   --cap 120 --load 40 --seed 1001 --det-time 3.0   --verify-determinism --bound --out-dir output/gantt_demo
cp output/gantt_demo/gantt_120kw.png docs/images/gantt_120kw.png
```

### 2. Demand-Charge & Tariff-Spread Sensitivity Sweep (EU DE-LU `measured_peak`)
```bash
python -m src.cli sweep   --tariff config/tariff_eu_delu.json   --cap 120 --load 40 --seed 1001 --det-time 15.0   --demand-charges 0 5 15 30 60   --spread-multipliers 0.0 0.5 1.0 1.5 2.0   --out-dir output/sensitivity_demo
cp output/sensitivity_demo/sensitivity_sweep_plot.png docs/images/sensitivity_eu_delu.png
```

### 3. Bangladesh 11 kV (MT-3)
```bash
python -m src.cli run --tariff config/tariff_bd_mt3_11kv.json --cap 95 --load 60 --seed 42 --det-time 3.0 --out-dir output/bd_mt3_demo
```

### 4. Plant kW-Cap Sweep & Fresh Public Price Fetch
```bash
python -m src.cli sweep --tariff config/tariff_bd_mt3_11kv.json --caps 75 85 95 110 135 --out-dir output/sweep
python -m src.cli fetch-tariff --bzn DE-LU --start 2026-12-14 --end 2026-12-20 --hourly --out data/tariff_de_lu_hourly_custom.csv
```

---

## 3-day study (simulated)

Real DE-LU hourly prices for 14–16 December 2026, assumed demand charge (15 EUR/kW-month), 120 kW cap, 10 job sets per load level. Total bill means 3 days of energy plus the demand charge prorated to the same 3 days. One 60% set needs 72.5 hours, so its bill covers slightly more.

| Bottleneck load | Total bill saving vs. price-blind: mean (min / max) | vs. start-early: mean (min / max) | Mean peak kW (price-blind → price-aware) | Largest possible remaining saving: mean / max |
| :---: | :---: | :---: | :---: | :---: |
| 40% | **5.72%** (2.74 / 7.62) | 6.58% (2.85 / 9.20) | 116.2 → 101.7 | 0.85% / 2.30% |
| 60% | **4.32%** (0.54 / 6.46) | 4.93% (0.00 / 8.51) | 117.3 → 107.4 | 2.59% / 11.00% |

5 of the 20 price-aware schedules are proven optimal. The largest remaining gap comes from one very full 60% job set (seed 2010), where price-aware found nothing better than start-early.

Raw per-instance results: [`docs/results/`](docs/results/). Reproduce with `python scripts/run_stage2.py --workers 3` (7 minutes on a 6-core PC).

**How to read this**
- **Price-blind** minimizes weighted tardiness only. Many schedules tie, so the one returned is arbitrary. The tables use the average of five solver seeds, all started from the earliest-due-date schedule when there is one. In the 30-day study all five returned the same schedule in 26 of 30 German blocks at 40% load and 15 of 30 at 60%, so the average is not a robustness test.
- **Start-early** is also price-blind, but breaks those ties by starting operations as early as possible.
- **Price-aware** locks the lowest weighted tardiness found, then minimizes the bill. It starts from the cheapest baseline schedule that meets this limit, so in the 3-day study it cannot cost more than start-early. It can only cost more than the price-blind average if some price-blind runs were cheaper but later.
- **Weighted tardiness is locked, the number of late jobs is not.** Two schedules with the same weighted tardiness can have different numbers of late jobs.
- **Largest possible remaining saving** (`src/bound.py`) is how much of the bill any other schedule could still save under the same cap, blocks and tardiness limit. It combines a time-indexed energy model with the lowest peak power proven possible.

## Real-factory check (public data)

The studies above use synthetic job sets. This check uses real production data from a textile company that makes hang tags: 3 machines, 275 task runs, six days of electricity prices and solar power ([Zenodo 4106746](https://doi.org/10.5281/zenodo.4106746), MIT licence; [Mota et al., 2021](https://www.mdpi.com/1996-1073/14/2/462/htm)).

The problem differs from the main study: it has solar power, but no due dates, power cap or demand charge. It therefore uses its own CP-SAT model. The cost calculation reproduces the published cost exactly.

| Schedule | Energy cost (dataset units) | Change |
| :--- | :---: | :---: |
| Published (genetic algorithm, 2 hours on a laptop) | 36.42 | – |
| Simple greedy rule, same number of runs per machine as published | 31.08 | −14.6% |
| CP-SAT, same number of runs per machine as published | 22.39 | −38.5% |
| Simple greedy rule, free machine choice | 19.06 | −47.7% |
| CP-SAT, free machine choice | 10.69 | −70.6% |

- **Almost half of the gain comes from machine choice:** Some tasks need far less energy on another machine that the dataset also allows.
- **With free machine choice, the simple rule alone gets two thirds of the gain.** A large part of it therefore shows that the published schedule left room for improvement, not how good CP-SAT is.
- **Not proven optimal:** The search was still improving slowly when it stopped. The proven lower limits are 16.81 with the published runs per machine and 5.45 with free machine choice.
- **One measurement looks unusual:** `Harden[1]` uses five times less energy on `MAQ119` than on `MAQ118`, with zero power for more than half of the run. If that reading is wrong, the saving with free machine choice is smaller.
- **Use the percentages, not the amounts:** The power values appear to be watts but are priced as watt-hours per 5 minutes, which would make all costs 12 times too high.

Reproduce with `python scripts/run_factory_case.py --workers 10` (6 minutes on a 6-core PC). The schedules are in [`docs/results/`](docs/results/).

## Example Schedule (one 3-day block, December 2026 prices)

![Price-Blind vs. Price-Aware Gantt Chart](docs/images/gantt_120kw.png)

*One instance (`seed=1001`, 40% load). Energy cost 597.58 → 573.00 EUR (4.11%), total bill 771.58 → 729.00 EUR (5.52%), and at most 0.56% of the bill could still be saved. All 5 price-blind seeds gave the same result, so their average says nothing about robustness. Exact values for time-limited solves can differ slightly between machines.*

---

## Sensitivity Analysis (Demand Charge & Tariff Spread)

Because the Bangladesh tariff configs use a fixed sanctioned load (`120 kW`, `sanctioned_fixed`), changing the demand-charge rate there changes only the fixed monthly bill and does **not** affect the schedule. Schedule-affecting demand-charge sensitivity is therefore run on `config/tariff_eu_delu.json` (`measured_peak`) via `cli.py sweep`:

- **Tariff-spread multiplier $m \ge 0$ (fixed TOU):** $r_{\text{off-peak}}' = r_{\text{off-peak}}$, $r_{\text{peak}}' = \max\!\big(0,\; r_{\text{off-peak}} + m(r_{\text{peak}} - r_{\text{off-peak}})\big)$.
- **Tariff-spread multiplier $m \ge 0$ (hourly/15-min spot CSV):** mean-preserving scaling around the horizon mean $\bar{r}$, $r_t' = \max\!\big(0,\; \bar{r} + m(r_t - \bar{r})\big)$.
- **Total Bill definition:** In `config/tariff_eu_delu.json` (`prorate_demand_charge: true`), **Total Bill** equals `Energy Cost + Prorated Demand Charge` over the 3-day horizon (`288 / 2880 = 10%` of the monthly measured-peak demand charge). Full-month demand charges are also reported separately in the CSV.

![Demand Charge and Tariff Spread Sensitivity](docs/images/sensitivity_eu_delu.png)

*Simulated on `seed=1001`, 40% load, 120 kW cap, `det_time=15.0`. One job set and three days of prices (14–16 December 2026), so read it as a trend, not a forecast.*

---

## Data Sources Table

Allowed labels: `official`, `measured`, `datasheet`, `public dataset`, `third-party`, `assumed`.

| Parameter / Asset | Value(s) | Label | Source & Verification Status |
| :--- | :--- | :---: | :--- |
| **Machine `M1` (Induction Heater)** | Idle `3.0` / Proc `45.0` / Startup `15.0` kW | `assumed` | Synthetic auto-parts cell placeholder (`data/machines.csv`) |
| **Machine `M2` (Heat-Treatment Furnace)** | Idle `8.0` / Proc `35.0` / Startup `12.0` kW | `assumed` | Synthetic auto-parts cell placeholder (`data/machines.csv`) |
| **Machine `M3` (CNC Machining Center)** | Idle `2.0` / Proc `18.0` / Startup `6.0` kW | `assumed` | Synthetic auto-parts cell placeholder (`data/machines.csv`) |
| **Synthetic Jobs & Operations** | 10 jobs, 30 ops, 15-min slots | `assumed` | Fixed-seed generator (`src/data.py`, `data/jobs.csv`, `data/operations.csv`) |
| **DE-LU Prices, November 2026** (30-day study) | 2,880 15-min prices, `78.45–653.38 EUR/MWh` | `public dataset` | Bundesnetzagentur \| SMARD.de via Energy-Charts API (`CC BY 4.0`, wholesale only) |
| **DE-LU Prices, Dec 14–20, 2026** (3-day study and examples) | hourly means of the 15-min prices | `public dataset` | Same source. The studies use the first three days |
| **EU Measured-Peak Demand Charge** | `15.0 EUR/kW-month` | `assumed` | Placeholder |
| **Power Factor** | `1.0` | `assumed` | Demand is billed per kW |
| **Bangladesh 11 kV (MT-3)** | Peak `16.06`, off-peak `11.56` BDT/kWh, demand `90` BDT/kW/month on sanctioned load, peak 17:00–23:00 | `official` | BERC retail tariff notice, 3 June 2026, effective from the June 2026 bill month |
| **Bangladesh 33 kV (HT-3)** | Peak `15.93`, off-peak `11.47` BDT/kWh | `official` | Same notice. Not applicable to a 120 kW plant; used only by earlier experiment scripts and as the `sweep` default |
| **Sanctioned Load** | `120 kW` | `assumed` | Assumed plant contract |
| **Hang-tag factory data** (real-factory check) | Machine power per 5 minutes, orders, prices, solar power | `public dataset` | Mota et al. 2020, Zenodo (`DOI: 10.5281/zenodo.4106746`, MIT). See `data/factory_hangtag/SOURCE.md` |
| **External Machine Power References** *(for orientation, not used here)* | CNC & 10-machine plant smart-meter logs | `public dataset` | HIPE v1.0.1 (`DOI: 10.5281/zenodo.14054902`, CC BY 4.0); Wuwer & Brillinger 2021 (`DOI: 10.17632/7cghj7fffp.1`, CC BY 4.0) |

---

## Limitations
- **The 120 kW cap is loose:** All three machines running together draw 98 kW, so this cap only forbids starting `M1` and `M2` in the same slot while `M3` runs or starts. See the 95 kW study for a cap that really binds.
- **Start-up spikes are assumed and generous:** Every operation pays its full spike for a whole 15-minute slot, even right after another job on the same machine. All peaks above 98 kW come from these spikes. See the no-spike study.
- **Perfect three-day foresight:** Each block is planned with all three days of prices and orders known at the start. Real day-ahead prices are published only for the next day, so real German savings would probably be lower. The Bangladesh tariff is fixed in advance, so there only the orders are assumed known.
- **Few independent cases:** Three job months per setting, and all of them use the same month of prices. Both markets share the same job sets. Min / max therefore shows the effect of different orders only.
- **No labour cost:** Night work costs the same as day work.
- **No Waiting, Storage, Cooling, or WIP Cost:** Jobs can wait any length of time between machines with no storage, cooling, or work-in-progress (WIP) penalty (e.g., heated billets leaving the induction heater do not lose thermal energy or incur re-heating penalties while waiting for the furnace or CNC).
- **Feasible ≠ Proven Optimal:** In the 30-day study at 120 kW, 26 of the 60 German price-aware blocks hit the solver time limit (none of the 60 Bangladesh blocks). In the 3-day study 15 of 20 did. Use `--bound` to see how far one schedule can be from optimal.
- **Block structure:** The month is solved block by block. Jobs do not cross blocks, the running monthly peak is carried forward, and the factory works all 30 days.
- **Bills are partial:** German bills contain wholesale energy and an assumed demand charge only. Supplier margin, per-kWh fees, levies and VAT are left out. Flat per-kWh fees would not change the saving in EUR, but would lower the percentage.
- **Simulated inputs:** Machine power, job orders, the German demand charge and the 120 kW sanctioned load are assumptions.

---

## Repository Layout
```text
power-constrained-jobshop-scheduler/
├── .github/workflows/ci.yml              # GitHub Actions pytest + CLI smoke test (Python 3.11 & 3.12)
├── config/
│   ├── tariff.json                       # Same as tariff_bd_tou.json, used by earlier scripts
│   ├── tariff_bd_tou.json                # Bangladesh 33 kV HT-3 config (official rates, not applicable at 120 kW)
│   ├── tariff_bd_mt3_11kv.json           # Bangladesh 11 kV MT-3 config (official rates)
│   ├── tariff_eu_delu_nov2026.json       # 30-day study: DE-LU November 2026
│   └── tariff_eu_delu.json               # EU DE-LU hourly spot CSV + measured peak demand config
├── data/
│   ├── machines.csv                      # 3 auto-parts machines (assumed kW + source labels)
│   ├── jobs.csv                          # Canonical 10-job synthetic dataset (seed 42)
│   ├── operations.csv                    # 30 operations with routings and 15-min slot durations
│   ├── tariff_de_lu_hourly_dec2026.csv   # Real DE-LU hourly spot prices (CC BY 4.0)
│   ├── tariff_de_lu_15min_dec2026.csv    # Real DE-LU 15-min spot prices (CC BY 4.0)
│   ├── tariff_de_lu_15min_nov2026.csv    # Real DE-LU 15-min spot prices for the 30-day study (CC BY 4.0)
│   └── factory_hangtag/                  # Public data for the real-factory check (MIT) + SOURCE.md
├── docs/results/                         # Per-run and summary CSVs behind every results table
├── docs/images/
│   ├── gantt_120kw.png                   # Price-Blind vs. Price-Aware Gantt + load chart
│   └── sensitivity_eu_delu.png           # Demand-charge & tariff-spread sensitivity chart
├── src/
│   ├── data.py                           # Models, provenance fields, CSV/JSON loaders, sensitivity overrides
│   ├── bound.py                          # Proves a cost lower bound (energy model + attainable peak levels)
│   ├── costing.py                        # Tariff expansion, spread scaling, PF demand charge, validator
│   ├── solver.py                         # EDD, price-aware, price-blind and start-early schedulers, lowest possible peak
│   ├── export.py                         # Excel workbook, Gantt, cap-sweep & sensitivity plots
│   └── cli.py                            # Unified CLI (run, sweep, fetch-tariff)
├── scripts/                              # 30-day study (run_month.py), real-factory check (run_factory_case.py), 3-day experiments
├── tests/                                # Hand-solved and brute-force cases, determinism, CLI, sensitivity, data-source & regression tests
├── pyproject.toml
├── requirements.txt
└── LICENSE
```
