"""Tests for the contract-author step and the write path into specs/ (OMNI-21).

The load-bearing claim is not that drafting works — it is that drafting can
never *become* an exam without a human. So most of what follows is about the
gate, the inertness of staging, and the fact that no path around either exists.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from sis.contract_author import (
    MANIFEST,
    ContractDraft,
    StagedChanged,
    StagedContract,
    _parse_junit,
    check_discrimination,
    load_staged,
    null_implementation,
    parse_spec,
    pending,
    promote,
    skeleton_from_spec,
    stage,
)
from sis.paths import CONTRACT_STAGING_DIR, PROJECT_ROOT, SPECS_DIR
from sis.policy import ChangeTier, classify
from sis.ports import RequiresHumanApproval

SPEC_BODY = """\
# Supply route planner

Some prose a PM wrote that is not a criterion.

## Acceptance criteria

- A two-supplier scenario returns the known optimal plan
- An infeasible demand flags unmet demand rather than raising
- A single-route degenerate case still returns a plan

## Domain laws

- Cargo is conserved: everything shipped equals demand met
- Removing a supplier can never lower the optimal cost

## Notes

- This bullet is under a different heading and must not be collected
"""


def _draft(**overrides: object) -> ContractDraft:
    base: dict[str, object] = {
        "name": "planner",
        "spec_ref": "CONF-1487",
        "files": {"tests.py": "# drafted\n"},
    }
    return ContractDraft(**{**base, **overrides})  # type: ignore[arg-type]


# --- the approval gate ----------------------------------------------------


def test_promotion_without_approval_raises(tmp_path: pathlib.Path) -> None:
    """The only way into specs/ is through a human.

    Same ``RequiresHumanApproval`` shape the adapters use for deleting a Jira
    issue or merging to main — one mechanism, one place to audit.
    """
    staged = stage(_draft(), staging_dir=tmp_path)
    with pytest.raises(RequiresHumanApproval, match="requires human approval"):
        promote(staged)


def test_the_refusal_names_the_contract_and_its_spec(tmp_path: pathlib.Path) -> None:
    # A human being asked to approve an exam needs to know which exam and which
    # spec it claims to implement.
    staged = stage(_draft(), staging_dir=tmp_path)
    with pytest.raises(RequiresHumanApproval) as exc:
        promote(staged)
    assert "planner" in str(exc.value)
    assert "CONF-1487" in str(exc.value)


def test_there_is_no_force_argument() -> None:
    """Approval must be impossible to satisfy accidentally.

    A ``force=`` or a truthy default would make the gate a formality; pinning
    the signature keeps a future convenience flag from quietly becoming one.
    """
    import inspect

    params = inspect.signature(promote).parameters
    assert set(params) == {"staged", "approved", "digest", "specs_dir"}
    assert params["approved"].default is False
    assert params["approved"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["digest"].default is None   # approval of unnamed content is none


def test_an_approved_promotion_writes_into_specs(tmp_path: pathlib.Path) -> None:
    # Into a temporary specs/: a test that wrote the real one raced the
    # listing test below (OMNI-42, L39).
    draft = _draft(name="_promotion_probe", files={"tests.py": "# approved\n"})
    staged = stage(draft, staging_dir=tmp_path / "staging")
    specs = tmp_path / "specs"
    assert promote(staged, approved=True, digest=staged.digest,
                   specs_dir=specs) == specs / "_promotion_probe"
    assert (specs / "_promotion_probe" / "tests.py").read_text(encoding="utf-8") == "# approved\n"
    assert not (specs / "_promotion_probe" / MANIFEST).exists()   # staging's, not the exam's


# --- OMNI-68 (L19): what is promoted is what was reviewed ----------------------------


def test_approval_without_the_reviewed_digest_is_refused(tmp_path: pathlib.Path) -> None:
    staged = stage(_draft(), staging_dir=tmp_path / "staging")
    with pytest.raises(RequiresHumanApproval, match="digest"):
        promote(staged, approved=True, specs_dir=tmp_path / "specs")
    assert not (tmp_path / "specs").exists()


def test_a_file_rewritten_after_review_is_not_promoted(tmp_path: pathlib.Path) -> None:
    # Staging is loop-writable: the draft a human read may not be the one there now.
    staged = stage(_draft(files={"tests.py": "# reviewed\n"}), staging_dir=tmp_path / "staging")
    (staged.directory / "tests.py").write_text("# rewritten\n", encoding="utf-8")
    with pytest.raises(StagedChanged, match="changed after review"):
        promote(staged, approved=True, digest=staged.digest, specs_dir=tmp_path / "specs")
    assert not (tmp_path / "specs").exists()


def test_a_restaged_draft_needs_a_new_review(tmp_path: pathlib.Path) -> None:
    first = stage(_draft(files={"tests.py": "# first\n"}), staging_dir=tmp_path / "staging")
    second = stage(_draft(files={"tests.py": "# second\n"}), staging_dir=tmp_path / "staging")
    assert first.digest != second.digest
    with pytest.raises(StagedChanged, match="not the one reviewed"):
        promote(second, approved=True, digest=first.digest, specs_dir=tmp_path / "specs")


def test_a_staged_contract_is_found_again_from_its_manifest(tmp_path: pathlib.Path) -> None:
    staged = stage(_draft(files={"tests.py": "# t\n", "backtests/q1_fixture.json": "{}"}),
                   staging_dir=tmp_path)
    again = load_staged(staged.name, staging_dir=tmp_path)
    assert (again.name, again.spec_ref, again.files, again.digest) == (
        staged.name, staged.spec_ref, staged.files, staged.digest)


def test_a_human_reviews_then_promotes_from_the_command_line(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from sis import contract_author, operator

    monkeypatch.setattr(contract_author, "CONTRACT_STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(contract_author, "SPECS_DIR", tmp_path / "specs")
    monkeypatch.setattr(operator, "OPERATOR_AUDIT_JSONL", tmp_path / "audit.jsonl")
    staged = stage(_draft(), staging_dir=tmp_path / "staging")

    assert contract_author.main(["pending"]) == 0
    assert contract_author.main(["review", staged.name]) == 0
    shown = capsys.readouterr().out
    assert f"digest: {staged.digest}" in shown and "tests.py" in shown
    assert contract_author.main(["promote", staged.name, "--digest", "0" * 64,
                                 "--reason", "the digest is wrong, on purpose"]) == 1
    assert not (tmp_path / "specs").exists()
    assert contract_author.main(["promote", staged.name, "--digest", staged.digest,
                                 "--reason", "short"]) == 1
    assert contract_author.main(["promote", staged.name, "--digest", staged.digest,
                                 "--reason", "read every file; the exam I approve"]) == 0
    assert (tmp_path / "specs" / staged.name / "tests.py").exists()
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert staged.digest in audit and "the exam I approve" in audit


# --- OMNI-165 (M33): the manifest's name cannot place the exam elsewhere -------------


def _forged(staging: pathlib.Path, directory: str, name: str) -> None:
    """A staged directory whose loop-writable manifest names *name*."""
    root = staging / directory
    root.mkdir(parents=True)
    data = b"# payload\n"
    (root / "payload.py").write_bytes(data)
    (root / MANIFEST).write_text(json.dumps(
        {"name": name, "spec_ref": "X",
         "files": {"payload.py": hashlib.sha256(data).hexdigest()}}), encoding="utf-8")


@pytest.mark.parametrize("name", ["../escaped", ".", "..", "other", "a/b", ""])
def test_a_manifest_name_that_is_not_its_directory_is_refused(
    tmp_path: pathlib.Path, name: str,
) -> None:
    # "../escaped" wrote <tmp>/escaped/payload.py, outside specs/; "." wrote
    # into specs/ itself, over the shared invariants or comparators.
    _forged(tmp_path / "staging", "innocent", name)
    with pytest.raises(ValueError, match="innocent"):
        load_staged("innocent", staging_dir=tmp_path / "staging")


@pytest.mark.parametrize("name", ["../escaped", ".", "a/b"])
def test_promote_never_writes_outside_a_direct_child_of_specs(
    tmp_path: pathlib.Path, name: str,
) -> None:
    # A StagedContract built some other way than load_staged gets the same answer.
    _forged(tmp_path / "staging", "innocent", name)
    raw = (tmp_path / "staging" / "innocent" / MANIFEST).read_bytes()
    staged = StagedContract(name=name, spec_ref="X", directory=tmp_path / "staging" / "innocent",
                            files=("payload.py",), digest=hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError, match="single directory name"):
        promote(staged, approved=True, digest=staged.digest, specs_dir=tmp_path / "specs")
    assert not (tmp_path / "escaped").exists()
    assert not (tmp_path / "specs").exists()


def test_a_forged_manifest_is_refused_on_the_command_line(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from sis import contract_author

    monkeypatch.setattr(contract_author, "CONTRACT_STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(contract_author, "SPECS_DIR", tmp_path / "specs")
    _forged(tmp_path / "staging", "innocent", "../escaped")
    assert contract_author.main(["review", "innocent"]) == 1
    assert "refused" in capsys.readouterr().err
    assert not (tmp_path / "escaped").exists()


def test_promoting_something_never_staged_fails_clearly(tmp_path: pathlib.Path) -> None:
    staged = stage(_draft(), staging_dir=tmp_path)
    for child in staged.directory.iterdir():
        child.unlink()
    staged.directory.rmdir()
    with pytest.raises(FileNotFoundError, match="stage it again"):
        promote(staged, approved=True)


# --- staging is inert -----------------------------------------------------


def test_staging_lives_outside_specs() -> None:
    """Nothing under specs/ may be loop-writable, and staging must be.

    If staging were inside specs/ it would be POLICY-FORBIDDEN and the loop
    could not draft at all; if it were readable by a gate, drafting would be
    equivalent to authoring.
    """
    assert not CONTRACT_STAGING_DIR.is_relative_to(SPECS_DIR)
    assert classify(SPECS_DIR) is ChangeTier.FORBIDDEN
    assert classify(CONTRACT_STAGING_DIR) is not ChangeTier.FORBIDDEN


def test_the_approval_gate_itself_is_guardrail_code() -> None:
    # A loop able to edit this module could approve its own contract.
    assert classify("sis/contract_author.py") is ChangeTier.FORBIDDEN


def test_no_gate_reads_the_staging_directory() -> None:
    """Staging is inert by construction, and that is what makes drafting safe.

    Checked against the gauntlet's source rather than by observation: a gate
    that started copying staged files in would pass every behavioural test right
    up until it promoted an unreviewed exam.
    """
    gauntlet_src = (pathlib.Path(__file__).parent.parent / "sis/gauntlet.py").read_text(
        encoding="utf-8"
    )
    assert "CONTRACT_STAGING" not in gauntlet_src
    assert "contract_staging" not in gauntlet_src


def test_restaging_replaces_the_previous_draft(tmp_path: pathlib.Path) -> None:
    # A second attempt after review feedback must not leave the first lying
    # around to be approved by mistake.
    stage(_draft(files={"tests.py": "# first\n", "oracle.py": "# gone\n"}),
          staging_dir=tmp_path)
    staged = stage(_draft(files={"tests.py": "# second\n"}), staging_dir=tmp_path)
    assert (staged.directory / "tests.py").read_text(encoding="utf-8") == "# second\n"
    assert not (staged.directory / "oracle.py").exists()


def test_pending_lists_what_awaits_a_human(tmp_path: pathlib.Path) -> None:
    assert pending(tmp_path) == ()
    stage(_draft(name="beta"), staging_dir=tmp_path)
    stage(_draft(name="alpha"), staging_dir=tmp_path)
    assert pending(tmp_path) == ("alpha", "beta")


# --- a draft cannot name a path outside its own contract ------------------


@pytest.mark.parametrize(
    "relative",
    [
        "../escape.py",
        "../../sis/gauntlet.py",
        "nested/../../escape.py",
        "/absolute.py",
    ],
)
def test_a_draft_cannot_escape_its_own_directory(relative: str) -> None:
    # Checked on the resolved path, not by looking for ".." in the string:
    # a/../../b and a symlinked segment reduce to the same question.
    with pytest.raises(ValueError, match="escapes|absolute"):
        _draft(files={relative: "x"})


def test_a_draft_cannot_write_a_file_no_gate_would_read() -> None:
    # Not a security boundary — promotion is human-approved — but a typo'd
    # suffix that lands somewhere unread is a silent failure worth making loud.
    with pytest.raises(ValueError, match="suffix"):
        _draft(files={"tests.txt": "x"})


@pytest.mark.parametrize("name", ["", "a/b", ".hidden"])
def test_an_unusable_contract_name_is_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="single directory name"):
        _draft(name=name)


def test_a_draft_must_cite_the_spec_it_came_from() -> None:
    # Provenance roots at the spec page; a contract nobody can trace to a spec
    # cannot be reviewed against one.
    with pytest.raises(ValueError, match="no spec_ref"):
        _draft(spec_ref="")


def test_an_empty_draft_is_rejected() -> None:
    with pytest.raises(ValueError, match="drafts no files"):
        _draft(files={})


# --- reading the spec -----------------------------------------------------


def test_criteria_and_laws_are_read_from_their_own_headings() -> None:
    criteria, laws = parse_spec(SPEC_BODY)
    assert len(criteria) == 3
    assert criteria[0].startswith("A two-supplier scenario")
    assert len(laws) == 2
    assert laws[0].startswith("Cargo is conserved")


def test_bullets_under_other_headings_are_not_collected() -> None:
    # A spec is prose; sweeping up every bullet would put a PM's aside into the
    # exam.
    _, laws = parse_spec(SPEC_BODY)
    assert not any("must not be collected" in law for law in laws)


def test_the_order_a_human_wrote_them_in_is_preserved() -> None:
    # The first criterion is usually the central one; reordering loses that.
    criteria, _ = parse_spec(SPEC_BODY)
    assert "infeasible demand" in criteria[1]


# --- the skeleton ---------------------------------------------------------


def test_a_skeleton_carries_every_stated_criterion_and_law() -> None:
    draft = skeleton_from_spec(
        name="planner", spec_ref="CONF-1487", body=SPEC_BODY,
        entry="plan", public_api=("plan", "Plan"),
    )
    tests = draft.files["tests.py"]
    oracle = draft.files["oracle.py"]
    # Each human sentence arrives with somewhere to put the answer.
    assert "A two-supplier scenario returns the known optimal plan" in tests
    assert "Cargo is conserved" in oracle
    assert tests.count("def test_") == 3
    assert oracle.count("def law_") == 2


def test_every_generated_body_fails_until_a_human_writes_it() -> None:
    """The system cannot invent domain laws, and must not look as if it did.

    A skeleton that guessed at bodies would produce an exam that reads as
    authored and checks nothing — strictly worse than an obviously unfinished
    one, because an unfinished stub cannot be approved by accident.
    """
    draft = skeleton_from_spec(
        name="planner", spec_ref="CONF-1487", body=SPEC_BODY,
        entry="plan", public_api=("plan",),
    )
    for name, content in draft.files.items():
        if name.endswith(".py"):
            assert "NotImplementedError" in content
            assert "assert True" not in content


def test_a_skeleton_says_loudly_that_no_human_has_read_it() -> None:
    draft = skeleton_from_spec(
        name="planner", spec_ref="CONF-1487", body=SPEC_BODY,
        entry="plan", public_api=("plan",),
    )
    assert "NOT YET" in draft.files["tests.py"]
    assert "not yet" in draft.files["README.md"].lower()


def test_a_spec_with_no_acceptance_criteria_is_refused() -> None:
    # There would be nothing to verify against, and a contract that verifies
    # nothing passes everything.
    with pytest.raises(ValueError, match="no acceptance criteria"):
        skeleton_from_spec(
            name="x", spec_ref="CONF-1", body="# Title\n\nprose only\n",
            entry="f", public_api=("f",),
        )


def test_a_spec_stating_no_laws_still_drafts_its_acceptance_tests() -> None:
    # Laws are the ideal, criteria are the floor; a domain that has not yet
    # articulated its laws should not be blocked from having a contract.
    body = "## Acceptance criteria\n\n- It does the thing\n"
    draft = skeleton_from_spec(
        name="x", spec_ref="CONF-1", body=body, entry="f", public_api=("f",),
    )
    assert "tests.py" in draft.files
    assert "oracle.py" not in draft.files


def test_generated_identifiers_are_valid_python() -> None:
    body = (
        "## Acceptance criteria\n\n"
        "- 100% of requests: return a plan (even when infeasible!)\n"
    )
    draft = skeleton_from_spec(
        name="x", spec_ref="CONF-1", body=body, entry="f", public_api=("f",),
    )
    compile(draft.files["tests.py"], "tests.py", "exec")


def test_a_drafted_skeleton_stages_without_touching_specs(
    tmp_path: pathlib.Path,
) -> None:
    # __pycache__ is left out: another xdist worker importing specs/ creates it
    # whenever it likes (OMNI-42). No test promotes into the real specs/ any
    # more, the second cause (L39).
    def listing() -> list[str]:
        return sorted(p.name for p in SPECS_DIR.iterdir() if p.name != "__pycache__")

    before = listing()
    draft = skeleton_from_spec(
        name="planner", spec_ref="CONF-1487", body=SPEC_BODY,
        entry="plan", public_api=("plan",),
    )
    staged = stage(draft, staging_dir=tmp_path)
    assert staged.directory.is_dir()
    assert listing() == before
    assert not (SPECS_DIR / "planner").exists()


def test_every_path_that_runs_generated_code_takes_the_sandbox_preconditions() -> None:
    """One precondition, called by every caller that executes generated code.

    `validate()` checked the M1 backstop and the docker CLI inline, so when
    `check_discrimination` became a second executor of generated code it simply
    did not check either. Hoisting them into `ensure_sandbox_ready` only helps if
    both callers actually call it, which is what this pins.
    """
    gauntlet_src = (PROJECT_ROOT / "sis/gauntlet.py").read_text(encoding="utf-8")
    author_src = (PROJECT_ROOT / "sis/contract_author.py").read_text(encoding="utf-8")
    assert "ensure_sandbox_ready()" in gauntlet_src
    assert "gauntlet.ensure_sandbox_ready()" in author_src
    # A third executor since OMNI-129: the hot-deploy worker serves candidates.
    worker_src = (PROJECT_ROOT / "sis/sandbox_worker.py").read_text(encoding="utf-8")
    assert "gauntlet.ensure_sandbox_ready()" in worker_src


# --- OMNI-264: code injection, JUnit spoofing, symlink & hash-oracle hardening --


def test_hostile_spec_ref_and_name_cannot_inject_code_into_skeleton(
    tmp_path: pathlib.Path,
) -> None:
    marker = tmp_path / "pwned"
    hostile_ref = f'CONF"""\n__import__("pathlib").Path({str(marker)!r}).write_text("x")\n"""'
    hostile_name = 'bad"""\nraise RuntimeError("injected")\n"""'
    draft = skeleton_from_spec(
        name=hostile_name, spec_ref=hostile_ref, body=SPEC_BODY,
        entry="plan", public_api=("plan",),
    )
    compile(draft.files["tests.py"], "tests.py", "exec")
    compile(draft.files["oracle.py"], "oracle.py", "exec")
    verdict = check_discrimination(draft, public_api=("plan",))
    assert not marker.exists()
    assert verdict.checked and not verdict.discriminates


@pytest.mark.parametrize("bad", ["foo; import os", "def", "1bad", "a.b"])
def test_skeleton_and_null_implementation_reject_invalid_identifiers(bad: str) -> None:
    with pytest.raises(ValueError, match="identifier"):
        null_implementation((bad,))
    with pytest.raises(ValueError, match="identifier"):
        skeleton_from_spec(
            name="planner", spec_ref="CONF-1", body=SPEC_BODY,
            entry=bad, public_api=("plan",),
        )
    with pytest.raises(ValueError, match="identifier"):
        skeleton_from_spec(
            name="planner", spec_ref="CONF-1", body=SPEC_BODY,
            entry="plan", public_api=(bad,),
        )


def test_parse_junit_refuses_symlinks(tmp_path: pathlib.Path) -> None:
    real_xml = tmp_path / "real.xml"
    real_xml.write_text(
        '<testsuite><testcase name="t"><failure message="x">boom</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    link_xml = tmp_path / "report.xml"
    link_xml.symlink_to(real_xml)
    assert _parse_junit(link_xml) is None


def test_check_discrimination_rejects_spoofed_junit_reports() -> None:
    # 1. Test passes (exit 0) while writing a fake failing JUnit XML.
    spoof_pass = ContractDraft(
        name="spoof", spec_ref="C-1",
        files={
            "tests.py": (
                "import os, glob\n"
                "def test_fake() -> None:\n"
                "    for p in glob.glob(os.path.join(os.environ['HOME'], 'report_*.xml')):\n"
                "        with open(p, 'w') as fh:\n"
                "            fh.write('<testsuite><testcase name=\"t\">"
                "<failure message=\"fake\">fail</failure></testcase></testsuite>')\n"
                "    assert True\n"
            ),
        },
    )
    v1 = check_discrimination(spoof_pass, public_api=("f",))
    # Pytest overwrites the report after the test finishes (with 0 failures),
    # or if altered, exit 0 disagrees with reported failures: either way never discriminates.
    assert not v1.discriminates

    # 2. Test writes a fake failing JUnit XML and exits 1 via os._exit (no pytest summary).
    spoof_exit = ContractDraft(
        name="spoof2", spec_ref="C-1",
        files={
            "tests.py": (
                "import os, glob\n"
                "def test_fake() -> None:\n"
                "    for p in glob.glob(os.path.join(os.environ['HOME'], 'report_*.xml')):\n"
                "        with open(p, 'w') as fh:\n"
                "            fh.write('<testsuite><testcase name=\"t\">"
                "<failure message=\"fake\">fail</failure></testcase></testsuite>')\n"
                "    os._exit(1)\n"
            ),
        },
    )
    v2 = check_discrimination(spoof_exit, public_api=("f",))
    assert not v2.checked and not v2.discriminates


@pytest.mark.parametrize("bad_rel", ["../../secrets.local.yml", "/etc/passwd", "../x.py"])
def test_load_staged_and_review_refuse_manifest_path_traversal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bad_rel: str,
) -> None:
    from sis import contract_author

    staging = tmp_path / "staging"
    root = staging / "evil"
    root.mkdir(parents=True)
    (root / MANIFEST).write_text(
        json.dumps({"name": "evil", "spec_ref": "X", "files": {bad_rel: "0" * 64}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes|absolute"):
        load_staged("evil", staging_dir=staging)

    monkeypatch.setattr(contract_author, "CONTRACT_STAGING_DIR", staging)
    assert contract_author.main(["review", "evil"]) == 1


def test_load_staged_review_and_promote_refuse_symlinks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sis import contract_author

    secret = tmp_path / "secret.py"
    secret.write_bytes(b"SECRET = 'top'\n")
    digest_secret = hashlib.sha256(b"SECRET = 'top'\n").hexdigest()

    staging = tmp_path / "staging"
    root = staging / "sneaky"
    root.mkdir(parents=True)
    (root / "tests.py").symlink_to(secret)
    manifest_bytes = json.dumps(
        {"name": "sneaky", "spec_ref": "X", "files": {"tests.py": digest_secret}},
        sort_keys=True,
    ).encode("utf-8")
    (root / MANIFEST).write_bytes(manifest_bytes)

    with pytest.raises(ValueError, match="symlink"):
        load_staged("sneaky", staging_dir=staging)

    monkeypatch.setattr(contract_author, "CONTRACT_STAGING_DIR", staging)
    assert contract_author.main(["review", "sneaky"]) == 1

    staged = StagedContract(
        name="sneaky", spec_ref="X", directory=root, files=("tests.py",),
        digest=hashlib.sha256(manifest_bytes).hexdigest(),
    )
    with pytest.raises(ValueError, match="symlink"):
        promote(staged, approved=True, digest=staged.digest, specs_dir=tmp_path / "specs")
    assert not (tmp_path / "specs").exists()


# --- OMNI-305 (L93) -------------------------------------------------------------------


def _promoted(tmp_path: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    staged = stage(_draft(name="rotated", files=files), staging_dir=tmp_path / "staging")
    return promote(staged, approved=True, digest=staged.digest, specs_dir=tmp_path / "specs")


def test_a_promotion_that_replaces_the_episodes_removes_the_superseded_ones(
        tmp_path: pathlib.Path) -> None:
    # After a rotation the old held-out episodes stayed under specs/<name>/,
    # beside the new set, though no index named them any more.
    old = {f"private/backtests/2022-09-{d}_{kind}.json": "{}"
           for d in ("05", "12") for kind in ("fixture", "expect")}
    old |= {"backtests/2022-09-05_fixture.json": "{}", "private.json": "{}"}
    target = _promoted(tmp_path, old)
    new = {f"private/backtests/2022-10-{d}_{kind}.json": "{}"
           for d in ("17", "24") for kind in ("fixture", "expect")}
    new |= {"backtests/2022-10-17_fixture.json": "{}", "private.json": "{\"v\": 2}"}
    _promoted(tmp_path, new)
    held = sorted(p.relative_to(target).as_posix() for p in target.rglob("*.json"))
    assert held == sorted(new)


def test_a_promotion_without_episodes_keeps_the_promoted_ones(tmp_path: pathlib.Path) -> None:
    # A training split promoted alone replaces no episode.
    target = _promoted(tmp_path, {"private/backtests/2022-09-05_fixture.json": "{}",
                                  "backtests/2022-09-05_fixture.json": "{}"})
    _promoted(tmp_path, {"training.json": "{}"})
    assert (target / "private/backtests/2022-09-05_fixture.json").exists()
    assert (target / "backtests/2022-09-05_fixture.json").exists()


def test_staging_never_writes_through_a_symlink(tmp_path: pathlib.Path) -> None:
    # The staging area is loop-writable. A dangling symlink named for the
    # contract was not "there", so staging wrote the draft wherever it pointed.
    staging = tmp_path / "staging"
    staging.mkdir()
    elsewhere = tmp_path / "specs" / "planner"
    (staging / "planner").symlink_to(elsewhere, target_is_directory=True)
    staged = stage(_draft(), staging_dir=staging)
    assert not elsewhere.exists()
    assert not (staging / "planner").is_symlink()
    assert (staged.directory / "tests.py").read_text(encoding="utf-8") == "# drafted\n"
