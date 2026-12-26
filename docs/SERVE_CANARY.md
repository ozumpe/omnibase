# Ray Serve canary

**Status: experimental, frozen until omnitrack Phase E** (OMNI-209, decided
2026-12-26). Nothing uses it yet: omnitrack contracts are Class 2 and answer
once a week. The code stays and its tests keep running in CI, but it gets no new
features, and its open bugs wait under the Jira label `parked`; a red test is
still fixed. Phase E (E3 in [`OMNITRACK_VISION.md`](OMNITRACK_VISION.md)), which
swaps a running model that keeps its state, picks it up again.

The online half of the gauntlet: a candidate that passed every offline gate is
served beside the merged version and judged on live requests before a human
merges it. Opt-in (`main.py --canary serve`, `SIS_CANARY=serve`). Ticket:
[OMNI-2](https://olafzumpe.atlassian.net/browse/OMNI-2). Read
[`CLASS2_CONTRACT.md`](CLASS2_CONTRACT.md) first: the canary reuses its contract.
History is in `CHANGELOG.md` and the tickets, not here.

**Limits today.**
- Only the two Class-1 optimisation contracts (`sort`, `sum_of_divisors`).
  `--canary serve` is refused for a Class-2 contract.
- Refused with any non-stub proposer until a human lifts it (OMNI-49, M19).
- Dispatch is always `SHADOW` (below): Class-1 contracts carry no invariants,
  so a weighted split would have no live correctness check at all.
- Stateless targets only. A stateful one (an LRU cache, a rate limiter) needs a
  state hand-off design first.

## Why a canary needs the contract

A canary must decide whether a candidate is correct and whether it is better,
using live inputs that have no stored expected output. That is the problem the
contract already solves offline: invariants instead of a reference, a
performance rule instead of a fixed benchmark. So **the contract is checked
twice**: offline by the gauntlet on generated and fixture inputs, online by the
canary on live request/response pairs, with the same predicates. A canary
without it either has no correctness check (and promotes a fast, wrong
candidate) or reinvents one.

Keep both halves. The gauntlet is the cheap pre-filter that stops gross
breakage before any real request. The canary sees what a quiet sandbox cannot:
real concurrency and queueing. Measured on the sort: the merge-sort candidate
was about 5x faster offline (0.88 ms to 0.17 ms a call) but only about 30%
faster at p95 under 8-way concurrent load, because CPU-bound Python serialises
on the GIL.

## How it works

**Serving (`sis/serving.py`).** Blue (the merged target) and green (the
candidate) are separate Ray Serve applications. `CanaryRouter` sits in front:
Ray Serve has no weighted split, so the router is the split and the only place
that sees both versions answer, which is where a paired sample can be
recorded. It is pinned to one replica for that reason. Green is deployed as its
own application and attached to the router, so deploying, ramping and rolling
back a canary never restarts blue (`test_deploying_a_canary_does_not_restart_blue`).
Each response carries its version and slot, and a failing request returns an
error response instead of killing the replica.

**Blue is what is merged** (OMNI-58, M22): `ServeCloud.serve_blue()` reads the
target through `VersionControl.live_target_source`, and the local `runtime/*.py`
only when nothing is merged, the same rule as the offline baseline (H1).

**A replica never runs its candidate** (OMNI-48, H3). A Serve replica is an
ordinary Ray worker with access to the control plane, so scrubbing its
environment is no boundary. `TargetDeployment` starts a sandbox worker
(`sis/sandbox_worker.py`) for the source it serves and forwards each request
over stdio, in the sandbox the driver configured.

**The adapter (`sis/serve_cloud.py`).** `ServeCloud` implements the `Cloud`
port for real: `deploy_canary`, `shift_traffic`, `live_metrics`, `promote`,
`rollback`. `InMemoryCloud` implements the same methods in memory (windowed
percentiles from `sis/metrics.py`) for tests; `RealCloud` raises
`NotImplementedError` rather than report a canary that measured nothing. Both
have `isinstance(x, Cloud)` conformance tests. `live_window()` sits beside
`live_metrics()`: the breach trigger wants a summary, the verdict wants the
latency arrays.

**Traffic (`sis/loadgen.py`).** Nothing external calls the target, so
`DevOps._canary_live()` drives a bounded burst itself (`LIVE_CANARY_REQUESTS`
in `sis/roles.py`) through the router. Inputs come from the contract's oracle
(`random_input`), the same distribution the differential gate draws from.
`python -m sis.loadgen` and `python -m sis.serve_cloud` run it by hand
(`docs/RUNBOOK.md`).

**The flow (`DevOps.canary(canary_backend="serve")`).** Deploy green, collect a
window, `evaluate_canary()`. A failure rolls green back and files a bug. A pass
leaves the cycle `verified_awaiting_human_merge`. `org.cycle_outcome` folds the
live verdict into the cycle's result, and the reasons use their own gate names
(`canary_evidence`, `canary_invariant`, `canary_disagreement`,
`canary_regression`), so analytics can tell which side rejected. The PR's
contract is kept on `SelfModel` (`set_pr_contract`, `contract_for_pr`).
`DevOps` keeps one `ServeCloud` per contract and bypasses `Workspace.cloud` only
on this path, so `python main.py` still starts no Ray Serve.

## The verdict (`sis/canary.py`)

`evaluate_canary()` is pure: no Ray, Serve, network or clock. It takes bound
invariants (`BoundInvariant`: the trusted, resolved form), the live samples and
both latency arrays, and fails closed (a predicate that raises counts as a
violation). All applicable gates must pass:

0. **Evidence floor:** enough samples on each side (`min_samples`).
1. **Error rate (hard, OMNI-50, M21):** green's share of failed calls is no
   higher than blue's. A request green failed and blue answered is also a
   sample, so it reaches the agreement gate instead of being dropped.
2. **Invariants (hard):** no violation over the window.
3. **Response agreement (hard, `SHADOW` only):** blue and green answered each
   sampled request identically. Only sound for targets with one correct
   answer, which is why the mode belongs to the target.
4. **Performance:** under `SHADOW`, paired (OMNI-50, M20). Total cost
   `sum(green)/sum(blue)` with a 90% paired-bootstrap interval
   (`gauntlet.benchmark_decision`), against `max_latency_ratio ×
   (1 + latency_tolerance)` (default 1.0 × 1.10). Pass if the upper bound is
   within it, fail if the point estimate is over it, else the neutral
   `inconclusive` (green retired, no bug, no breaker count). Failed calls are
   left out of the pairs. Under `SPLIT` the percentile rule applies: p95 within
   the ratio, p99 with a `p99_noise_tolerance` allowance.

A window of N can only resolve tail events more frequent than 1/N: at 100
samples one slow request is a p100 event, invisible at p99.

**Modes.** `SHADOW` sends each sampled request to both versions and returns
blue's answer: a paired comparison on the same request at the same moment, plus
the agreement check, at double compute. `SPLIT` routes each request to one
version; the agreement gate is skipped and `LiveSample.baseline_response` is
`None`.
Every call to green is bounded by the router's own `green_timeout_s`
(`DEFAULT_GREEN_TIMEOUT_S` in `sis/serving.py`): a green call that outlives it
counts as a green error, so a slow or hung candidate never holds a client
longer than that. Green's replica gets the same bound (`invoke_within`) and
kills its sandbox worker at it, so a hung call does not keep the worker, or
the green calls queued behind it, until the worker's own timeout (OMNI-284).
The bound must be positive and finite. Blue's calls have no router bound; the
client's own timeout applies.

## The loop around it (`sis/loop.py`)

- **Trigger:** `breach_trigger` reads `live_metrics` and fires on a sustained
  p99 breach only, never a single spike (`window_in_breach`, `serve_breach`:
  pure, with a sample floor). The streak resets on a healthy tick and after
  firing, so a long outage starts one cycle per window.
- **One canary in flight:** a cycle's own canary traffic feeds the window the
  trigger reads, so `serve(one_canary_in_flight=True)` (default) holds the next
  cycle while green is occupied (`canary_in_flight`).
- **Promotion follows an observed merge** (OMNI-15): on each held tick the loop
  reads the pending PR back (`DevOps.observe_merge`); merged, it promotes and
  frees green; closed unmerged, it releases the hold. `merge_pr()` raises in
  every adapter; `Workspace.merge_feature_pr`, its one merge-shaped method, acts
  only when the host sets `policy.feature_promotion: ai`, and only into
  `develop` (`test_no_role_can_reach_a_merge_at_all`). Polling, not a
  webhook: the loop already ticks, and a webhook needs an inbound endpoint.
  Blue then serves what was merged, read back from the base branch, not the
  source the canary was deployed with. When the two differ (the PR changed
  after its canary started), the promotion reports `not_canaried`, records and
  emits `promoted_not_canaried`, and prints a warning
  (`serve_cloud.promotion_source`). When GitHub cannot read the merged file
  back (a 404: deleted, or not visible yet), the canaried source is served as
  before, but the promotion reports `unverified`, records and emits
  `promoted_unverified`, and prints a warning (`serve_cloud.unread_merge`);
  the in-memory adapter keeps no merged state, so its `""` stays quiet.
- **A PR goes back to the backend it was canaried on.** DevOps remembers that
  per PR in memory only, so a release that names no PR, or a call on a PR a
  restarted DevOps never canaried, takes the legacy path. When a Serve canary
  may hold it (one is up in this DevOps, or `canary.backend` is `serve`), that
  is reported, not silent: a `fallback` reason in the result (a release's
  too, OMNI-284), a
  `canary_route_fallback` self-model record and event, and
  a `[sis] WARNING` line (`roles.canary_route`). Check Serve by hand then.

## Not covered here

An internal Ray actor that is never served (called only by handle) needs
`DESIGN.md` §4's other mechanism: shadow-run, then swap the named-actor handle.
It has no design yet; `evaluate_canary()` is the reusable part.

## Open problems

- **Sampling rate** for live invariant checks under real volume (today every
  response is checked).
- **Window sizing:** a sample-count floor plus a minimum duration, rather than
  a pure time window.
- **State hand-off** on swap, for stateful targets.
- **Cost** of running Serve and a load generator continuously is not in the
  CEO's budget model.
