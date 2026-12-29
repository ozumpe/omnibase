# Operator frontend (OMNI-28) — design note

**Status:** stack, auth and TLS decided (2026-08-16); first implementation slice
in PR #93 — the schema keys, the tier-gated write path and the Panel app. The
second slice (2026-08-28) closed the three parts of the ticket the first left
out: the CEO brake panel, the episodic-history panel, and the justification a
`strict_` edit now has to carry. The deployment artifacts (`Dockerfile.frontend`,
`Caddyfile`) are deliberately not written: see the deployment notes below.
See [OMNI-28](https://olafzumpe.atlassian.net/browse/OMNI-28). **Depends on OMNI-27**
(PR #92, merged 2026-08-16): `sis/config.py`'s schema, the committed `config.yml`, and
`sis.config.effective()` (already exercised by `main.py --show-config`) are what
this UI renders and edits.

**Current operating boundary (2026-11-04):** keep the console on loopback,
accessed locally or through SSM port forwarding, until a real GitHub login has
been tried. GitHub OAuth is installed as Panel's server auth provider since
OMNI-53 (M13 in [KNOWN_ISSUES.md](KNOWN_ISSUES.md)): `pn.serve` gets the
provider, the credentials, a cookie secret and signed sessions as arguments,
and the session checks its user against the allowlist again when the page is
built and before every save. The tests build the server; none has signed in
through a real OAuth app yet. The YAML injection through string-valued edits (OMNI-52,
M12) is fixed: every string is escaped, a control character is refused, and a
save that would not read back exactly as approved is refused before it writes. The deployment/auth design
below describes the intended boundary.

## What it needs to do

View system state; edit config gated by each key's `ConfigTier`
(`sis/config.py`): `forbidden_` keys are not editable in the UI at all,
`strict_` keys are editable behind a justified confirmation, `soft_` keys are
editable freely.

**The direct tier gate lives in the write path, not in the UI.** `sis/operator.py` refuses
a `forbidden_` edit, and an unjustified `strict_` edit, no matter what the
browser sends — a widget that is merely disabled is not a gate, it is a
suggestion. The Panel layer renders that same tier information, but nothing
depends on it doing so. The rendering is guarded too (OMNI-52): every string
is escaped, a control character is refused, and a save that would not read
back exactly as approved is refused, so a permitted string value cannot alter
other keys in the rendered file.

## What the read side shows

Four independent reads, rendered as four sections that each degrade on their
own. That independence is the design point: this console is most useful when
something is already broken, and a single shared failure path would blank the
whole page at exactly the wrong moment. A cluster with no CEO still shows its
episodic history; an unreadable episodic store still shows the brakes.

| Section | Source | Needs a cluster? |
| --- | --- | --- |
| System state | `SelfModel.snapshot()` — one line per modelled actor (what is live, which PR waits), then registry, deploy slots, provenance, substrate | yes |
| Brakes | `CEO.economics()` + `CEO.state_snapshot()` | yes |
| Episodic history | `EpisodicStore.summary()` | **no** — reads the store on disk |
| Configuration | `config.effective()` | no |

Two details that are decisions rather than plumbing:

- **The brakes are read from the live actor, not recomputed from this
  console's config.** They can legitimately disagree: the CEO snapshots its
  thresholds when it is created, so a console started later against an edited
  `config.yml` would otherwise display a budget that nothing is enforcing.
  Showing an unenforced number next to real spend is the worst of both.
- **`cost_per_accepted_usd` is `-1.0` when nothing has been accepted yet**,
  because the CEO cannot put a JSON `inf` on the wire. Rendered verbatim that
  reads as *earning* a dollar per improvement, so the formatter special-cases
  it. Pinned by a test.

The episodic section leads with the `rejected_by_gate` breakdown, since which
gate is doing the rejecting is the operationally interesting half. An empty
breakdown is stated rather than omitted — "nothing was rejected" and "we did
not record why" must not look identical.

## A strict_ edit has to say why

The confirmation is an `Approval` (`sis/operator.py`), not a boolean:
`Justification.HUMAN_REQUEST` from `sis/policy.py` plus a written note of at
least `MIN_JUSTIFICATION_CHARS`. Reusing the policy's enum is deliberate — the
loop's "a human asked for this" and the console's are the same claim about the
same system, and letting one be an enum while the other is a bare boolean is
how two subtly different meanings of "approved" come to exist.

A `strict_` key is by definition one whose edit removes or weakens a check, so
the interesting part was always *why*, and a checkbox cannot carry that. The
confirmation and the reason stay two separate claims: prose without a ticked
box is refused, and a ticked box without prose is refused.

The threshold is deliberately low and deliberately not zero. It exists to stop
a single keystroke standing in for a reason, not to judge whether the reason is
a good one — no rule can do that, and one that pretended to would only teach
operators to pad. For the same reason `soft_` keys demand nothing at all: a
console that wanted a written justification to change a poll interval would
train people to type "x", which is how the requirement stops meaning anything
where it does matter.

## Every committed change is recorded

`save_edits()` appends to `runtime/operator_audit.jsonl` (gitignored, local
operational state, always under the project root): timestamp, who saved
(`github:<login>` when signed in, else `local:<account>`), key, tier,
before/after, and the justification.
Three choices worth noting:

- **The write path does the recording, not the UI** — so the record is a
  property of saving, not of the caller remembering to log it.
- **`soft_` edits are recorded too.** A log holding only `strict_` edits could
  not answer "what changed on this box last week", which is the question it
  will actually be asked.
- **`before`/`after` are the *file* layer's values**, which is what the save
  altered. The effective value can still differ from both when a `SIS_*`
  variable shadows the key; recording the file layer keeps the log a true
  statement about the write rather than a guess about the next process to read
  it.

A refused edit is never audited — the log records what happened, and a refusal
changed nothing. Reads skip corrupt lines rather than raising, so a crash
mid-append costs one entry and not the whole history.

Separately, the loop's code-generation path never reaches `config.yml` at any
tier, since both the file and `sis/config.py` are POLICY-FORBIDDEN
(`sis/policy.py`). The tier prefix is a statement about **human** authority
through this UI; it grants the loop nothing either way.

Edits take effect on restart: `config.yml` is parsed once per process and
cached, so this UI cannot change a running loop's behaviour mid-cycle, by
design.

A save reads, writes and audits `config.yml` under one lock
(`runtime/config.lock`), so two saves at once cannot overwrite each other.
After a save the page compares against the file as saved, and the `strict_`
confirmation is cleared for the next change.

## Where an edit is written

Straight into `config.yml`, the same committed file. The alternative — a
gitignored `config.local.yml` overlay — was rejected because it contradicts the
reason that file is committed in the first place: a changed brake or sandbox
mode should arrive as a reviewable diff rather than as invisible local state.

That required loosening one guarantee. `render_config_file()` previously
emitted `key.default` for every key and a test asserted the committed file was
byte-identical to that render, which made `config.yml` a generated artifact
that could not hold a value at all. It now takes the current values and renders
those, and the drift test re-renders *from the file's own values* — so it still
catches an added or removed key, a stale doc comment, a wrong tier prefix, or
reordering, while permitting a value to differ from its default.

What replaced the old defaults check is stricter where it matters:
**no `forbidden_` key may differ from its built-in default in the committed
file.** Deleting `config.yml` therefore can never weaken a guardrail — the
spend cap, the sandbox mode, the policy target list and the episodic backend
all still fall back to exactly what shipped. Per-run experiments on those knobs
belong in the environment layer, which is what `sis/config.py` already
recommends. A deliberate change to a guardrail default is a change to `SCHEMA`,
reviewed as code, not a quiet value edit in a generated file.

## Stack: Panel

Chosen over Streamlit for one reason: built-in OAuth. `panel serve` accepts
`--oauth-provider` / `--oauth-key` / `--oauth-secret` and handles the redirect
flow itself (GitHub, Google, Azure AD, Okta) — no separate auth library to
integrate. Otherwise it's the same reactive Python-dashboard model as
Streamlit, so the widget/layout side of the decision doesn't change.

## Look: the "Twin, teal" brand (OMNI-217)

The console and the twin viewer share one theme, `frontend.themed`. It sets a deep-teal
header with the mark and title, the page ground, and the fonts: Newsreader for headings,
Instrument Sans for body text, IBM Plex Mono for keys, env vars and gate names. Its colours,
fonts and CSS live in `sis/brand.py`. Each section (System state, Brakes, Episodic history,
Configuration) is its own white card. Tier badges say what the operator may do in words:
`forbidden_ · locked here`, `strict_ · needs a reason` and `soft_ · free`. Warnings are
amber. Controls are at least 44 px tall, and text pairs meet 4.5:1 contrast
(`tests/test_brand.py`). Panel renders each component in its own shadow root, so the CSS is
passed to each pane and widget (`stylesheets=`), not only to the page.

The marks, favicon, avatar and GitHub social preview are under `docs/brand/`. They are
written by `scripts/brand_assets.py` from `sis.brand`, and a test fails if they differ. The
favicon and logo are files, because Panel's template cannot inline a `data:` favicon.

## Auth: GitHub OAuth

Single-operator tool, so identity reduces to "is this GitHub account on a
short allowlist" — checked once per session, not per key. No password store to
secure or rotate; MFA is inherited from GitHub's side.

Panel's GitHub provider does the login (OMNI-53: passed to `pn.serve` as
arguments, with signed sessions, so a websocket token can only come from the
page handler after the authorize callback). `frontend.session_refusal` asks
again from inside the session, when the page is built and before every save.
Three policy checks are implemented in `sis/operator.py` and unit-tested:

- **The allowlist is a `forbidden_` config key.** `frontend.allowed_logins`
  cannot be edited directly through the UI it governs, because an operator who could
  append a login to it could grant access to anyone — privilege escalation
  through the tool's own front door. Same for `frontend.auth` and
  `frontend.bind`: turning off authentication, or moving what interface the app
  answers on, must not be reachable from inside an authenticated session.
- **An empty allowlist denies everyone.** Failing closed matters more than
  convenience here: an allowlist that defaults to "anyone" is worse than no
  allowlist, because it looks like a control.
- **`auth: none` is refused on a non-loopback bind.** Local development needs
  to run without registering an OAuth app, but "no auth" plus a public
  interface is the one combination that must never start. This is the same
  shape as the existing M1 rule that a real proposer requires the docker
  sandbox: refuse the unsafe *combination* rather than trusting the operator to
  avoid it.

The OAuth client secret is a credential, so it lives in `secrets.local.yml`
behind `sis/settings.py` (AWS Secrets Manager when `SIS_ENV=aws`) — never in
`config.yml`, which is committed.

## Deployment: ports

- **8080 inside the container** — Panel listens here, plain HTTP. Never
  published to the host directly.
- **443 externally** — the only port reachable from outside the container.

Docker's port mapping alone (`443:8080`) does **not** add TLS — it's just a
socket redirect. Something has to terminate TLS before traffic reaches Panel.

**Decided: Caddy, in front of the container.** It obtains *and renews* Let's
Encrypt certificates itself, so there is no certbot, no renewal timer and no
reload hook to maintain:

```
ops.example.com {
    reverse_proxy panel:8080
}
```

Chosen over nginx + certbot for two reasons. The first is that the nginx
equivalent is a server block, a certbot install, a renewal timer and a reload
hook for an identical outcome. The second is Panel-specific and is the one that
actually bites: **Panel is Bokeh underneath and holds a websocket** for its
reactive updates. nginx will not proxy that unless the `Upgrade`/`Connection`
headers are set explicitly, and the failure mode is a page that loads correctly
and then silently never updates. Caddy's `reverse_proxy` handles websockets
without configuration. Either way Panel needs `--allow-websocket-origin` set to
the public hostname or it rejects the proxied connection.

Two constraints on any ACME-based approach, worth knowing before building
around it:

- **Let's Encrypt will not issue for a bare IP.** A throwaway one-node AWS box
  reachable only by public IP cannot use it; that needs a real DNS name.
- **Locally you need none of this.** GitHub exempts `localhost` from the HTTPS
  redirect-URI rule, so `panel serve --port 8080` with a callback to
  `http://localhost:8080/...` works as-is. TLS is a deployment concern, not an
  inner-loop one.

If this is ever fronted by real AWS infrastructure, ALB + ACM is the cleaner
answer — auto-renewing certs, no ACME challenge on the box, no port 80 exposure
— at roughly $16–20/month for an idle load balancer.

## HTTPS is required, not optional

Two independent reasons, not just convention:

- **The OAuth provider requires it.** GitHub rejects or warns on non-HTTPS
  redirect URIs for anything other than `localhost`, and RFC 6749 requires TLS
  for the authorization/token endpoints in general.
- **The session cookie needs `Secure`.** Panel's OAuth flow sets a session
  cookie after login; over plain HTTP that cookie — and the OAuth `state`/code
  exchange — travels in the clear, which defeats the point of gating this UI
  with OAuth at all.

So plain HTTP is not a fallback mode: the container has no business being
reachable on 443 without TLS terminating somewhere before the browser.

## A shadowed key is shown as shadowed

`config.yml` is the *third* layer of four: CLI flag > env var > file > default.
So an operator can edit a key in this UI, save it, restart, and see no change
at all — because a `SIS_*` variable in the environment still outranks the file.

The UI therefore renders `sis.config.effective()`'s `Source` next to every key
and marks the ones currently supplied by `env` or `cli` as shadowed, saying so
at the point of editing rather than leaving the operator to discover it. This
is the single most likely way for this tool to lie to someone, and it is a
display problem, not a precedence problem — the precedence is correct.

## Exposure: answered by OMNI-29 — not exposed

This was the open question, and `docs/AWS_RUN.md` settled it for the current
milestone: the console **is not publicly reachable at all**. The one-node AWS
box has a security group with *zero* ingress rules — not 22, not 8080 — and the
console stays loopback-bound, reached over SSM port forwarding from the
operator's laptop. That is a stronger posture than any TLS configuration, for a
console that edits the settings of a system which runs generated code.

The consequences for everything above:

- **The `Caddyfile` is not needed** and should not be written yet. Everything
  in the TLS section above stays true and stays parked; it is the answer *if*
  this ever has to be publicly reachable, and writing it now would mean
  maintaining an untested config for a deployment that does not exist.
- **The OAuth app question is deferred with it.** Nothing needs registering
  while the only route in is an SSM tunnel the operator has already
  authenticated to.
- **`Dockerfile.frontend` has no consumer.** The AWS run executes the engine
  directly on the box; Docker there is the gauntlet sandbox, not an app
  container.

### The one thing this costs, and where it is written down

Running with `auth: none` requires the environment layer, and this is not
incidental — it is the guardrail working as designed. The committed
`config.yml` ships `forbidden_auth: "github"` with an empty allowlist, so
`check_servable()` refuses to start. Both keys are `forbidden_`, so the
operator UI will not edit them and the drift test pins them in the file, which
leaves `SIS_FRONTEND_AUTH=none` as the only route — a per-run choice that
cannot weaken what ships.

Anyone starting the console on that box must know this or it simply will not
come up, so the requirement and its reasoning live in `docs/AWS_RUN.md`
alongside the port-forwarding command, not only here.

## The twin viewer is a separate page (OMNI-40)

`python -m sis.viewer` replays the twin's data: the recorded autumn-2022
fixture by default, a capture with `--trace` (its latest 17 weeks, or the
window `--from`/`--to` asks), and generated scenarios in a second tab. It asks
the predictor of `--contract`, by default `contracts.default`. It is not a console tab, because the console configures guardrails
and the viewer only reads. It writes nothing, opens nothing for writing and
never reaches Ray or the actors (`tests/test_viewer.py`). It is served through
`frontend.serve` under the same `frontend.*` settings and allowlist, so the same
refusal applies: no authentication on a non-loopback bind. Its port is
`frontend.port` plus one, or `--port`. Open it as `http://localhost:<port>`.
Bokeh's websocket refuses a page loaded from `127.0.0.1`.

The predictor it asks is merged, model-written code, so the viewer asks it in
the docker sandbox whenever docker and the `sandbox.image` image are present
(OMNI-269). It stays in the subprocess sandbox only when docker or the image is
missing, or when `SIS_SANDBOX=subprocess` was set, and it prints a warning when
that happens: in that sandbox the predictor can read this machine's files.

Not built: the static snapshot export the ticket names for sharing a demo, and
the geo heat map (slice 3).

## Open questions

- Whether a public deployment is ever wanted. If it is, the Caddy/TLS section
  above is the design; a tunnel or Tailscale with a loopback bind remains the
  stronger option, and Tailscale's auto-renewing certificate on a real name
  removes the certificate problem rather than solving it.
