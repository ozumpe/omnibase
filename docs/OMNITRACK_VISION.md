# From Class 2 to omnitrack — building a digital twin with omnibase

**Status (v0.13.0).** Phases A and B (§4) are done; Phase C is under way with
its first stochastic contract, `ca_price_wholesale_dist` (OMNI-316).

- **E1 is built:** the `Clock` port, `Sensor`/`SimSensor`, the sanitising door,
  EIA capture and replay, fixtures with their replay order, seeded scenarios,
  and prediction error with skill against climatology
  ([SENSOR_RUNBOOK.md](SENSOR_RUNBOOK.md)).
- **One gated twin:** `ca_price_wholesale` (OMNI-163), next week's California
  price from the LA spot price, judged on a private held-out fixture with a
  holdout budget (D5), a training split and a sandboxed workbench for the
  proposer.
- **Phase B is built:** a sustained model-error breach starts a retrain
  (`--loop-trigger model-error`), and retraining that stops helping stops
  (`sis/futility.py`). Its milestone is `scripts/phase_b_demo.py`.
- **E2 in progress (Phase C):** the determinism field, the seed requirement at
  the interface gate, proper scoring rules (`sis/scoring.py`) and the backtest
  gate's stochastic comparator (N seeded samples scored by CRPS) and its
  calibration check, distributional invariants and scenario bounds exist, shown
  by `scripts/phase_c_demo.py` on a synthetic contract. The first stochastic
  contract, `ca_price_wholesale_dist` (OMNI-316), forecasts California's price
  as a distribution; no candidate has passed it on the real held-out weeks
  yet. Sensor discovery has begun: `python -m sis.discovery worklist` lists
  the weeks no known input explains (OMNI-322).
- **Phase D has begun:** E4 is built, and two more actors are declared: West
  Coast gasoline stocks four weeks ahead (`specs/wc_gasoline_stocks/`, OMNI-360)
  and the pump price outside California (`specs/wc_price_ex_ca/`, OMNI-364).
  Each runs once a human promotes its held-out weeks. E3, E5 and Phase G are not
  built.

Read [`CLASS2_CONTRACT.md`](CLASS2_CONTRACT.md) first: this is its
continuation. [`SERVE_CANARY.md`](SERVE_CANARY.md) is the online half of the
same verification story. What each release carried is in `CHANGELOG.md`.

---

## 1. The thesis

**omnitrack is not one system omnibase builds. It is N modelled actors, each of which is
a contract plus a deploy slot on the same engine.**

The engine is already target-agnostic — nothing in `sis/` knows a target by name, and a
new target is "a `specs/` directory plus a registry entry, not an engine change." That
property is the whole plan. A new modelled actor — a supplier, a junction, a regulator, a
tenant — is a new contract, a new slot, an episodic partition, and a share of the budget.
It is *not* a new omnibase.

Separate omnibase *instances* may eventually make sense for ops reasons (independent
failure domains, independent cadence, separate ownership). That is a deployment decision
to defer (**D1**). The decision to make now is that **the contract boundary is the actor
boundary**, because that is what gives credit assignment: a system-level score is one
scalar for hundreds of components and nothing converges against it.

---

## 2. What the engine provides — and what it doesn't

| Capability | Current implementation | Gap for omnitrack |
|---|---|---|
| Verify a built feature offline | ✅ `FeatureContract` + invariants + backtests | assumes a **deterministic** entry point |
| Verify on live traffic | ⚠️ `ServeCloud` mechanics for stub optimization runs | stateless only; non-stub proposers and Class 2 are refused pending isolation/domain integration |
| Any target, any language | ⚠️ contract yes; `ToolchainAdapter` **parked** (OMNI-20) — Python only today | — |
| Spec → contract | ✅ contract-author actor (human-reviewed) | — |
| **Read the world** | ✅ Clock, Sensor, SimSensor, sanitisation, EIA trace capture/replay, seeded scenarios, promoted domain fixtures (`ca_price_wholesale`) | one domain only |
| **Know the model is wrong** | ✅ prediction error and skill against climatology, the scored error series, `--loop-trigger model-error` (Phase B) | per-actor thresholds stay case by case (D9) |
| **Model non-deterministic reaction** | ❌ | every gate compares values, not distributions |
| **Hold live state across a swap** | ❌ | canary works *because* the target is stateless |
| **Many targets in parallel** | ⚠️ one loop per box works for every modelled actor, with a deploy slot and a budget share each (OMNI-357, 358) | one actor's cycle at a time |
| **Catch emergent misbehaviour** | ❌ | every actor can pass locally while the system oscillates |

Six gaps, five new components — the sixth ("know the model is wrong") is wiring, not a
component: Phase B connected prediction error to the trigger shape that already existed.
None of this is an engine rewrite.

---

## 3. The five new components

### E1 — `Sensor` port (+ a clock)
A dedicated port with two adapters: `EIASensor` (captures and reads observations)
and `SimSensor` (replays supplied readings, including seeded scenarios from
`specs/scenarios.py`, OMNI-34).
Paired with a `Clock` port so the twin can
run in event time, not wall-clock.

**The port and its simulated adapter are built too** (OMNI-31): `Sensor`, `Reading` and
`TimeAxis` in `sis/ports.py`, `SimSensor` and `replay` in `sis/adapters.py`. A reading
carries two times, `event_time` and `known_at`, and every read names which one it means.
The real adapter is built as well (OMNI-33): `EIASensor` in `sis/adapters_real.py`
captures EIA's bulk file into an append-only trace (`sis/sensor_trace.py`, D12's capture
format) through the sanitising boundary (OMNI-32). Scenario generation is built as
well (OMNI-34): seeded supply-shock, outage, national-move and demand-shock episodes
with missing, re-published and withdrawn weeks, D7's two copies (`specs/scenarios.py`
pinned and FORBIDDEN, `runtime/scenarios.py` SOFT), wired into the invariant gate as
`fuel_scenario_states`, and D4 in code: a backtest fixture holding source `sim` is
refused.

**The clock half is already built** — `sis/clock.py` (OMNI-23) ships `WallClock`,
`ReplayClock`, and timezone-required `event_time` parsing, so what remains of E1 is the
scenario generator and the approved domain fixtures. Note what that module already settled, so E1 doesn't
relitigate it: event time is *not* used for durations (the benchmark gate keeps
`perf_counter`) and *not* for the audit trail (`SelfModel.record` stays on the wall
clock). Only "when did something happen out there" goes behind the port.

This single component pays for itself three times:
1. it is the input to the twin;
2. it is the **scenario generator** — drive the model into situations that have never
   happened;
3. it is the **input generator for the gauntlet**, which closes the open problem
   `CLASS2_CONTRACT.md` flags ("property generators are real work"). Same trick as the
   oracle being both reference and prompt source: one artifact, two uses.

**The trap:** if the simulator generates the test inputs *and* the model is judged against
the simulator, the loop closes with no contact with reality — and the simulator is itself a
model you are also improving. The rule that prevents it: **simulation is for refutation,
real data is for acceptance.** Sim finds failure modes and drives coverage; promotion
requires real-trace evidence (**D4**). The simulator gets its own contract, backtested
against recorded sensor traces, or it drifts and takes everything downstream with it.

**The boundary for the second trap below is built** (OMNI-32): `sis/sensor_input.py`.
Every record a real adapter fetches goes through `sanitise`, and free text is carried as
`UntrustedText`, which is inert wherever it is formatted.

**The second trap: sensor data is untrusted input.** The existing hard rules treat
generated *code* as untrusted; a `RealSensor` adds untrusted *data* — readings an outside
party can influence. Traces flow into scenario libraries, backtest fixtures, and (because
the proposer prompt is contract-derived) potentially into LLM prompts: prompt injection
via a sensor trace is a real risk class, not a hypothetical. Anything that travels from
`RealSensor` into a prompt or a contract artifact gets the same skepticism as generated
code — sanitised, size-bounded, never interpolated raw.

One operational note, already learned elsewhere in this repo: detached Ray actors inherit
the driver's environment at *creation*, so `Sensor`/`Clock` configuration must be passed
per cycle as arguments, never read from env vars after bootstrap (same rule as
`SIS_CONTRACT`).

### E2 — the determinism axis and the distributional gate family
The load-bearing change: **correctness stops being a value and becomes a distribution.**
A reaction model ("how would this institution respond to X") has no reference oracle, no
single right answer, and only sparse ground truth.

**This is an axis, not a Class 3.** The tempting move is to call it a third contract class
after optimisation (Class 1) and feature construction (Class 2), and that would be a
category error with real downstream cost. Classes 1 and 2 differ by *what the task is* —
optimise a working function, versus build one from a spec — and correspondingly by where
truth comes from. Determinism differs by *what the output is*, and it crosses both:

|                          | Deterministic                                   | Stochastic                                                        |
|--------------------------|-------------------------------------------------|-------------------------------------------------------------------|
| **Optimise** (Class 1)   | differential vs reference + benchmark *(today)*  | distributional equivalence vs reference + benchmark                |
| **Construct** (Class 2)  | acceptance + invariants + backtest               | acceptance bounds + distributional invariants + calibration/skill  |

A slow Monte Carlo simulation someone wants sped up is the top-right cell: unambiguously
a Class-1 optimisation, unambiguously stochastic. A "Class 3" has no room for it.

So determinism is **a field on the contract, defaulting to deterministic** — not a new
contract type. Three consequences worth stating plainly:

1. **Deterministic contracts stay deterministic, permanently.** There is no ladder to
   climb and no upgrade path to opt out of. A contract that declares nothing behaves
   exactly as it does today, forever.
2. **The gate *stack* never branches on determinism.** Only the **comparator** inside a
   gate does: exact-or-tolerance versus a proper scoring rule. One pipeline, swappable
   comparison — which is why `Backtest.compare` in OMNI-19 is the whole mechanism rather
   than a convenience.
3. **The only structural addition is the seed requirement**, and it applies solely to
   contracts that declare themselves stochastic.

With that framing, the Class-1 stack maps over almost line-for-line:

| Existing gate | Stochastic analogue |
|---|---|
| `ast` / `mypy --strict` | unchanged |
| **no-op check** | **must beat the base-rate / climatology baseline** (skill > 0) |
| interface | unchanged, **plus the entry must take an explicit seed** |
| acceptance tests | named scenarios with expected *bounds*, not expected values |
| **differential vs reference** | no reference → **calibration + distributional invariants** over N sampled runs |
| **benchmark ≥ margin** | **proper scoring rule vs the incumbent, by margin** (Brier / log score / CRPS) |
| canary on live traffic | paired live prediction-error vs incumbent |

Three details carry the weight:

- **The no-op analogue is not optional.** A model that always predicts the base rate is
  perfectly calibrated and useless. The gate is calibration *and* discrimination against a
  climatology baseline — structurally the same check that already rejects an unchanged
  candidate as `no_change`.
- **Determinism under seed is a hard interface requirement.** Without it the gauntlet
  cannot reproduce a failure and every distributional gate is noise.
- **`diff_trials` generalises directly** (`sis/contract.py`): 300 randomised trials becomes
  "N sampled runs", so statistical power is a contract field, not a new concept.

**Anti-gaming gets genuinely weaker here, and this is the one real regression.** A
candidate can overfit sparse historical episodes, and the accept/reject signal leaks the
holdout one bit per cycle — the loop overfits data it never saw, purely through selection
(the adaptive-data-analysis problem; cf. Dwork et al.'s reusable holdout). Mitigation fits
what already exists: a held-out episode split inside the POLICY-FORBIDDEN `specs/` space
that never enters the proposer prompt, plus a **holdout-evaluation budget** as a brake next
to the CEO's spend cap. The episodic store already records every rejected diff and the gate
that caught it, so holdout burn is measurable from data being written today (**D5**).

### E3 — Stateful swap
The Serve canary works *because* `/sort` is stateless by construction. A modelled actor
holds live state by definition. There are two ways out and they differ enormously in cost —
see **D2**. Externalising state behind a `StateStore` port collapses this component into
the canary pattern that already works; keeping state in the actor requires drain/handoff
semantics, a versioned state schema, a contract-verified `migrate()`, and trajectory
comparison rather than single-output comparison.

This is also where the **atomic actor swap** scoped out of
[`SERVE_CANARY.md`](SERVE_CANARY.md) (and sketched in `DESIGN.md` §4: spin up the new
version, shadow-run, swap the named-actor handle) comes home: E3 either *is* that design
or must subsume it. The Serve canary and develop blue/green are frozen as experimental
until this phase (OMNI-209). Neither the swap nor E3 has a design doc yet — whoever
schedules either piece first writes the one document, so drain/handoff machinery isn't
built twice.

### E4 — Per-actor slots
Registry entries, a deploy slot per modelled actor, an episodic partition per actor, and a
budget share. All four are built: the registry (OMNI-356, `sis/modelled_actors.py`), the
slots (OMNI-357, one per contract), and one loop over every actor with a budget share each and
the episodic log read per actor (OMNI-358, `sis/budget_share.py`, `sis/actor_log.py`). One actor can be rolled back to its previous merged version while the others carry on (OMNI-359, `sis/rollback.py`). Mechanically the smallest of the five. **The CEO brake stays
global** — N loops each honouring their own cap is N times the budget.

### E5 — Emergence gate
Per-actor contracts cannot see oscillation, deadlock, or cascade. A second, slower
verification level: a system-level backtest over a multi-actor scenario, run every N cycles
rather than every cycle. Structurally the same split as gauntlet (fast, offline) vs canary
(slow, live), one level up. Advisory before blocking (**D10**).

Also needed here: **interaction contracts.** A's model of how B reacts, versus B's own
model of itself. Without an explicit protocol between modelled actors, each drifts into
private assumptions. An actor's *observable behaviour* wants to be a port, with a contract
on the interface, not only on the implementation.

---

## 4. Sequencing

Each phase ends in something runnable, in the style of the RUNBOOK levels.

| Phase | Delivers | Milestone you can run |
|---|---|---|
| **A** | E1: `Sensor` + `Clock` ports, real + sim adapters, one domain (the California gasoline market, D0) | drive the twin from a recorded trace *and* from a generated scenario; prediction error computed, nothing acts on it |
| **B** | prediction error as trigger | a **sustained model-error breach** starts a cycle, exactly as a sustained SLO breach does today — reuses the existing monitor/brake shape; the error series is kept in the episodic store (`sis/error_series.py`, see D9) |
| **C** | E2: the determinism axis + distributional comparators | one actor's reaction model passes/fails on calibration + skill + invariants, against a held-out split it never sees |
| **D** | E4: per-actor slots | two modelled actors improving independently on one engine; roll one back without touching the other |
| **E** | E3: stateful swap | swap a live actor's model version under load, state preserved, nothing else restarts |
| **F** | E5: emergence gate + interaction contracts | system-level backtest over a multi-actor scenario; advisory verdict |
| **G** | omnibase as its own target, behind a sealed judge ([OMNI-193](https://olafzumpe.atlassian.net/browse/OMNI-193)) | the loop proposes a change to omnibase's own engine code; it is validated, served as green beside blue and swapped in live (E3), or retired and reverted; a human signs off before `main` |

Phase B's milestone runs with no credentials: `poetry run python scripts/phase_b_demo.py`
(OMNI-199, [SENSOR_RUNBOOK.md](SENSOR_RUNBOOK.md#the-phase-b-demo-omni-199)).
Phase C's gates have a demo too, on a synthetic contract: `poetry run python
scripts/phase_c_demo.py` (OMNI-317, [SENSOR_RUNBOOK.md](SENSOR_RUNBOOK.md#the-phase-c-demo-omni-317));
the milestone itself is `ca_price_wholesale_dist` (OMNI-316) passing or failing on its
real held-out weeks.

Rationale for the order: **sense → notice you're wrong → verify a fix → parallelise →
swap live → integrate.** A and B are cheap and unlock the honest version of every later
demo (you cannot backtest without event time, and you cannot justify a cycle without a
model-error signal). C is the intellectual core. D is mechanical. E's cost is set entirely
by D2. F needs history that only exists after D and E have been running.

Phase G is the goal omnibase started from: the engine improving itself, not only a
model of the world. It comes last but **depends on E, not on F**: E is the live swap
that hot-deploying the engine's own code needs, while F's emergence gate is about
multi-actor twins, which self-improvement does not involve. Its other prerequisite is
built in none of A–F: everything that judges a change (the gauntlet, `specs/` and its
oracles, the spend cap and brakes, the policy and the configuration) moves out of what
the loop can edit, into a separate, signed package that the loop can only read and that
is verified before every cycle. Today `sis/policy.py` draws that line inside one
repository; for G it has to be a package boundary, or the cheapest improvement the loop
can find is a weaker test. Signing it reuses the tamper-evidence work of
[OMNI-191](https://olafzumpe.atlassian.net/browse/OMNI-191). Generated scripts and
actors run where candidates run now: in a sandbox with no network, no credentials and a
spend limit.

How the loop would take a whole Jira ticket (an extension or a new twin) as its
exam, with a plan a human approves first, is designed in
[DELIVERY_CONTRACT.md](DELIVERY_CONTRACT.md); nothing of it is built.

Phases A–C are the minimum that proves the thesis on one modelled actor. That is the
milestone worth aiming at before scoping the rest.

### A second use: acquisition target finder (idea, not planned)

Recorded as backlog epic [OMNI-340](https://olafzumpe.atlassian.net/browse/OMNI-340);
nothing is built. A buyer sets criteria (value, size, what a company works on, even
unannounced work) and omnitrack ranks companies that match. The criteria are the
contract. Patents, bills of lading, job postings and news are text sources that an LLM
reduces to dated signals, as in OMNI-326, read only from licence-approved sources
(OMNI-323), with `known_at` at publication so a backtest can ask whether the ranking,
using only what was public then, would have found the companies later acquired. Hiring,
shipping and patent filings often show a change of direction before any announcement,
which is where this pays off.

---

## 5. The verification model, in one picture

```
                 sim sensor ──┐                  ┌── refutation only
                              ├─> contract gates ┤
                real sensor ──┘                  └── acceptance evidence
                                    │
        per actor, per cycle ───────┤ fast: interface, acceptance, invariants,
                                    │       calibration, skill vs climatology
                                    │
        system, every N cycles ─────┤ slow: multi-actor backtest, interaction
                                    │       contracts, emergence
                                    │
                     live ──────────┘ canary: paired prediction error vs incumbent
```

Two rules hold the whole thing together, and both are carried over rather than invented:

1. **The implementer cannot edit its own exam.** `specs/` stays POLICY-FORBIDDEN, and that
   now covers oracles, invariants, scenario libraries, and held-out splits.
2. **Author and implementer are different actors.** The domain laws — "cargo is conserved",
   "a regulator never acts before notice" — come from a human or the contract-author actor
   under review, never from the loop.

---

## 6. Decisions to be made

Numbers are stable identifiers, not an ordering — the → line on each gives its deadline.
Each entry states a recommendation; where a decision has been taken it follows below it and
supersedes it. **All of D0–D12 are decided** (register settled 2026-08-28; D0 revised
2026-09-24 — the California gasoline market replaces regional air traffic). D10 decides
the *mechanism* — advisory first, with an empirical criterion for the blocking flip —
while the flip itself deliberately stays a Phase-F call; see its entry.

**D0 — What slice of the world does omnitrack model first? DECIDED (revised 2026-09-24):
the California gasoline market first, read from EIA's weekly data; Iowa's spirits supply
chain second.** This supersedes the first decision (2026-08-14, regional air traffic),
which is kept below with the reason it was dropped.
Everything in §8 — ground-truth density, episode frequency, sensor availability — is a
property of this choice, and it determines the first `RealSensor` adapter and the domain
of Phase A. **D8** then decides who decomposes the chosen domain into modelled actors.
→ *Decided before Phase A, as required; revised before any Phase-A code existed, so
nothing built is thrown away.*

*Why it was revisited.* Air traffic was always an example of the idea, never the idea.
The idea is a server that adapts itself to new tasks: a new domain arrives as a spec, and
the running system extends itself to model it. omnibase is the engine that does the
extending; the product is that self-adapting domain server, not the engine and not any
one domain. Judged as a proof of concept of *that*, air traffic was interesting but of
limited use — there is little anyone would do with a passive airspace twin, and it
carried the heaviest optics tax of any candidate. The first domain should instead be one
where a twin is useful; whose real data is still being published, because a live canary
and D4's real-trace evidence both need a world that keeps producing readings; which is a
supply chain, so there are actors reacting to each other and E5 has something to catch
later; and which has recorded shocks to backtest against.

*Why fuel.* Every level of the chain has public data — refinery production and stocks,
regional stocks, retail prices, and demand through miles driven (traffic is a demand
sensor: fuel demand is roughly miles driven divided by fleet fuel economy). Shocks happen,
and they are on record. And nobody will ridicule the domain: society depends on fuel far
more than on anything that would draw that reaction, and no output of a passive market
twin is safety-critical.

*Why California first.* The US publishes fuel prices by area, not by station, so the
first twin is an area twin — and California is the area where area-level effects show up
most clearly. Its market is largely separate from the rest of the country's, and EIA
publishes its prices at three levels (state, Los Angeles, San Francisco). The first
episode is already in the data, verified 2026-09-24 against EIA's weekly series:
California's regular reformulated retail price rose from $5.05 to $6.21 a gallon in the
four weeks to 3 October 2022, while the US regular reformulated price rose $0.16 — the
California premium doubled, from $1.03 to $2.03. West Coast (PADD 5) gasoline stocks
bottomed the same week (24,675 thousand barrels on 30 September, down from 29,192 on
5 August) and had rebuilt to 29,943 by 25 November, when the premium was back under $1.
What caused it is not verified here; the fixture (OMNI-35) records what the series show,
not a story about them.

*Why Iowa second.* The Iowa liquor sales table is the one public dataset found that
reaches every entity in a supply chain: each invoice line from the state — the sole
wholesaler of spirits in Iowa — to each licensed store, naming the vendor, item, pack,
bottle cost and retail price, and bottles sold. That is where the entity-level twin
becomes possible, one modelled actor per store and per vendor, which is the long-term
shape §1 describes. It is second rather than first for two reasons. An entity-level twin
needs E4 (per-actor slots, Phase D) before it is more than one aggregate actor. And doing
it second *is* the proof of concept: the second domain arrives as a spec on an engine the
first one shaped, and the test is how much of it the running system builds itself. Two
domains on one engine is what "adapts itself to new tasks" has to mean in practice. Its
limits, known now: spirits only, and the rows are store orders from the state, not
consumer sales. Filed as
[OMNI-39](https://olafzumpe.atlassian.net/browse/OMNI-39), not yet broken into stories.

*Data sources, verified 2026-09-24.* Licence and terms of use are checked separately, by
a human, before any adapter is written against a source. **EIA's were checked by Olaf on
2026-10-13**: its data is public domain and may be reused and redistributed with an
acknowledgment that dates the publication ("Source: U.S. Energy Information
Administration (Oct 2008)"); the EIA name may not imply endorsement; and content may not
be modified while still naming EIA as its source. So a trace keeps EIA's values and unit
text as published, each capture records the acknowledgment, and anything derived from
them (a sum, an interpolation, a model's output) is ours, never labelled EIA's
(`sis/sensor_trace.py`, OMNI-33).

| Source | What | Level | Cadence, latest | Access |
|---|---|---|---|---|
| EIA weekly petroleum data | retail gasoline prices; gasoline stocks; product supplied | prices for 29 areas, incl. California, Los Angeles, San Francisco; stocks by PADD and sub-PADD (West Coast = PADD 5, not California alone); product supplied US only | weekly; prices to 21 Sep 2026, stocks to the week ending 18 Sep 2026 | bulk file `PET.zip` (56 MB, last refreshed 24 Sep 2026) needs no key; API v2 needs a free key |
| California Energy Commission, Weekly Fuels Watch | California refinery inputs, production and stocks | California refineries | weekly | dashboards; a machine-readable export is **not yet verified** |
| Caltrans PeMS | freeway detector volumes | California freeways, 5-minute | live | site answers; access not yet verified |
| FHWA Traffic Volume Trends | vehicle-miles travelled | by state | monthly, to July 2026 | public files |
| FHWA monthly motor fuel | taxed fuel volumes | by state | **stale** — newest files Sep 2023 | public files; not usable as a live sensor |
| Iowa liquor sales (BigQuery public copy) | invoice lines, state → store | per store, vendor, item | 34,016,839 rows, table modified 20 Sep 2026 | `bigquery-public-data.iowa_liquor_sales.sales`; the Iowa portal's old Socrata endpoint now returns 404 |
| Station-level fuel prices | per-station retail prices | Germany (Tankerkönig / MTS-K), France (roulez-eco), Western Australia (FuelWatch) | live | Germany needs a free key, France and WA none; **no US equivalent found** |

EIA series used above: `EMM_EPMRR_PTE_SCA_DPG`, `EMM_EPMRR_PTE_Y05LA_DPG` and
`EMM_EPMRR_PTE_Y05SF_DPG` (California, Los Angeles, San Francisco regular reformulated
retail), `EMM_EPMRR_PTE_NUS_DPG` (US), `WGTSTP51` (PADD 5 gasoline stocks). A second
verified episode, outside California: the Colonial Pipeline shutdown (7–12 May 2021)
shows in Lower Atlantic (PADD 1C, `WGTST1C1`) gasoline stocks as a drop from 24,621 to
22,711 thousand barrels in one week, then an overshoot to 30,079 by 25 June — part of
which may be seasonal. It is the candidate for a second area.

*What the choice costs.*
- **Few data points.** A weekly series gives 52 readings a year; the 2022 episode is
  about a dozen. §8's sparse ground truth applies from the first day, and D5's holdout
  budget is tight.
- **Area level only, in the US.** No public per-station US price feed exists, so the
  California twin is a market twin. Per-entity modelling waits for Iowa, or for a
  non-US station feed.
- **Series don't share a geography.** EIA's weekly stocks are for the West Coast region,
  not California; California's own refinery stocks are the CEC's, and that source is not
  yet verified as machine-readable.
- **Series don't share a clock.** Weekly stocks are dated by a Friday week-ending, weekly
  retail prices by a Monday, PeMS every five minutes and FHWA monthly. Merging them is
  the first thing the clock-cadence check (OMNI-35) has to handle.
- **A reading has two times.** The week it describes and the moment it became known are
  different, and a backtest that sees a value before it was published is seeing the
  future. The capture format (OMNI-33) records both.

*What carried over.* Everything domain-agnostic about Phase A survived the switch: the
`Sensor` port and `SimSensor`, the sanitisation boundary before any real adapter, the D7
simulator split, a first recorded fixture with a clock-cadence check, and prediction
error computed but not acted on. OMNI-30's stories were re-scoped on 2026-09-24, not
replaced.

Candidates considered and not selected:

- **Regional air traffic** (OpenSky / ADS-B Exchange) — the 2026-08-14 decision,
  superseded above. The richest, highest-frequency public data of every candidate and
  the most visual demo; also the heaviest scope and optics tax — the one domain where
  "wrong is dangerous" needs active management even for a passive twin — and, the reason
  it was dropped, of limited use as a proof of concept.
- **A beer supply chain** (brewery → distributor → bar: the bullwhip effect of MIT's Beer
  Distribution Game). The right shape and the best E5 story, but no real data at any
  level. Iowa is the same shape with real data.
- **Retailer APIs** (e.g. Amazon's). They show one seller's view of a storefront, not the
  chain behind it.
- **Bike-share network** (station GBFS feeds + historical trip data). Best fit on all four
  selection criteria (public/cheap data, frequent events, real structure to model, low
  stakes if wrong) and on §1's actor-network shape: each station is an actor, the
  rebalancing dispatcher is a literal regulator reacting to network imbalance. Cheapest
  Phase-A path — one station, fill-level from rides + weather — before any network model
  exists.
- **Regional power grid** (EIA + ISO real-time load). Strongest real structure to model
  (actual supply/demand balancing physics/economics); the regulator/supplier actor shape
  comes free from how the grid is already organised. More moving parts than bike-share to
  stand up a first fixture.
- **Multi-agency transit** (GTFS-realtime across a metro's subway/bus/rail). Best E5 story —
  cascading delay is the textbook "every local actor passes, the system misbehaves" demo —
  but that payoff needs several actors already standing, so it's a weaker Phase-A start.

**D1 — One engine with N contracts, or N omnibase instances?**
*Recommend one engine, N slots.* The engine is already target-agnostic; per-actor
separation buys credit assignment and rollback granularity without a second engine.
Separate instances become attractive only for independent failure domains and ownership.
→ *Decided before Phase D; cheap to revisit.*

Decision:
*One Engine with N Contracts*

**D2 — Where does twin state live: in the Ray actor, or behind a `StateStore` port?**
The highest-leverage decision in this document. *Recommend externalising it.* If modelled
actors are stateless compute over an external store, E3 collapses into the Serve canary
pattern that already works, and state migration becomes an ordinary schema migration with
its own contract. Keeping state in the actor means building drain/handoff, versioned state,
and trajectory comparison from scratch — and Ray cannot hot-swap an actor class anyway, so
you would be building that machinery regardless.
→ *Decided before any twin code is written. Retrofitting is a rewrite.*

Decision:
The actor state needs to be externalized. Ideally in DuckDB and in a human readable way.
Ideally, it should be possible to optionally store each transition with the clock time and the 
cause for transitioning to be able to debug/follow reasoning (it may not even take too much 
space if implemented right but it should probably not be the default).

**D3 — What is a reaction model, as an artifact?**
Generated Python with explicit parameters, a fitted statistical model, or an LLM called at
runtime? This determines what the gauntlet is even checking. *Recommend generated,
parameterised code — LLM at build time, not at runtime.* Runtime LLM calls put
non-determinism, per-request cost, and an unauditable dependency inside the twin, and no
gate in this document can verify them. If a runtime LLM is ever wanted, it is a distinct risk
class that needs its own design.
→ *Decided before Phase C.*

Decision:
Here we should compromise between using LLMs and still being able to test and simulate:
The power of LLMs is indispensable for certain applications to get real world real-time digital twins and it is good to have the option to use LLM responses - within testable and simulatable boundaries.
There will definitely be actors that need to use LLMs at some point and in some formalized ways - like expecting responses in certain formats (e.g. JSON with specified fields)
so it can be efficiently evaluated by code.
If an actor depends on LLMs, we need to be able to simulate the LLM responses for testing and game playing/simulating scenarios (e.g. answering with pre-canned responses, pre-defined scenarios).
In order to parameterize tests, we could have for each LLM dependent actor specialized LLM actors or interfaces (reverse of MCP servers), that can be mocked for testing purposes.

However, this should not be relevant until we need actors that interact with LLMs.

Points to remember:
- mocks need to verify how actors are handling the responses, never the LLM's behavior — so promotion evidence can't come purely from mocked responses, and the first LLM-dependent actor still needs its own design note
    (the original "distinct risk class" point survives this D3 compromise).
- Runtime LLM calls are per-request spend and must sit under the CEO brakes, which today only meter the proposer.
- All LLM responses are untrusted input (like sensor data in §3's second trap) — schema-validated, size-bounded, never interpolated raw. One genuine gap to name: an LLM-backed actor is STOCHASTIC on the E2 axis, but E2's hard requirement is "determinism under seed," which no LLM API can honor (temperature 0 is not determinism).

**D4 — What evidence is required to promote: simulated, real, or both?**
*Recommend real-trace evidence required for promotion; simulation for refutation and
coverage only.* Needs to be a contract field, not a convention, or it erodes the first time
real data is inconvenient.
→ *Decided with Phase A, as required; enforce from Phase C.*

Decision:
As base for a promotion decision, recorded and human approved real world data is preferred, simulated data is to be used, if no recorded data is available (all tests must pass and it needs to be able to tolerate live traffic).

Before a promotion we should expose the candidate to real world traffic and look at the error rate (if it can handle the format and the volume, and if there are no exceptions and probably if the responses are in an expected range)

**D5 — How is holdout burn managed?**
Options: rotating splits, a fixed evaluation budget, noised score reporting, or all three.
*Recommend budget + rotation, with burn measured from the episodic log* (the data is
already being written). The alternative is silent overfitting that no gate reports.
Rotation implies ongoing writes into `specs/` — the ingestion path is **D12**.
→ *Decided ahead of Phase C.*

Decision:
Go with the recommendation: budget + rotation, with burn measured from the episodic log.

Built: the budget (OMNI-207, `sis/holdout.py`), counted per held-out fixture from the
episodic log, and rotation (OMNI-225, `scripts/build_fixture.py --rotate`): the weeks
after the held-out set become the new one, the old set joins the training split, and
both reach `specs/` by one human promotion (D12), or by the weekly AWS box's signed
re-draft (OMNI-215): of a fixture you already approved, never of a new one.

**D6 — Event time or wall-clock?**
*Recommend event time behind a `Clock` port, with wall-clock as one adapter.* Backtest and
replay are impossible without it, and it is nearly free at the start and painful later.
→ *Decided with Phase A.*

Decided as recommended: event time behind a Clock port with wall-clock as one adapter

**Replay order, decided with OMNI-35 (2026-10-15), before the first fixture was
recorded.** A replay runs on `known_at`, the order in which the world revealed itself,
and `event_time` is data. At decision time `t` a model sees the readings with
`known_at <= t`: per period the latest vintage as of `t`, and nothing a later
withdrawal hid (`sis/replay.py`, `as_of`). Mixed anchors (Friday-dated stocks,
Monday-dated prices) are not aligned; resampling is a model's choice. By `event_time`, a
model asked on Monday 3 October 2022 would see the stocks for the week ending Friday 30
September, published the Wednesday after. Within a period no two lines share a
`known_at` (OMNI-160), so no tie decides an order. Backfilled history carries schedule
times, which an irregular delay makes too early, so a fixture's readings are checked
against a release calendar a human verified (`sis/fixture_builder.py`).

**D7 — Is the simulator part of the exam or a target the loop may improve?**
Tension: you want the simulator to get better, but it generates the test inputs.
*Recommend splitting it* — the generator mechanism is FORBIDDEN, the scenario library is
reviewed data, and simulator improvements go through their own contract judged against
held-out **real** traces. Never against itself.
→ *Decided before Phase C.*

Decided as recommended:
the simulator needs to be an improvable target. All improvements must only be judged against held-out real traces and 
never be judged against its own output, with a copy that generates the gauntlet inputs staying FORBIDDEN at a pinned 
version, improvements reaching it only via the human-approved promote path. This split is what prevents a closed loop.

**D8 — Who decides what the modelled actors are?**
Human/PM-authored ontology, or loop-proposed decomposition? *Recommend human-authored for
v1.* This is the same input class as the domain invariants — a small, stable, high-value
human contribution. A loop that chooses its own decomposition is also choosing its own
scoring boundaries.
→ *Decided before Phase D.*

Decided as recommended:
A human should decide what the modelled actors are. However, this human decision can be driven by a
proposal from any of the actors, but it must be approved by a human.

**D9 — What counts as "the model is wrong enough to act"?**
A per-actor prediction-error budget with a sustained-breach rule, mirroring the existing
SLO trigger. The open question is whether the threshold is absolute, relative to the
incumbent, or relative to climatology. *Recommend relative to climatology* — it is the only
form that stays meaningful as the model improves.
→ *Decided ahead of Phase B (the two-trigger structure; per-actor thresholds stay case-by-case, see below).*
→ *Climatology built (OMNI-195): the latest value plus the mean change from that ISO week
to the next over up to five earlier years, from the as-of view; the report carries the skill
against it. The triggers themselves are OMNI-196/197.*
→ *Climatology sees only what the predictor is shown (L77, OMNI-222): the same 52-week view,
so one earlier year, matched 52 weeks back rather than by ISO week, which a
53-week year put out of view (OMNI-238). A lead built on history the model is
never shown is not headroom a code change could capture.*
→ *The two decisions are built (OMNI-196, `sis/model_error.py`): an error budget on a
window's MAE and a floor on its skill, separate rules and separate streaks, both sustained
(over windows that share no week, OMNI-221) and both refusing to judge too few weeks.*
→ *The error series they judge is kept (OMNI-198, `sis/error_series.py`): scored after each
capture, each week once per predictor version, in the episodic store, a revised actual a new
row, never an overwrite. The predictor scored is the deployed twin as merged, not the
persistence baseline (OMNI-230).*
→ *Wired into `--loop` (OMNI-197, `--loop-trigger model-error`, off by default): a standing
error-budget firing pages and starts a cycle, skill decay starts one; the knobs are config
(`model_error.mae_budget` and `breach_weeks`), tight early and loose later (OMNI-213).*
→ *Demonstrated (OMNI-199, `scripts/phase_b_demo.py`): a seeded supply shock breaches the
budget for two windows, pages and starts a cycle; a quiet market starts none. The scenario
only starts the cycle; its candidate is still judged on held-out history (D4).*
→ *Thresholds are per actor (OMNI-356): each modelled actor's declaration may set its own
budget, floor and breach length; `model_error.*` is the default.*

That's a decision to be made case by case, actor by actor and project by project. My opinion is to optimize the implementation
of a model over time based on historic values/timelines. The situation for each actor can change suddenly and drastically - 
even the climatology option can become unreliable quickly. It is paramount to keep a detailed history 
of input values, and actions. Then come up with the most applicable model for each of the actors over time - maybe 
through regression or appropriate functions, backward propagation, whatever fits.

What counts as a model is wrong enough to act? I think it depends on the context and the specific requirements of each actor but mainly two criteria:
- Absolute error budget → "is the active twin fit for its purpose right now?" This is a safety or utility statement. Consequence: alert a human, downgrade confidence, stop trusting the output — and also initiate an improvement cycle, because an unfit twin must adapt to the world as it now is, whether or not the model itself got worse. 
- Skill vs climatology → "is there recoverable headroom a code change could capture?" Consequence: spend LLM budget on a cycle.

Occasionally,
(1) the world got harder rather than the model getting worse: the absolute error rate is too high while the skill didn't change. We still spend the money and initiate a self-improvement cycle — a harder world absolutely triggers an improvement, because the twin must adapt to the world as it now is.
(2) or if the model has drifted and the headroom is real, we need to spend money by firing when a skill decays while the absolute error still looks fine.
(1) and (2) should not be the same trigger.

**D10 — Does the emergence gate block promotion?**
*Recommend advisory first, blocking once it has enough history to be trusted.* A blocking
gate with a high false-positive rate will be switched off, and then it is worse than
advisory.
→ *Decided before Phase F.*

Background:
The gate (E5 in docs/OMNITRACK_VISION.md) - once the twin consists of several modeled actors instead of one, previously checked per-actor contracts stop being sufficient: each actor can pass its own exam while the combination can be oscillating, deadlocking, or cascading. E5 is a second verification level — a system-level backtest over a multi-actor scenario, run every N cycles rather than every cycle. Structurally it's the same fast (gauntlet)/slow (canary) split that already exists, but one level higher - a system-level gate.

The open question is what its verdict does:
Blocking — it behaves like every gate in sis/gauntlet.py today: a bad verdict rejects the candidate, and no PR is opened.
Advisory — it runs, records its verdict in the episodic store, and surfaces it to the human reviewing the PR, but a bad verdict doesn't stop the cycle by itself.

My current decision is to implement E5 as an advisory gate.

Why this isn't the obvious "of course it blocks"
Every other gate in the system has an oracle it can point at. Differential correctness has the reference implementation; the invariant gate has domain laws a human wrote; the backtest gate has recorded reality. E5 has none of that — and the vision document states plainly: it can detect that a system-level backtest degraded, but it cannot attribute the degradation to an actor. Credit assignment across interacting stochastic models is an open research problem, not a task someone deferred.

So E5's verdict is inherently noisy in a way mypy --strict is not. Combine that with the sparse-ground-truth problem — few historical episodes, weak statistical evidence — and you get a gate that will sometimes fail a genuinely good candidate for reasons no one can localize.

That's the actual argument in the D10 text: a blocking gate with a high false-positive rate doesn't stay on. It fails good work, no one can explain why, and someone sets SIS_...=0 — at which point you have no signal at all. An advisory gate that everyone reads is strictly more information than a blocking gate that's been switched off. The failure mode of over-strictness here isn't "too safe," it's "silently disabled."

What "enough history to be trusted" means concretely
It's measurable from data the system already writes. The episodic store records every rejected diff and the gate that caught it. Run E5 advisory for a while, and you can ask: of the candidates E5 flagged, how many did a human then merge anyway and observe no system-level problem? That's the false-positive rate. Flip it to blocking when that number is low enough to live with — an empirical threshold, not a judgment call made in advance.

Note the safety asymmetry that makes advisory-first affordable: the human merge is still mandatory (§7, "The human merge"). An advisory E5 isn't "no gate" — it's a gate whose enforcement is a human reading its verdict on the PR. Nothing promotes itself either way.

Two operational notes: the false-positive measurement only accrues if humans sometimes *do* merge flagged candidates — an advisory verdict treated as de-facto blocking starves its own calibration (the mirror number, candidates E5 passed that later degraded the system backtest, lands in the same store, and the flip should weigh both); and the advisory→blocking flip is a human configuration change, never the loop's — E5's code and its mode are guardrail-tier like every other gate.

**D11 — How is the budget split across N actors?**
Global cap with per-actor shares, or per-actor caps? *Recommend a global cap with soft
per-actor shares* so one actor's productive streak isn't starved by an idle sibling, while
the hard ceiling stays global.
→ *Decided ahead of Phase D.*

Recommendation sounds correct:
- The total amount of money to be spent on the system must be capped globally.
- The money spent on each actor should be allocated based on their contribution, impact and error rate.

→ *First version built (OMNI-358, `sis/budget_share.py`): shares are equal unless a human
declares others, and bind only while a sibling also has work. Shares that follow
contribution, impact and error rate wait for history from two actors.*

**D12 — Who writes real traces into the exam?**
The held-out splits and scenario library live in POLICY-FORBIDDEN `specs/` (§5, rule 1),
but the traces are produced at runtime by the system itself, and D5's rotation implies
ongoing writes. The loop must not write its own exam; a human reviewing every trace does
not scale past the toy domain. *Recommend a one-way ingestion pipeline outside the loop's
authority:* traces land in an append-only staging partition of the episodic store, and
promotion into `specs/` is a batched, human-approved operation — the same
`RequiresHumanApproval` shape the adapters already use for destructive actions. The loop
never holds write access to `specs/` at any point.
→ *Decided with Phase A (capture format); enforce from Phase C (first holdout).*

The loop could propose its exam and a human can review/change/approve/reject it.

---

## 7. What does not change

Worth stating explicitly, because the temptation to relax these grows with domain
complexity:

- **Policy tiers.** Guardrails FORBIDDEN with no override; `specs/` FORBIDDEN; only the
  designated target is SOFT. Modelled-actor implementations are new SOFT targets; sensors,
  invariants, and held-out data are not. The simulator has **two copies** (D7): the
  working copy is a SOFT target the loop may improve; the pinned exam copy that
  generates gauntlet inputs stays FORBIDDEN and changes only through the
  human-approved promote path.
- **The sandbox.** Generated reaction models are untrusted code. Sampled runs, invariants,
  and backtests execute inside the sandbox, never the main process.
- **The human merge.** Promotion still follows an *observed* merge. Nothing in this document
  gives the loop a path to promote its own work.
- **The brakes.** Global spend cap, cost-per-accepted-improvement SLO, circuit breaker —
  plus the new holdout budget from D5.

---

## 8. Where this is hard

- **Sparse ground truth.** Institutional reactions are rare events. Calibration over a
  handful of historical episodes is weak evidence, and no gate can manufacture more data.
  Expect long acceptance windows and resist tightening margins to compensate.
- **The simulator is a model too.** D7 contains it; it does not solve it. A confidently
  wrong simulator produces a confidently wrong twin that passes every gate.
- **Emergence has no oracle.** E5 can detect that a system-level backtest degraded. It
  cannot attribute the degradation to an actor. Credit assignment across interacting
  stochastic models is an open problem, not a deferred task.
- **Verification cost scales with N actors × N samples.** Distributional gates need many
  runs; per-actor parallelism multiplies that. The gauntlet's cost stops being negligible
  and becomes something the budget gate must reason about.

---

## 9. Relationship to existing work

- [`CLASS2_CONTRACT.md`](CLASS2_CONTRACT.md) — the feature contract this extends. E2 is
  *not* a Class 3: it adds a determinism axis that crosses both existing classes, leaving
  every deterministic contract untouched.
- [`SERVE_CANARY.md`](SERVE_CANARY.md) — the online gate. Reused unchanged for stateless
  targets; E3/D2 decides whether it is reused unchanged for stateful ones too.
- [`ACTORS.md`](../ACTORS.md) — the org that builds omnitrack. Unchanged. The modelled
  actors of the twin are a *different* population from the engineering roles, and the two
  should never be conflated in code or naming.
- `docs/KNOWN_ISSUES.md` — defects. This document is not a defect list; planned work lands
  in Jira.

**Already delivered via the Class-2 epic** (folded in 2026-08-09, shipped by 2026-08-11).
Rather than wait for a Phase-A epic, the parts of this plan that the Class-2 epic
([OMNI-3](https://olafzumpe.atlassian.net/browse/OMNI-3)) could absorb were folded into
it. That paid off: the groundwork for Phases A and B exists as a side effect of finishing
Class 2, so Phase A starts from the `Sensor` port rather than from scratch.

| Ticket | Status | Relationship to this document |
|---|---|---|
| [OMNI-19](https://olafzumpe.atlassian.net/browse/OMNI-19) — `BacktestGate` | ✅ Done | Re-scoped and raised to Highest. Carries `split` (D5) and the pluggable `compare` comparator (E2). Was scheduled last on the theory that backtests need history; that is backwards here, where comparing against recorded reality *is* Phases A/B. |
| [OMNI-23](https://olafzumpe.atlassian.net/browse/OMNI-23) — `Clock` + event time | ✅ Done | D6, pulled forward: a fixture recorded without event time cannot be replayed, and the window to re-record may be gone. Landed as `sis/clock.py` before any fixture — the one piece of E1 that already exists. |
| [OMNI-17](https://olafzumpe.atlassian.net/browse/OMNI-17) — `FeatureContract` | ✅ Done | Declares `determinism`, defaulting to deterministic, and requires a seeded entry point when stochastic. |
| [OMNI-18](https://olafzumpe.atlassian.net/browse/OMNI-18) — `InvariantGate` | ✅ Done | Seeds generation explicitly and records the seed in the reject reason, so E2's gates inherit reproducibility. |
| [OMNI-21](https://olafzumpe.atlassian.net/browse/OMNI-21) — contract-author actor | ✅ Done | Owns the *only* write path into `specs/`, built as a general human-approved ingestion mechanism so D12's trace pipeline reuses it. [OMNI-26](https://olafzumpe.atlassian.net/browse/OMNI-26) added worked-example transcription and the discrimination check. |
| [OMNI-25](https://olafzumpe.atlassian.net/browse/OMNI-25) — D0 | ✅ Done | Decided 2026-08-14: regional air traffic. Revised 2026-09-24: the California gasoline market first, Iowa's spirits supply chain second (§6, D0). |
| [OMNI-24](https://olafzumpe.atlassian.net/browse/OMNI-24) — `SloGate` · [OMNI-20](https://olafzumpe.atlassian.net/browse/OMNI-20) — `ToolchainAdapter` | ✅ Done (OMNI-24, 2026-09-25) / ⬜ parked (OMNI-20) | Split out and parked respectively; OMNI-24 later shipped as a latency-only budget gate. Neither is on this document's path. Detached from OMNI-3 on 2026-08-27 so the completed epic could close; they stand alone in the backlog. |
| [OMNI-3](https://olafzumpe.atlassian.net/browse/OMNI-3) — the Class-2 epic | ✅ Done | Closed 2026-08-27. |

**Phase A is filed:
[OMNI-30](https://olafzumpe.atlassian.net/browse/OMNI-30)** (2026-08-27, re-scoped to
the California gasoline market 2026-09-24) — the `Sensor` port, the sanitisation
boundary, an EIA `RealSensor`, the `SimSensor`, the first recorded fixture (California,
autumn 2022), and prediction error computed but not acted on. It also carries the one
OMNI-25 acceptance criterion that was never completed: checking the `Clock` shape against
the domain's actual data cadence before a fixture is recorded — now a merge of weekly
series with different anchor days, plus monthly and five-minute ones. The second
application, Iowa's spirits supply chain, is filed as
[OMNI-39](https://olafzumpe.atlassian.net/browse/OMNI-39).

**The first gated contract is a price forecaster, `ca_price_wholesale`**
([OMNI-163](https://olafzumpe.atlassian.net/browse/OMNI-163)). It was first planned as a
PADD 5 inventory balance (2026-10-13 and 2026-10-15), on the argument that a price
forecaster cannot pass a tolerance backtest: persistence would fail its own exam in the
jump week of autumn 2022. It was re-scoped to price on 2026-10-30 because a skill check
answers that objection. A per-week tolerance cannot separate a good forecast from
persistence, since both miss the jump week alike; `BacktestSkill` asks the question that
does: is the candidate's mean absolute error over the held-out weeks far enough below
persistence's, run on the same weeks in the trusted harness? Since OMNI-216 a paired
interval must confirm it, and a tail budget replaces the per-week tolerance.
That judges what the twin is for, forecasting, on the series the project already
records. The LA spot price it reads as input is licensed, so its fixture is private
([SENSOR_RUNBOOK.md](SENSOR_RUNBOOK.md)). The sensor itself stays outside the loop's
reach (§7: sensors are not SOFT targets); the twin is the target. A retrain must also
beat the merged twin it replaces (OMNI-237).
