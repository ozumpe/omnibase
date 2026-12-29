# AWS run (OMNI-29) — one node, a few supervised cycles

The full loop — real Claude proposer, real Confluence/Jira/GitHub adapters,
kernel-enforced docker sandbox — on one EC2 instance, for a few cycles a human
starts, watches and stops. It proves that the engine's `SIS_ENV=aws` path, the
docker sandbox and the real adapters hold up off the laptop, and it produces an
episodic log worth keeping. Ticket:
[OMNI-29](https://olafzumpe.atlassian.net/browse/OMNI-29).

**This is not RUNBOOK Level 4.** Level 4 is the *autonomous* server: real
monitor trigger, error-driven cycles, unattended operation. This run is the
opposite on purpose: no systemd unit, no autostart, no autoscaling.

This document has four parts:

1. [Run day](#run-day): the steps, in order. Start here. A run can also be
   started and stopped by a scheduled task: [Scheduled runs](#scheduled-runs-omni-168-omni-169).
2. [Troubleshooting](#troubleshooting): everything that has gone wrong before.
3. [How the box is built](#how-the-box-is-built): why each piece is the way it is.
4. [History](#history): where the run-by-run history went.

## At a glance

| | |
|---|---|
| Code | release tag **`v0.12.0`** (`var.repo_ref`), never a branch — see [Which code runs](#which-code-runs) |
| Box | one `m7i.xlarge`, `us-east-1`, **no inbound ports**; shell via SSM only |
| Contract | Class 1, one with room left: `sort` and `sum_of_divisors` have both converged, so re-seed a naive one on `ozumpe/testrun`'s `develop` first ([Before every run](#before-every-run-a-target-with-room-left)). Or Class 2: `roman` (built from its spec, no re-seed), `ca_price_wholesale`, or its Phase C sibling `ca_price_wholesale_dist`, judged on the same private episodes (they must be in the artifacts bucket) |
| Where artifacts land | Jira `TES`, GitHub `ozumpe/testrun` (PRs against `develop`) |
| Spend brakes | `SIS_BUDGET_USD=2.50` in the loop; an AWS Budget alarm (default $25/month) on the account |
| Cost | about $0.20 an hour while the instance runs |
| Runs | weekly, by a scheduled task ([Scheduled runs](#scheduled-runs-omni-168-omni-169)); results under `runs/` in the artifacts bucket |

---

## Run day

Each step says where it runs: **laptop** (the repo root on your machine) or
**box** (an SSM session on the instance, as `ubuntu`).

### Before the first run (one time)

Already done if you have run this before; skip to
[Before every run](#before-every-run-a-target-with-room-left).

1. **Credentials** (laptop), three of them:
   - Atlassian API token (id.atlassian.com → Security → API tokens) →
     `atlassian.api_token` in `secrets.local.yml`.
   - GitHub fine-grained PAT for `ozumpe/testrun` only, with **Contents** and
     **Pull requests** read/write → `github.token` in `secrets.local.yml`.
   - An Anthropic API key → `export ANTHROPIC_API_KEY=...` in the shell you use
     for [step 2](#2-upload-the-secret-laptop). An `ant auth login` profile
     won't do: the box needs a key.

   `secrets.local.yml` must route to the scratch tenant (`TES`,
   `ozumpe/testrun`, and a scratch Confluence space for `spec_space`,
   `proposal_space` and `charter_space`), never `OMNI`, `ozumpe/omnibase` or
   the `SD` docs space; the upload helper refuses otherwise. The space keys
   default to `SD`, so set them.
2. **Prove them, read-only** (laptop). Every line should be ✓:
   ```bash
   SIS_ADAPTERS=real poetry run python scripts/check_connections.py --deep
   ```
   With `SIS_PROPOSER=claude` and `ANTHROPIC_API_KEY` exported, its `LLM` line
   checks the key and model as well, at no cost (OMNI-82); otherwise it is
   skipped.
3. **Install the SSM plugin** (laptop), which `aws ssm start-session` needs:
   ```bash
   brew install --cask session-manager-plugin
   ```
4. **Set the alert address** (laptop). The file is gitignored:
   ```bash
   echo 'alert_email = "you@example.com"' > infra/aws/terraform.tfvars
   ```

### Before every run: a target with room left

**Once**, prepare `ozumpe/testrun` for staged delivery (done):

- a `develop` branch, created from `main`;
- `github.default_base: develop` in `secrets.local.yml`, so the loop forks
  features from `develop` and opens their PRs against it.

**Every run.** A target that has converged stops the loop after
`loop.converged_after` (default 3) attempts, and merging a run's PR is what
converges it: after run #5, `develop` holds the optimised `sort` and
`sum_of_divisors`. Put the naive baselines back, from this repo's own
`runtime/` (they are the committed baselines), with no loop PR open:

```bash
git clone git@github.com:ozumpe/testrun.git ../testrun     # first time only
cd ../testrun && git switch develop && git pull
cp ../omnibase/runtime/target.py runtime/target.py            # naive sum_of_divisors
cp ../omnibase/runtime/sort_target.py runtime/sort_target.py  # naive sort
git commit -am "Re-seed the naive targets" && git push origin develop
```

Then run the contract you re-seeded (`--contract sum_of_divisors` or
`--contract sort`) in [step 5c](#5-the-run-itself-box).

**Or build a feature** (Class 2, OMNI-147):
`--contract roman` writes `runtime/roman.py` from its spec and needs no
re-seed, only that `develop` has no `runtime/roman.py` yet and no loop PR is
open:

```bash
gh api "repos/ozumpe/testrun/contents/runtime/roman.py?ref=develop"   # expect 404
gh pr list --repo ozumpe/testrun --state open                        # expect none
```

Once its PR is merged, the next cycles find it built and the loop stops by
itself. Leave `canary.backend` unset: the Serve canary is refused for a
feature. Its command and what to expect are in
[step 5c](#5-the-run-itself-box).

### 0. Rehearse, if the box changed (laptop, optional)

If you have changed `scripts/aws_bootstrap.sh`, `Dockerfile.gauntlet` or
`sis/gauntlet.py` since the last rehearsal, run the whole box locally first.
It needs Docker only, no AWS, and takes about five minutes (a cold Docker
volume adds a few more):

```bash
scripts/rehearse_aws_run.sh
```

It must end with `PASS`.

### 1. Stand up the box (laptop)

The release tag in `var.repo_ref` must already exist on GitHub, because
`user_data` clones it. A box applied before its tag exists is stuck; see
[Troubleshooting](#troubleshooting).

```bash
tofu -chdir=infra/aws init      # first time on this machine only
tofu -chdir=infra/aws apply     # ~1 min; the box then bootstraps for ~10 min
```

After an earlier `tofu destroy`, `apply` reports **12 to add**. The artifacts
bucket is not among them, because it survives the destroy and stays in the
local state. If `init` times out or `apply` wants to create the bucket, see
[Troubleshooting](#troubleshooting).

**Moving a running box to a new release** is the same `apply`, run from a
checkout where `var.repo_ref` names the new tag. It **replaces the instance**:
everything under `runtime/` goes with the old box, so make sure it has synced
first ([step 5d](#5-the-run-itself-box)). The secret and the pager subscription
stay, so steps 2 and 3 are not needed again. The new box re-reads from GitHub
which of the loop's PRs are still open, and waits for them (OMNI-136).

### 2. Upload the secret (laptop)

Builds the secret from `secrets.local.yml` + `$ANTHROPIC_API_KEY` and uploads
it directly. No plaintext JSON file is written, and nothing is printed but the
routing and ✓/✗. The key comes from `$ANTHROPIC_API_KEY`, or, when that is
unset, from an `anthropic: {api_key: ...}` block in `secrets.local.yml`; the
helper names the source and the key's last four characters (compare them with
the Anthropic console), warns when the two differ, and asks Anthropic whether
it accepts the key before uploading (free, `GET /v1/models`; `--skip-key-check`
to upload anyway). A stale key exported in the shell used to be uploaded
silently. Run it without `--upload` first to see what it would send:

```bash
poetry run python scripts/aws_secret.py
poetry run python scripts/aws_secret.py --upload
```

Gemini and OpenAI keys go the same way (OMNI-293): `$GEMINI_API_KEY` /
`$OPENAI_API_KEY` or a `gemini:` / `openai:` block, each checked with its
provider. Every key found is uploaded; `--provider gemini` (repeatable) names
the ones the run uses, which must be there. The scheduled run picks them with
`--proposer-provider`, `--proposer-model`, `--reviewer-provider` and
`--reviewer-model` and ends before any spend if the secret lacks one.

Upload again after every `tofu destroy`: the destroy deletes the secret, and
`apply` recreates it empty.

### 3. Confirm the pager (laptop) — don't click the link

`apply` subscribes `alert_email` to the alerts topic, and AWS mails a
confirmation link. Until a subscription is confirmed, SNS accepts every
publish and delivers nothing, so a breaker trip, a spend-cap hit or a broken
sandbox would page nobody.

**Don't click the link** — confirm from the terminal instead, with
unsubscribing locked behind AWS authentication. Clicking it on 2026-09-27 was
followed each time by an unsubscribe: SNS's confirmation page carries an
unsubscribe link that works without a login, and something followed it.

1. Find the "AWS Notification - Subscription Confirmation" email (check spam
   too). Right-click **Confirm subscription**, choose "Copy link address", and
   copy nothing else afterwards.
2. Confirm (macOS: `pbpaste` reads the clipboard):
   ```bash
   aws sns confirm-subscription --region us-east-1 \
     --topic-arn "$(tofu -chdir=infra/aws output -raw alerts_topic_arn)" \
     --authenticate-on-unsubscribe true \
     --token "$(pbpaste | python3 -c 'import sys,urllib.parse as u; q=u.parse_qs(u.urlparse(sys.stdin.read().strip()).query); q=q if "Token" in q else u.parse_qs(u.urlparse(q["q"][0]).query); print(q["Token"][0])')"
   ```
   It prints a `SubscriptionArn`.
3. Check the topic has one confirmed subscription. The output should be `1	0`:
   ```bash
   aws sns get-topic-attributes --region us-east-1 \
     --topic-arn "$(tofu -chdir=infra/aws output -raw alerts_topic_arn)" \
     --query 'Attributes.[SubscriptionsConfirmed,SubscriptionsPending]' --output text
   ```

No email, a `KeyError`, or an accidental unsubscribe: see
[Troubleshooting](#troubleshooting).

### 4. Open a session (laptop → box)

```bash
eval "$(tofu -chdir=infra/aws output -raw ssm_session)"
```

Then, as the **first command of every session**:

```bash
sudo -iu ubuntu
```

A session lands as `ssm-user`, which has no checkout, no Poetry and no docker
group ([why](#access-no-inbound-ports-at-all)). Wait until the bootstrap has
finished — the log ends with `sis bootstrap complete`:

```bash
tail -f /var/log/sis-bootstrap.log
```

### 5. The run itself (box)

All of it as `ubuntu`, in `~/omnibase`, in one shell, **and that shell lives in
tmux** (OMNI-139; see the note below):

```bash
tmux new-session -A -s sis
```

An SSM session ends when the laptop sleeps, the network drops, or it sits idle
(20 minutes by default), and it takes its shell, and whatever runs in that
shell's foreground, with it. tmux keeps the shell on the box instead.

- **Detach** with Ctrl-b, then d. The loop keeps running.
- **Reattach**, from a new session ([step 4](#4-open-a-session-laptop--box)),
  after `sudo -iu ubuntu`, with the same command. `-A` attaches to `sis` if it
  exists and starts it if not, so there is only ever one.
- **Scroll back** with Ctrl-b, then `[` (arrow keys), and leave with `q`. While
  a pane is scrolled back, tmux takes Ctrl-C for itself, and it stays scrolled
  back across a detach: press `q` before you press Ctrl-C to stop the loop.

What this does not survive: the instance stopping or rebooting, and possibly
the SSM agent restarting itself (unverified). If the loop is gone, start it
again. A feature in progress is carried on from its branch (OMNI-135), and
the loop's records are in S3 up to its last sync ([step 5d](#5-the-run-itself-box)).

**a. Set the environment.** Export everything **before** the first
`poetry run`: the role actors are detached Ray processes that snapshot the
environment when they are created, so an export after `bootstrap()` is
invisible to them.

```bash
cd ~/omnibase
export SIS_ENV=aws SIS_ADAPTERS=real SIS_AWS_SECRET_ID=sis/first-run/credentials
export SIS_SANDBOX=docker SIS_PROPOSER=claude
export SIS_BUDGET_USD=2.50
export ANTHROPIC_API_KEY=$(aws secretsmanager get-secret-value \
  --secret-id sis/first-run/credentials --query SecretString --output text \
  | jq -r .anthropic.api_key)
```

`SIS_NOTIFY_SNS_TOPIC_ARN`, `SIS_ARTIFACTS_BUCKET` (the loop's own copy of the
bucket, OMNI-140) and `ARTIFACTS_BUCKET` (for the commands below) are already
set in this login shell by `/etc/profile.d/sis-run.sh`, which `user_data`
writes.

A contract whose fixture is private (`ca_price_wholesale`, once its
`specs/ca_price_wholesale/private.json` is promoted, OMNI-163) needs its
episodes from the bucket first: a clone has only the index, and without the
files every cycle fails the backtest gate as a `harness:` fault (L62). Fetch
them, and check each against the index, before step 5b:

```bash
d=specs/ca_price_wholesale
aws s3 sync "s3://$ARTIFACTS_BUCKET/$d/private/" "$d/private/" --only-show-errors
(cd "$d" && jq -r '.episodes[] | "\(.fixture_sha256)  \(.fixture)",
  "\(.expect_sha256)  \(.expect)"' private.json | sha256sum --check --strict --quiet) \
  && echo "private fixtures OK"
```

A scheduled run does this itself, and ends before any spend if it fails
(OMNI-177). `ca_price_wholesale_dist` is judged on these same episodes, so its
run fetches `specs/ca_price_wholesale/private/` (OMNI-341).

The holdout budget (OMNI-207) counts judgements across runs from the episodic
logs, so fetch the earlier runs' logs too, or a fresh box counts from zero
(and judges again what earlier runs rejected, OMNI-189):

```bash
aws s3 sync "s3://$ARTIFACTS_BUCKET/runs/" runtime/history/ --exclude '*' \
  --include '*/episodic.jsonl' --only-show-errors
poetry run python -m sis.admin holdout
```

A scheduled run does this itself as well, and ends before any spend if it fails.

**b. Prove the wiring before spending anything.** The `Pager` line must show a
✓; it fails until [step 3](#3-confirm-the-pager-laptop--dont-click-the-link)
is done.

```bash
poetry run python main.py --show-config        # every value + which layer set it
poetry run python scripts/check_connections.py --deep
```

**c. Run the loop, and watch it.**

```bash
poetry run python -u main.py --contract sum_of_divisors --loop --loop-max-cycles 10 \
  2>&1 | tee -i -a runtime/loop.log
```

Or, to build the Class-2 feature:

```bash
poetry run python -u main.py --contract roman --brakes-breaker-threshold 5 \
  --loop --loop-max-cycles 10 2>&1 | tee -i -a runtime/loop.log
```

`--brakes-breaker-threshold 5` is the setting for the `roman` run. The reason is in "What to expect, Class 2" below: every rejected
attempt counts toward the circuit breaker, and at the default of 3, three
misses in a row would stop the run. `--show-config` in step 5b does not see
the flag; the loop's own startup applies it to the CEO.

`tee` keeps the console output on disk, where a new session can follow it
without attaching (`tail -f ~/omnibase/runtime/loop.log`), and where the
loop's syncs upload it. `-u` sends each line as it is
printed, because a pipe, unlike a terminal, is buffered. `-i` makes tee ignore
Ctrl-C, so that Ctrl-C stops the loop and tee still writes what the loop
prints on its way out.

What to expect, Class 1 (`sum_of_divisors`, `sort`):

- The first line says `[sis] contract: sum_of_divisors`.
- Each passing cycle commits a step to one feature branch
  (`[cycle] feature_step: step 1 committed to feature/tes-…`). No PR opens yet.
- After 3 steps (`loop.feature_max_steps`), or as soon as a step finds no
  further gain, **one** PR opens against `develop` on `ozumpe/testrun`, with
  every step in its description.
- The loop then **holds** until you merge or close that PR on GitHub. The next
  feature starts from `develop` afterwards. Take your time.
- It also holds while **any** PR from a `feature/` branch is open against
  `develop`, including one opened by an earlier process or box: it prints
  `[sis] HOLDING: PR <n> is open …` and waits for each in turn (OMNI-136).
- A feature's steps share one Confluence spec, one epic and one story in
  `TES`, however many cycles it takes (OMNI-135).
- A restart, or a new box, carries on a feature in progress from its branch:
  `[sis] carrying on feature/tes-… (2 step(s) committed) …` (OMNI-135).
- When the target has **converged** — `loop.converged_after` (default 3)
  attempts in a row find nothing to improve — the loop stops itself:
  `[loop] stopped …: <contract> has converged`, and a WARNING page. Nothing
  is broken and there is nothing to reset; choose another contract or target
  (OMNI-138).

What to expect, Class 2 (`roman`, OMNI-147):

- The first line says `[sis] contract: roman`. The prompt is built from the
  spec: the public API, the acceptance tests and the laws. There is no
  baseline to beat and no timing anywhere.
- An attempt that fails a gate is `[cycle] rolled_back: <gate>: <reason>`,
  for example `acceptance: acceptance tests failed` or
  `invariant: invariant violated in sandbox (seed=…): round_trip …`. No
  branch exists yet. The reason is noted on the feature, and the next
  attempt's prompt carries every earlier one.
- **Each rejected attempt is a counted failure**: it files a bug in `TES` and
  counts toward the circuit breaker. At the default
  `brakes.breaker_threshold` of 3, three rejections in a row trip it and page
  CRITICAL. Hence `--brakes-breaker-threshold 5` above: five in a row. A
  tripped breaker is cleared with `python -m sis.admin reset-breaker
  --reason "..."` (spend is not reset).
- The **first attempt that passes every gate** is committed, and its PR opens
  at once: `[cycle] verified_awaiting_human_merge: PR <n> awaits a human
  merge`. The PR is titled `Build roman: 1 step (TES-…)`, and its description
  lists the earlier attempts' reasons instead of a timing table. There are no
  further steps.
- The loop then **holds** until you merge or close the PR, as for Class 1.
- After the merge, the next cycles judge the merged `runtime/roman.py` again.
  Each is `[cycle] no_gain: built: already built: runtime/roman.py passes
  every gate`, with no LLM call, no spend, and no Confluence page or Jira
  issue (OMNI-149). After `loop.converged_after` (default 3) of them, the loop stops: `roman has converged`, with a WARNING page.
- A closed (declined) PR releases the hold; the next cycle builds again from
  scratch.

**d. The dataset keeps itself** (OMNI-140). The loop uploads
the episodic log, its state, the operator audit, the console log
(`runtime/loop.log`, from step c) and every prompt and answer
(`llm_calls.jsonl`, OMNI-346) to
`s3://<bucket>/runs/<start time>/` after every cycle
(`loop.artifact_sync_every`), and once more when it stops for any reason:
converged, breaker, `--loop-max-cycles`, nothing to do (`loop.stop_when_idle`), Ctrl-C, or a crash. It ends with
`[sis] artifacts synced to s3://… (episodic.jsonl, …, run.json)`. A killed
process or a replaced box loses at most the cycle in flight. A slow or failing
bucket prints `[sis] WARNING: artifacts not synced …` and the loop carries on.

A run's folder holds the box's files whole: the log, the audit,
`loop.log` and `llm_calls.jsonl` are appended to by every process on the box, and the spend in
`episodic_state.json` carries over by design. So a folder also holds every
earlier run's records, and read as one run it double-counts. Its `run.json`
(OMNI-144) says which part is this run's: `files.<name>.from_byte` is where
this run's part of each appended file starts, and it names the run's
`records`, `first_cycle_id`/`last_cycle_id`, `contracts`, `cost_usd`,
`code_version`, and the carried spend at its start (`spent_usd_at_start`) and
at the last sync (`spent_usd`). The run starts before its loop: the runner
marks it before the EIA capture, so the capture's scored weeks and log lines
are this run's too (OMNI-251), and `started_at` is that mark. This run's
records only:

```bash
run="s3://$ARTIFACTS_BUCKET/runs/<start time>"
aws s3 cp "$run/run.json" . && aws s3 cp "$run/episodic.jsonl" .
tail -c +$(( $(jq '.files["episodic.jsonl"].from_byte' run.json) + 1 )) episodic.jsonl
```

Folders from before the manifest have no `run.json`; slice those by
`cycle_id` against the previous folder.

By hand, for a single `main.py` run (only `--loop` syncs), into a folder of
its own:

```bash
aws s3 sync runtime/ "s3://$ARTIFACTS_BUCKET/runs/$(date +%Y%m%d-%H%M)/" \
  --exclude "*" --include "episodic*" --include "operator_audit*" \
  --include "loop*.log" --include "llm_calls*.jsonl"
```

After a `--loop` that was killed, sync into the loop's own folder, never a
new dated one: a second folder reads as a run that never happened. The loop
names it before its first cycle (`[sis] artifacts go to s3://…/runs/<start
time>/ …`), and the last such line in `runtime/loop.log` is the latest run's.
Its `run.json` stays as of the loop's last sync.

```bash
run="$(grep -o 's3://[^ ]*/runs/[0-9-]*/' runtime/loop.log | tail -n 1)"
aws s3 sync runtime/ "$run" \
  --exclude "*" --include "episodic*" --include "operator_audit*" \
  --include "loop*.log" --include "llm_calls*.jsonl"
```

**e. Capture the sensor, when a run calls for it** (OMNI-35). A scheduled run
captures into the bucket's canonical trace itself (OMNI-214,
`docs/SENSOR_RUNBOOK.md`); this is for a run by hand. Not part of the loop, and
independent of its cycles. The first capture downloads EIA's public
`PET.zip` (about 56 MB, no key) and backfills every declared series; it prints
what it received, appended and refused (exit 1 can still have appended, see
`docs/SENSOR_RUNBOOK.md`). Then copy the trace off the box, since the box
does not outlive the run:

```bash
poetry run python scripts/capture_sensor.py
aws s3 cp runtime/sensor_traces/eia.jsonl \
  "s3://$ARTIFACTS_BUCKET/traces/eia-$(date +%Y%m%d-%H%M).jsonl"
```

On the laptop, fetch it into `runtime/sensor_traces/eia.jsonl` and build the
fixture there ("Build a fixture" in `docs/SENSOR_RUNBOOK.md`). The
instance role writes only under `runs/`, `traces/`, `series/`, `discovery/` and
`fixtures/` (OMNI-246, OMNI-215), and deletes only under `discovery/staging/`;
it reads the whole bucket.

### 6. While it runs (box, a second session)

Open a second session ([step 4](#4-open-a-session-laptop--box)), become
`ubuntu`, and `cd ~/omnibase`.

**Pause, resume, reset the breaker:**

```bash
poetry run python -m sis.admin status
poetry run python -m sis.admin pause --reason "<why, for the audit log>"
poetry run python -m sis.admin resume --reason "<why>"
poetry run python -m sis.admin reset-breaker --reason "<why>"   # spend is NOT reset
```

Every change is appended to `runtime/operator_audit.jsonl`, which step 5d
syncs. `pause` idles the loop without exiting; to stop it outright, reattach
(`tmux new-session -A -s sis`), press `q` if the pane is scrolled back, then
Ctrl-C, and wait for `[loop] stopped` (the loop finishes the cycle in flight
first). Closing the tmux session or its pane also stops the loop, the same way.

**One loop at a time, and no `nohup`.** tmux already keeps the loop alive when
a session drops; `nohup` inside it only hides the loop from the stop above
(run #7). Before starting another run, check that nothing is left:

```bash
pgrep -af 'main.py'      # must print nothing
```

Two loops on one box would not share the spend cap (M28), so a second
`main.py` refuses to start (exit 3) and names the running one (OMNI-151).

**The operator console** stays bound to loopback on the box and is reached
over port forwarding:

```bash
# On the box, as ubuntu:
cd ~/omnibase && SIS_FRONTEND_AUTH=none poetry run python -m sis.frontend
```

```bash
# On the laptop, then browse http://localhost:8080 (not 127.0.0.1: Bokeh's
# websocket refuses that origin)
eval "$(tofu -chdir=infra/aws output -raw frontend_port_forward)"
```

`SIS_FRONTEND_AUTH=none` is required: the committed config refuses to start
the console without it ([why](#the-operator-console-and-its-auth)).

### 7. Finish (laptop)

Between runs, **stop** the instance, once the loop has finished or been
stopped: stopping ends the tmux session, and the loop with it. A stopped
instance costs only its disk (~$3/month), keeps `runtime/`, and restarts with
everything installed; start the loop again in a new tmux session
([step 5](#5-the-run-itself-box)). A new release needs a new box, not a
restart ([step 1](#1-stand-up-the-box-laptop)).

```bash
aws ec2 stop-instances --region us-east-1 \
  --instance-ids "$(tofu -chdir=infra/aws output -raw instance_id)"
```

When the experiment is over, tear it down. The box takes `runtime/` with it,
so check that the loop's last sync ran ([step 5d](#5-the-run-itself-box)). Any
PR the loop left open on `ozumpe/testrun` is waited for by the next box
(OMNI-136).

```bash
tofu -chdir=infra/aws destroy
```

`destroy` is expected to stop with `BucketNotEmpty` at the artifacts bucket:
everything else is gone, and the bucket keeps its logs unless you empty it
deliberately. It deletes the secret immediately, so re-upload it
([step 2](#2-upload-the-secret-laptop)) after the next `apply`.

### Scheduled runs (OMNI-168, OMNI-169)

A scheduled Claude task can do step 5 through AWS APIs only (no SSH, no SSM
plugin), on one of two kinds of box (`--box`):

- **`ephemeral`** (OMNI-169): the run has its own box launched
  ([how](#what-the-keys-can-do-omni-249)), and destroys it afterwards on every
  way out.
- **`stopped`** (the default, OMNI-168): a box that you built with step 1 and
  left **stopped**. The run starts it and stops it again.

```bash
python scripts/aws_scheduled_run.py run --contract roman --box ephemeral --breaker-threshold 5
python scripts/aws_scheduled_run.py run --contract roman --breaker-threshold 5     # a stopped box
python scripts/aws_scheduled_run.py run --contract sum_of_divisors --box ephemeral --dry-run
```

**Sensor discovery (`--discovery`, OMNI-321).** Off unless asked for. After
a clean loop exit only (code 0, no crash, interrupt or HOLDING), the runner
builds the worklist, then runs research, text signals and the scout on the
contract (docs/SENSOR_RUNBOOK.md), with whatever the run's spend cap has left.
Last it settles the previous sensor column and stages the next one for your
review (OMNI-349), which pages you; how to review, promote or decline it is in
[SENSOR_ADOPTION.md](SENSOR_ADOPTION.md#reviewing-a-change-the-aws-run-staged).
The staged column, its ledger and the held models are also fetched before the
loop, which judges a column that waits for a verdict (OMNI-367), and written back
right after it, however it ended. That cycle spends from the run's budget even
when no error budget was breached.
Their state lives in the bucket under `discovery/`, fetched before and written
back after, so a new box neither re-proposes a source, pays twice for a
document nor replaces a change you are reviewing. If that state can't be fetched, nothing runs; if it can't be written
back, the run pages. The log and spend state go up to the run's folder again
afterwards. A failing step is a log line, never the run's exit code. Research
also needs the Atlassian settings in the secret. A release without the modules
(any before OMNI-349) skips the step. Discovery gets `--discovery-minutes` (30) in all, each step
under `timeout` with what is left, and `--limit-minutes` must cover the loop
and that (the runner refuses less than 30 minutes for the loop). The box also
gets the Anthropic key for search, whatever the proposer. **Before the first
`--discovery` run, re-apply the base stack
on your Mac** (`tofu -chdir=infra/aws apply -var create_instance=false`) if its
last apply is older than v0.12.0: the box's role gains write access
to `discovery/*`. The release with OMNI-367 also lets it delete under
`discovery/staging/`, and nowhere else. Until that is applied, a run that drops
a staged column pages, because the column stays in the bucket.

**Re-draft an approved fixture (`--redraft ca_price_wholesale`, OMNI-215).** Off
unless asked for, ephemeral boxes only. Before the loop starts, the box drafts
the next rotation of the held-out weeks and an AWS document signs it. The run's
report says what came of it: `not-due` with the week that makes enough, a refusal
with its reason, or the command that takes the attestation into `specs/`. The run
goes on either way. The draft waits in the bucket under
`fixtures/<name>/<sha256 of its private.json>/`, and later boxes fetch the weeks
from there, so nothing is synced by hand.

Before the first one, once, on your Mac:

1. Apply the base stack from the release that has it, and attach the new runner
   policy ([both below](#setting-up-or-changing-the-documents-and-the-policy)).
   It adds a KMS key, about $1 a month.
2. Save the key's public half and merge it through a pull request. Until it is on
   develop, every attestation is refused:
   ```bash
   tofu -chdir=infra/aws output -raw fixture_signer_public_key > specs/fixture_signer.pem
   ```

What to do with an attestation:
[SENSOR_RUNBOOK.md](SENSOR_RUNBOOK.md#rotate-the-held-out-weeks-omni-225).

**Setting up ephemeral runs (once, laptop).** Split the stack in two: the base
stays yours, the box becomes the task's.

1. Add `create_instance = false` to `infra/aws/terraform.tfvars`, then run
   `tofu -chdir=infra/aws apply`. This builds the base (group, role, secret,
   bucket, pager, budget) without a box. If a box from step 1 still exists,
   this apply destroys it, so sync its `runtime/` first (step 5d).
2. Upload the secret (step 2) and confirm the pager subscription (step 3).
   Both now survive every scheduled run, because no run destroys the base.
3. Give the task's IAM user the policy `scripts/runner_policy.py` writes to
   `infra/aws/scheduled_runner_policy.local.json` (gitignored). The repository
   keeps only `infra/aws/scheduled_runner_policy.template.json`, with
   `${account_id}` where your account goes; the script fills it in from
   `--account-id` or from `aws.account_id` (quoted) in `secrets.local.yml`
   (OMNI-273). The scheduled run itself never reads either file. The box needs
   v0.12.0 or later. The commands are
   [below](#setting-up-or-changing-the-documents-and-the-policy).

#### What the keys can do (OMNI-249)

They hold no shell and can launch nothing themselves. The base stack has three
SSM documents (`infra/aws/run_documents.tf`), and the policy lets the keys start
those and no other:

| Document | What it does | What the caller picks |
|---|---|---|
| `sis-first-run-launch-box` | launches the box (`infra/aws/launch_box.py`), as the role `sis-first-run-launcher` | a release tag and the run id |
| `sis-first-run-box-step` | runs one step on the box, as root (`infra/aws/box_step.sh`): `boot`, `start`, `tail`, `interrupt` or `redraft` | the step, the run id, and for `start` and `redraft` flags such as `--contract=roman`, in a charset without shell characters |
| `sis-first-run-attest-fixture` | has the box re-draft an approved fixture and signs it (`infra/aws/attest_fixture.py`), as the role `sis-first-run-attester` | the fixture and the run id |

- **Why a launch document.** IAM has no condition on user data. Whoever may call
  `ec2:RunInstances` with the box's role can boot a machine whose user data
  sends the secret anywhere, so closing only the shell would not have been
  enough. The document's user data is fixed, except for the tag.
- **One box, one size.** IAM has no condition on the number of instances
  either, so the document asks for exactly one, refuses beside any box with the
  Name tag, looks again after the launch and terminates its own if there are
  two. The launcher role caps the rest: `m7i.xlarge`, one encrypted `gp3` disk
  of at most 40 GB, Canonical's or Amazon's images, the egress-only group. A
  different `instance_type` or `root_volume_gb` changes both on the next apply.
  (`ec2:Owner` is `amazon` as well as Canonical's id because Canonical's Ubuntu
  AMIs carry that alias; the first trial was denied without it, 2026-10-25.)
- **No older release.** The box runs the tag's own bootstrap as root, so the
  document refuses a tag older than `repo_ref` was when the base stack was
  applied. Going back further takes an apply with `-var repo_ref=<tag>`.
- **No older document.** A changed document is replaced, not updated: SSM would
  keep the old version, and IAM can't tie `ssm:SendCommand` to a version.
- **What a step does ships with the release.** The document runs the box's own
  `scripts/aws_scheduled_run.py box <step>`, so changing a step or adding a flag
  needs a release, not an apply. Changing `launch_box.py`, `box_step.sh` or the
  user data does need one.
- **What the keys can still do:** start runs, each bounded by the run's own
  limits (at most $10 of LLM spend); start and stop the tagged box; terminate
  a box a scheduled run built, never one you built; read the artifacts bucket,
  which includes the licensed private fixtures. They can't write to it.

A run whose keys can't see the first two documents is refused (exit 3): the base stack is
older than v0.12.0, or the user has another policy.

#### Setting up or changing the documents and the policy

On the machine that holds the base stack's state, with admin credentials, and
not just before a scheduled run:

1. Check out the release, then plan. Read the plan before applying it.
   ```bash
   git fetch --tags && git checkout <the release tag>
   tofu -chdir=infra/aws init
   tofu -chdir=infra/aws plan -var create_instance=false -out=base.tfplan
   tofu -chdir=infra/aws apply base.tfplan
   ```
2. Write the policy for your account and attach it to the runner's user. It must
   be the only policy there: any other one can give back what this one withholds.
   ```bash
   poetry run python scripts/runner_policy.py --account-id <account-id>
   aws iam create-policy --policy-name sis-scheduled-runner-documents \
     --policy-document file://infra/aws/scheduled_runner_policy.local.json
   aws iam attach-user-policy --user-name <the runner user> \
     --policy-arn arn:aws:iam::<account-id>:policy/sis-scheduled-runner-documents
   aws iam list-attached-user-policies --user-name <the runner user>
   aws iam list-user-policies --user-name <the runner user>
   ```
3. Make a watched run. It must end with `instance destroyed: yes`:
   ```bash
   python scripts/aws_scheduled_run.py run --contract ca_price_wholesale --box ephemeral
   ```

#### What a run does

An ephemeral run refuses to start if any instance already carries the Name tag: it never adopts a box it did not
build. Then it waits up to 40 minutes for the bootstrap's last line
(`sis bootstrap complete`), and a failed bootstrap ends the run before any
spend. `--repo-ref vX.Y.Z` picks the release the box clones; the launch
document takes no branch (to run one, build the box yourself, step 1).
A box that can't be destroyed in two tries, or a launch that can't be seen to
have ended (it goes on inside AWS for up to 5 minutes), is reported
as `instance destroyed: NO, take it down by hand`, and the script exits 1.

On either kind of box it waits for SSM, and starts step 5c's loop in a tmux
session `sis` with one step (`start`): the environment of step 5a, then
the private fixtures of a contract that has them, fetched and checked as in
step 5a (OMNI-177), then the earlier runs' episodic logs for the holdout
budget (OMNI-207), then this week's EIA capture into the bucket's canonical
trace (`traces/eia.jsonl`, OMNI-214; a capture that fails pages and leaves the
trace as it was, and the run goes on: see
[SENSOR_RUNBOOK.md](SENSOR_RUNBOOK.md#weekly-nothing-to-do); the regional
stocks go to `traces/eia_stocks.jsonl` and the monthly supply figures to
`traces/eia_supply.jsonl` the same way, OMNI-328 and OMNI-329), with the
scored error series fetched from `series/episodic_scored.jsonl` before it and
written back after it (OMNI-232; never into `runtime/history/`, which the
holdout budget reads as cycle records), then
`check_connections.py --deep` (a failure of any of the others
ends the run before any spend; it checks the Anthropic key and model too,
OMNI-82), then
`main.py … --loop --loop-max-cycles 10 --loop-trigger model-error
--loop-stop-when-idle true` (OMNI-242: a cycle starts only on a sustained
model error, and the loop stops at the first tick that starts nothing, so a
week without a breach runs no cycle, and its `[loop] model-error` lines say
why; `--trigger repeat` runs `--loop-trigger repeat` instead, for a contract
with nothing merged yet, whose first build no error can start, OMNI-341;
`--parallel 2` adds `--loop-parallel-candidates 2`, two proposals at once per
step under the same `--budget-usd`, OMNI-354; without it a step has one), teed to `runtime/loop.log` between a
`[scheduled] <run id> start` and `exit` line. It reads this run's part of the
log every minute, presses Ctrl-C in the pane once when the loop holds for a PR
(it would only wait for you) or after `--limit-minutes` (60), gives the loop 15
minutes to finish its cycle and sync (step 5d), and **stops (or destroys) the
instance on every way out**, an error included. A failed log read is retried
(five in a row end the run), and SIGTERM (the task killed) presses Ctrl-C,
gives the loop 1 minute to sync, then takes the box down (OMNI-266). A
launch under way is waited for first, so its box is not missed. Wherever the SIGTERM lands,
the box still comes down and the run still reports (OMNI-283). Give
whatever sends SIGTERM a few minutes before SIGKILL, or the box can be left up. It prints the run's `[cycle]`, `[loop]`
and sync lines, and exits 0 only for a run that ended, with the box stopped
or destroyed.

What it will not do:

- **Touch a box that is not stopped** (`stopped`), or **any box at all that it
  did not build** (`ephemeral`). That box may be yours, so the run is refused
  (exit 3) and nothing changes. A second loop on the box is refused too (M28).
- **Read the run's credentials.** The box reads the Anthropic key from the
  secret with its instance role, inside tmux, as in step 5a. Under the runner
  policy the caller's keys can't reach them either
  ([what they can do](#what-the-keys-can-do-omni-249)).
- **Merge or close a PR, apply or destroy the base, or re-seed a target.**
  Those stay yours. The base's OpenTofu state lives on the laptop. A new
  release needs only `--repo-ref` on an ephemeral run, and step 1 on a stopped
  box.

The caller's AWS keys get the runner policy (step 3 above) and nothing else.
Add nothing to it: `ec2:RunInstances`, `ec2:ModifyInstanceAttribute` (which
could rewrite a box's user data), `ssm:StartSession`, or `ssm:SendCommand` with
any other document would each give back a way to the run's secret. Nobody watches a scheduled run as it happens: the
pager ([step 3](#3-confirm-the-pager-laptop--dont-click-the-link)) and the
brakes (spend cap, breaker, max cycles, time limit) do, and every PR still
waits for your merge.

---

## Troubleshooting

**`tofu init` times out reaching `registry.opentofu.org`** (first run). Raise
the timeout:
```bash
TF_REGISTRY_CLIENT_TIMEOUT=60 tofu -chdir=infra/aws init
```

**`apply` tries to create the artifacts bucket, which already exists.** The
local `terraform.tfstate` was lost; the bucket survived an earlier destroy.
Import it:
```bash
tofu -chdir=infra/aws import aws_s3_bucket.artifacts sis-first-run-artifacts-<account-id>
```

**`tofu plan` refuses the ref.** `var.repo_ref` is a branch. A run should name
a release tag; to run a branch anyway, add `-var allow_branch_ref=true` next to
`-var repo_ref=<branch>`.

**No confirmation email.** Subscribing the same address again re-sends the
confirmation for the pending subscription. It creates no second subscription,
and tofu sees no drift:
```bash
aws sns subscribe --region us-east-1 --protocol email --return-subscription-arn \
  --topic-arn "$(tofu -chdir=infra/aws output -raw alerts_topic_arn)" \
  --notification-endpoint "$(sed -nE 's/^alert_email *= *"(.*)"/\1/p' infra/aws/terraform.tfvars)"
```

**`KeyError` from Python while confirming.** The clipboard does not hold the
confirmation link. Copy it again, and nothing after it.

**Unsubscribed by accident.** `list-subscriptions-by-topic` shows `Deleted`,
and there is nothing left to confirm. Run `tofu apply` again to recreate the
subscription, or change `alert_email` (an address change replaces the
subscription and updates the budget alerts in place). Then repeat
[step 3](#3-confirm-the-pager-laptop--dont-click-the-link).

**`Pager` fails in `check_connections.py`, or the engine warns about it at
startup.** The subscription is not confirmed yet: do
[step 3](#3-confirm-the-pager-laptop--dont-click-the-link).

**`poetry: command not found`, or docker says permission denied.** You are
still `ssm-user`: run `sudo -iu ubuntu`. Use `-i`: the login shell is what
puts `~/.local/bin`, where Poetry lives, on the path.

**The loop prints `[sis] HOLDING: PR ...` and waits.** One of the loop's PRs
is still open on `ozumpe/testrun`, possibly from an earlier process or box; the
line names the others that are open too. Merge or close them, and the loop
carries on (OMNI-126, OMNI-136).

**`[sis] HOLDING: could not list open PRs (...)`.** GitHub did not answer, or
the token lacks **Pull requests: read**. The loop starts nothing until it can
check, rather than risk proposing beside an open PR; it retries every tick.

**The bootstrap log ends with `fatal: Remote branch vX.Y.Z not found in upstream
origin`.** `apply` ran before the release tag was pushed, so `user_data` could
not clone it. The box will never recover by itself: `user_data` runs on first
boot only, and a plain `apply` finds nothing to change. Push the tag
([step 1](#1-stand-up-the-box-laptop)), then replace the instance:
```bash
tofu -chdir=infra/aws apply -replace='module.box[0].aws_instance.sis'
```
The same command replaces any box whose bootstrap failed part-way. It loses
`runtime/`, so if the box ran a cycle first, sync it
([step 5d](#5-the-run-itself-box)) before replacing it: run #5's first cycle
was lost that way.

**`destroy` stops with `BucketNotEmpty`.** Expected; see
[step 7](#7-finish-laptop).

---

## How the box is built

Everything is in `infra/aws/`: a small Terraform config, readable in one
sitting, driven with **OpenTofu** (`tofu`) rather than HashiCorp Terraform.
It uses the same HCL and the same `hashicorp/aws` provider, but it is MPL-2.0
rather than BSL-1.1, consistent with the licensing stance `DESIGN.md` §2 took
for the runtime. See `infra/aws/README.md`.

### Why AWS

Not because AWS is better. The `SIS_ENV=aws` + Secrets Manager code path
already exists and is tested (`sis/settings.py`, `scripts/check_connections.py
--deep`), boto3 ships in the `real` group, and `adapters.aws_region` is a
schema key; any other cloud means rewriting the secrets layer for no
functional gain. The workload is also the least lock-in-prone shape there is:
**one VM with a Docker daemon**. The kernel-enforced sandbox
(`SIS_SANDBOX=docker`, required for a real proposer) needs real Docker, which
rules out the PaaS options (Fargate, Cloud Run, Fly) on every cloud. Once it is
"a plain VM", clouds are interchangeable, and the tiebreaker is which one the
code already speaks.

If this ever becomes an always-on personal box rather than burst runs, a
Hetzner or DigitalOcean VM is 3–5× cheaper, and the migration is trivial for
the same reason.

### Shape

One `m7i.xlarge` (4 vCPU / 16 GiB), Ubuntu 24.04, in the default VPC,
`us-east-1` (the `adapters.aws_region` default). A cycle runs `mypy --strict`
repeatedly inside the sandbox, the sandbox is capped at `sandbox.cpus` = 2, and
Ray wants headroom beside it; on a 2-vCPU instance those all contend. About
$0.20/hour on-demand. **On-demand, not spot**: a spot interruption mid-cycle is
a debugging session nobody needs yet. Revisit when runs are routine.

| Resource | Why |
|---|---|
| `aws_instance` | the run box; IMDSv2 required, encrypted gp3 root |
| `aws_security_group` | **zero ingress rules**, all egress |
| IAM role + instance profile | SSM core + read one secret + write one bucket |
| `aws_secretsmanager_secret` | the shell only — the **value never enters Terraform** |
| `aws_s3_bucket` | run artifacts (the episodic log), versioned, public access blocked |
| `aws_sns_topic` + email subscription | the pager (OMNI-62) |
| `aws_budgets_budget` | the infra-side spend alarm (80% and 100% of a monthly cap) |

The base stack's state stays local, on the laptop that applies it
(`*.tfstate` is gitignored, like `terraform.tfvars`). A scheduled run's box is in no state: the launch document
builds it and the run terminates it
([Scheduled runs](#scheduled-runs-omni-168-omni-169)).

### Which code runs

The box runs the **release tag** in `var.repo_ref` — `v0.12.0` by default
(OMNI-63). A tag, not `develop`: a run's results are only worth something if
they name the code that produced them, and a branch names whatever it pointed
at when the box booted. `tofu plan` refuses a branch unless
`allow_branch_ref = true`. The bootstrap log's first line and every run's
provenance (`[sis] running ...` on startup, the SelfModel's `code` record,
`code_version` in the episodic state) name the exact commit, with `-dirty` if
the tree was edited on the box.

A new `repo_ref` builds a **new** box (`user_data_replace_on_change`,
OMNI-137). `repo_ref` appears only in `user_data`, and cloud-init runs
`user_data` on an instance's first boot only. Without the setting, a changed
tag merely stopped and started the same instance: it came back on the old tag,
its loop killed, while `apply` reported success.

A run needs a contract with room left: a feature takes several steps, and a
converged target stops the loop after `loop.converged_after` attempts
(OMNI-138). A naive `sum_of_divisors` improved in four steps in July and in two
in run #5; a naive `sort` converged at once in run #5, having been optimised
earlier. Re-seed before each run ([Before every
run](#before-every-run-a-target-with-room-left)). `--contract` sets
`contracts.default` before bootstrap, so the role actors see it.

### Access: no inbound ports, at all

The security group has no ingress rules: not port 22, not 8000, not 8080.
Shell access is **SSM Session Manager**, which the instance's agent
(preinstalled on Ubuntu AMIs) initiates outbound; it is IAM-gated and logged
in CloudTrail. No SSH keypair exists to leak, and nothing listens for the
internet to find.

**A session starts as `ssm-user`, not `ubuntu`.** The agent creates that
account itself, and it owns none of what the bootstrap installed: `~` is
`/home/ssm-user`, so there is no `omnibase` checkout, no Poetry on `PATH`, and
no membership in the `docker` group the sandbox needs. `ssm-user` has
passwordless sudo, so `sudo -iu ubuntu` always works. Use the `-i` login form
rather than `sudo -u ubuntu`: Ubuntu's stock `~/.profile` is what puts
`~/.local/bin`, and therefore Poetry (installed there by `uv`), on the path.

### The operator console and its auth

The console (OMNI-28) stays loopback-bound on the box, which its own
`check_servable()` enforces for `auth: none`, and is reached over SSM port
forwarding ([step 6](#6-while-it-runs-box-a-second-session)).

`SIS_FRONTEND_AUTH=none` is not optional there. The committed `config.yml`
ships `forbidden_auth: "github"` with an empty `forbidden_allowed_logins`, so
`check_servable()` refuses to start: a GitHub login screen that admits nobody
reads as a broken deployment, not a missing setting. Both keys are
`forbidden_`, which closes the two obvious routes: the operator UI won't edit
them (that would be escalation through its own front door), and a test pins
every `forbidden_` key in the committed file to its default. **The environment
layer is the only way in, by design** — a one-run choice that leaves the
shipped guardrail untouched. Turning authentication off is safe *only* because
the bind is loopback and the security group has no ingress; `check_servable()`
enforces exactly that pairing.

For real auth on the box instead: register a GitHub OAuth app, put its
credentials in the run's Secrets Manager document alongside the rest, and set
`SIS_FRONTEND_ALLOWED_LOGINS`. Not needed while the console is reachable only
through an SSM tunnel you already authenticated to. This answers
`docs/OPERATOR_FRONTEND.md`'s "expose publicly at all?" question for this
milestone: no. Caddy, TLS and OAuth stay parked until something actually has
to be public.

### Identity and secrets

The instance gets an **IAM role**: no AWS keys on disk, ever. The role holds
the SSM managed policy (session access), `secretsmanager:GetSecretValue` on the
one secret, write access to the one artifacts bucket, and publishing to (and
reading the attributes of) the one alerts topic.

The secret is a single JSON document in the same shape as `secrets.local.yml`
(nested form; `sis/settings.py` flattens either), plus one key that
`secrets.local.yml` keeps in the environment locally: `anthropic: {api_key:
...}`, exported at run time ([step 5a](#5-the-run-itself-box)).
`sis/settings.py` ignores keys it doesn't recognise, so carrying it in the same
secret is safe. Terraform creates the empty secret; **the value is set
out-of-band, so it never enters Terraform state**, by
`scripts/aws_secret.py --upload`, which calls `put-secret-value` directly.

It uses the **same scratch tenant as Level 2** — `github.repo` pointing at
`ozumpe/testrun`, `atlassian.jira_project: TES` — because the loop files real
artifacts, and they belong in the sandbox project, not `OMNI`. The helper
refuses to upload a document routed at `OMNI`, at `ozumpe/omnibase` or at the
`SD` Confluence space.

**Why the docker sandbox is non-negotiable here.** On EC2, the instance role's
credentials are served by the metadata endpoint (IMDS) to any process on the
host with network access. The gauntlet's `--network none` is what stands
between LLM-written candidate code *in the gauntlet* and that endpoint.
IMDSv2's hop limit of 1 does not help a host process (it only stops containers
behind a bridge), so the real guarantee is the sandbox. Locally,
`SIS_ALLOW_UNSANDBOXED_LLM=1` means "candidate code can read my home
directory"; on this box it would mean "candidate code can mint my cloud
credentials". Never set it here.

**The Serve canary was not covered by any of that** (KNOWN_ISSUES H3/M19). A
`--canary serve` green replica is an ordinary Ray worker on the host: no
`--network none`, so IMDS is reachable, and other processes' environments are
readable through `/proc`. Since OMNI-48 the replica no longer runs the
candidate, which is served from a docker sandbox worker on this box. The loop
still refuses `canary.backend=serve` with any proposer but the stub (OMNI-49):
at startup, per cycle, and at the deployment itself, until a human lifts it. Run day uses the legacy
canary (`canary.backend` unset), which never executes candidate code.

### Two spend brakes, deliberately independent

- **LLM side:** `SIS_BUDGET_USD`, the CEO brake (M5), enforced *in the loop*,
  per run, before each proposal. Small (`2.50`, room for a workbench cycle, OMNI-206) for these runs.
- **Infra side:** the AWS Budget, enforced *by billing*, monthly, alerting at
  80% and 100% of the cap (default $25). Budget data lags by hours, so it is a
  backstop against a forgotten instance, not a real-time kill; the real-time
  control is that this stack is one instance and you stop it when you leave.
  It has no cost filter, so it watches the **whole account's** bill.

They fail independently: a runaway loop is caught by the CEO brake whatever
AWS billing knows, and a forgotten instance is caught by the budget whatever
the loop thinks it spent.

The CEO brake also **fails closed** (OMNI-61): if `runtime/episodic_state.json`
exists but cannot be read, the CEO boots with the breaker open and says why,
instead of starting again at `spent=0`. `SIS_EPISODIC_STORE=none` is refused on
this box: with a real proposer and real adapters it would mean no durable cap
and no spend record.

### What persists

The most durable thing a run produces is the episodic log, "the dataset the
system learns from" (CLAUDE.md). The instance is disposable; the log is not.
The loop syncs it itself (step 5d): every cycle, and when it stops. For
anything that is not `--loop`, sync by hand at the end of any session, as `ubuntu` (`ssm-user` has no
checkout to sync). After a killed `--loop`, use step 5d's command instead, which
aims at the loop's own folder.

```bash
aws s3 sync ~/omnibase/runtime/ "s3://$ARTIFACTS_BUCKET/runs/$(date +%Y%m%d-%H%M)/" \
  --exclude "*" --include "episodic*" --include "operator_audit*" \
  --include "loop*.log" --include "llm_calls*.jsonl"
```

`operator_audit.jsonl` rides along because it records which config key a human
changed mid-run, when, and why. On a supervised run that is the context needed
to read the episodic log correctly: a cycle's outcome means something different
if someone widened a threshold an hour earlier.

Two things `tofu destroy` does on purpose: it **stops with `BucketNotEmpty`**
at the artifacts bucket once a log has been synced, so the logs survive unless
emptied deliberately; and it **deletes the secret immediately**
(`recovery_window_in_days = 0`), since the default 30-day window keeps the name
reserved and would make the next `apply` fail.

### Bootstrap

`user_data` installs git, clones the release tag, runs
`scripts/aws_bootstrap.sh`, and logs everything to
`/var/log/sis-bootstrap.log`. It also writes `/etc/profile.d/sis-run.sh`,
which exports the pager topic and the artifacts bucket for every login shell.
The script itself lives in the repo, versioned and reviewable rather than
embedded in Terraform. It installs docker, tmux and the AWS CLI (only with a
good signature from AWS's CLI key, committed as `scripts/aws_cli_key.asc` with
its fingerprint pinned in the script; the key expires 2027-07-01, so refresh
both from AWS's install guide before then), `uv` (pinned and hash-checked from
`scripts/uv-requirements.txt`, never `curl | sh`; OMNI-266), Python 3.14 via
`uv` (standard CPython, **not** free-threaded — Ray has no `cp314t` wheels;
`uv` because 24.04's apt doesn't carry 3.14), Poetry, and
`poetry install --with real --with llm --with ui` (`ui` because the operator
console runs on the box), and it builds `sis-gauntlet:latest` from
`Dockerfile.gauntlet`. Expect about 10 minutes from `apply` to ready.

`scripts/rehearse_aws_run.sh` runs `user_data` and the bootstrap on a local
Ubuntu 24.04 container, then the run's commands as `ubuntu` through a login
shell, with the docker sandbox on a real Linux daemon: a full stub-proposer
cycle must pass every gate (`[cycle] feature_step`), a loop started in tmux
must outlive its killed client and stop cleanly on Ctrl-C (OMNI-139), and the
console must answer.
Its header lists the few ways the container deliberately differs from EC2.

### Deliberately not in this milestone

No always-on service, no autostart, no autoscaling, no multi-node Ray, no
public operator frontend, no remote state for the base stack, no NAT-gateway
private subnet. The box sits in the default VPC with a public IP for *egress*; with
zero ingress rules that is equivalent in exposure to a private subnet, and
$32+ a month cheaper than the NAT gateway. Each of these becomes worth
revisiting only when the thing it serves exists: an autonomous Level-4 loop, a
second operator, a second node.

---

## History

The run-by-run history (runs #1 to #7, 2026-08 to 2026-09-30) was removed on
2026-11-10: each finding it recorded became a Jira ticket and a CHANGELOG
line. The full text is in git history (`git show 0a86c58:docs/AWS_RUN.md`).
Results of the scheduled runs are in the episodic logs under
`s3://sis-first-run-artifacts-<account-id>/runs/`.
