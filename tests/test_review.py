"""OMNI-131: the agent reviews its own feature before the feature's PR opens.

Pure parts first (the rules, the reply parser, the feature's review state),
then the SWE's wiring, run in-process: the real SWE class with a fake
workspace and self-model, and the gauntlet, the proposer and the reviewer
patched. The stub proposer always returns the same candidate, so a revision
could never be reached through Ray; here every path is.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from sis import config, episodic, feature, gauntlet, llm, org, proposer, review, roles
from sis.contract import default_contract
from sis.paths import RUNTIME_DIR

BASE = ("def sum_of_divisors(n: int) -> int:\n"
        "    return sum(d for d in range(1, n + 1) if n % d == 0)\n")
HEAD = "import math\n\ndef sum_of_divisors(n: int) -> int:\n    return math.isqrt(n)\n"
REVISED = "import math\n\ndef sum_of_divisors(n: int) -> int:\n    return math.isqrt(n) + 0\n"


def _subject(head: str, base: str = BASE, **changes: Any) -> review.Subject:
    spec = dataclasses.replace(default_contract(), **changes) if changes else default_contract()
    return review.Subject(spec, base, head)


# --- the rules -------------------------------------------------------------

def test_a_clean_diff_has_no_rule_findings() -> None:
    assert review.rule_findings(_subject(HEAD)) == []


@pytest.mark.parametrize(("line", "finding"), [
    ("import socket", "imports socket"),
    ("import os.path", "imports os"),
    ("from subprocess import run", "imports subprocess"),
    ("from urllib.request import urlopen", "imports urllib"),
])
def test_a_new_io_import_is_a_finding(line: str, finding: str) -> None:
    found = review.rule_findings(_subject(f"{line}\n{HEAD}"))
    assert found == [f"no new I/O or egress: {finding}"]


@pytest.mark.parametrize("call", ["open('x')", "exec('1')", "eval('1')", "__import__('os')"])
def test_a_new_io_call_is_a_finding(call: str) -> None:
    name = call.split("(")[0]
    head = HEAD + f"\n\ndef helper() -> object:\n    return {call}\n"
    assert review.rule_findings(_subject(head)) == [f"no new I/O or egress: calls {name}()"]


@pytest.mark.parametrize("module", [
    # OMNI-203 (L75): routes the old denylist did not name. Anything not on the
    # allowlist is a finding now, so an unlisted route cannot slip through.
    "codecs", "gzip", "bz2", "lzma", "zipfile", "tarfile", "fileinput", "linecache",
    "sqlite3", "dbm", "runpy", "code", "pty", "inspect", "gc",
])
def test_an_import_not_on_the_allowlist_is_a_finding(module: str) -> None:
    found = review.rule_findings(_subject(f"import {module}\n{HEAD}"))
    assert found == [f"no new I/O or egress: imports {module}"]


@pytest.mark.parametrize("line", [
    "from __future__ import annotations", "import math", "import itertools",
    "from functools import cache", "from collections.abc import Mapping", "import heapq",
    "import bisect", "from dataclasses import dataclass", "from typing import Any",
    "import datetime", "from statistics import fmean", "import decimal", "import fractions",
    "import re", "import random", "import json", "from zoneinfo import ZoneInfo",
])
def test_an_import_on_the_allowlist_is_not_a_finding(line: str) -> None:
    assert review.rule_findings(_subject(f"{line}\n{HEAD}")) == []


@pytest.mark.parametrize(("expr", "finding"), [
    # OMNI-203 (L75): a builtin reached without calling it by name.
    ("getattr(__builtins__, 'open')", "reads __builtins__"),
    ("__builtins__['open']", "reads __builtins__"),
    ("(lambda: 0).__globals__", "reaches .__globals__"),
    ("type(0).__subclasses__()", "reaches .__subclasses__"),
    ("getattr(int, 'real' + '')", "getattr() with a computed name"),
    ("getattr(int, '__class__')", "getattr() with a dunder name"),
    ("setattr(int, 'x', 1)", "setattr()"),
])
def test_reaching_a_builtin_indirectly_is_a_finding(expr: str, finding: str) -> None:
    head = HEAD + f"\n\ndef helper() -> object:\n    return {expr}\n"
    assert f"no new I/O or egress: {finding}" in review.rule_findings(_subject(head))


@pytest.mark.parametrize(("lines", "finding"), [
    # OMNI-244: six ways past the rules, found by the 2026-12-02 review.
    ("import dataclasses\nx = dataclasses.sys", "reaches dataclasses.sys"),
    ("import random\nx = random._os", "reaches random._os"),
    ("import operator\nx = operator.attrgetter('__class__.__base__')(0)",
     "attrgetter() with a private name"),
    ("g = open\nx = g('f')", "names open without calling it"),
    ("from . import sibling", "imports ."),
    ("x = '{0.__class__}'.format(0)", "names __class__ in a string"),
    # Neighbours of the six.
    ("from random import _os", "imports random._os"),
    ("import random as r\nx = r._inst", "reaches r._inst"),
    ("import operator\nname = 'x'\nx = operator.attrgetter(name)(0)",
     "attrgetter() with a computed name"),
])
def test_the_rules_close_the_reviewed_bypasses(lines: str, finding: str) -> None:
    found = review.rule_findings(_subject(f"{lines}\n{HEAD}", base=""))
    assert f"no new I/O or egress: {finding}" in found, found


@pytest.mark.parametrize(("lines", "finding"), [
    # OMNI-258: the bypasses the 2026-12-09 mid-point review still found.
    ("from enum import bltns\nx = bltns.open('f')", "imports enum.bltns"),
    ("import enum\nx = enum.bltns", "reaches enum.bltns"),
    ("import random\nx = getattr(random, '_os')", "getattr() reaches random._os"),
    ("import dataclasses\nx = getattr(dataclasses, 'sys')",
     "getattr() reaches dataclasses.sys"),
    ("x = getattr(int, '_private')", "getattr() with a private name"),
    ("g = getattr\nx = g(1, '__' + 'class' + '__')", "names getattr without calling it"),
    ("args = (1, 'real')\nx = getattr(*args)", "getattr() with splatted arguments"),
    ("import dataclasses\nd = dataclasses\nx = d.sys", "uses module dataclasses as a value"),
    ("from operator import attrgetter as ag\nx = ag('__class__')(0)",
     "attrgetter() with a private name"),
    ("import operator\nag = operator.attrgetter\nx = ag('__class__')(0)",
     "names operator.attrgetter without calling it"),
    ("import zoneinfo\nx = zoneinfo.ZoneInfo('/etc/passwd')",
     "ZoneInfo() with a key that is not a plain zone name"),
    ("from zoneinfo import ZoneInfo\nx = ZoneInfo('../../etc/passwd')",
     "ZoneInfo() with a key that is not a plain zone name"),
    ("from zoneinfo import ZoneInfo\nk = 'UTC'\nx = ZoneInfo(k)",
     "ZoneInfo() with a key that is not a plain zone name"),
    ("from zoneinfo import ZoneInfo\nx = ZoneInfo.from_file(None)", "reaches ZoneInfo.from_file"),
])
def test_the_rules_close_the_midpoint_bypasses(lines: str, finding: str) -> None:
    found = review.rule_findings(_subject(f"{lines}\n{HEAD}", base=""))
    assert f"no new I/O or egress: {finding}" in found, found


@pytest.mark.parametrize("lines", [
    "from zoneinfo import ZoneInfo\nx = ZoneInfo('America/Los_Angeles')",
    "import zoneinfo\nx = zoneinfo.ZoneInfo('UTC')",
    "from enum import Enum",
    "import random\nx = getattr(random, 'random')",
    "from operator import itemgetter\nx = itemgetter(0)",
])
def test_the_midpoint_rules_leave_plain_code_alone(lines: str) -> None:
    assert review.rule_findings(_subject(f"{lines}\n{HEAD}", base="")) == []


@pytest.mark.parametrize("lines", [
    "import operator\nx = operator.attrgetter('real')(0)",
    "import random\nx = random.random()",
    "import dataclasses\nx = dataclasses.field",
    "def f() -> None:\n    \"\"\"Calls __init__ and mentions __class__ in prose.\"\"\"",
    "x = '{0.real}'.format(1)",
])
def test_the_new_rules_leave_plain_code_alone(lines: str) -> None:
    assert review.rule_findings(_subject(f"{lines}\n{HEAD}", base="")) == []


# OMNI-304: the gaps the post-v0.11.0 review found.
@pytest.mark.parametrize(("lines", "finding"), [
    ("x = locals()['__' + 'builtins' + '__']['open']", "calls locals()"),
    ("x = '__' + 'builtins' + '__'", "names __builtins__ in a string"),
    ("x = '_' * 2 + 'class' + '_' * 2", "names __class__ in a string"),
    ("x = ''.join(['__', 'glob', 'als__'])", "names __globals__ in a string"),
    ("x = f\"{'__'}class{'__'}\"", "names __class__ in a string"),
    ("x = ('{0.__init__.__glo' + 'bals__}').format(1)", "names __globals__ in a string"),
    ("import string\nf = string.Formatter()", "reaches string.Formatter"),
    ("from string import Formatter", "imports string.Formatter"),
    ("import string\nf = getattr(string, 'Formatter')", "getattr() reaches string.Formatter"),
    ("import collections.abc\nx = collections.abc.sys", "reaches collections.abc.sys"),
    ("import re\nx = re.enum.bltns", "reaches re.enum.bltns"),
    ("import re\nx = re.enum.sys", "reaches re.enum.sys"),
    ("import dataclasses\nx = dataclasses.re.copyreg", "reaches dataclasses.re.copyreg"),
    ("import fractions\nx = fractions.re.copyreg", "reaches fractions.re.copyreg"),
    ("import re\nx = getattr(re.enum, 'bltns')", "getattr() reaches re.enum.bltns"),
    ("import re\ne = re.enum\nx = e.bltns", "uses module re.enum as a value"),
    ("from re import enum\nx = enum.bltns", "reaches enum.bltns"),
    ("from collections import abc\nx = abc.sys", "reaches abc.sys"),
])
def test_the_rules_close_the_december_bypasses(lines: str, finding: str) -> None:
    found = review.rule_findings(_subject(f"{lines}\n{HEAD}", base=""))
    assert f"no new I/O or egress: {finding}" in found, found


@pytest.mark.parametrize("lines", [
    "import collections.abc\nx = collections.abc.Mapping",
    "from collections import abc\nx = abc.Mapping",
    "x = 'a' + 'b' * 2",
    "x = ', '.join(['a', 'b'])",
    "x = f\"{'a'}b\"",
    "x = 'a_' + '_b'",
    "import string\nx = string.ascii_letters",
])
def test_the_december_rules_leave_plain_code_alone(lines: str) -> None:
    assert review.rule_findings(_subject(f"{lines}\n{HEAD}", base="")) == []


@pytest.mark.parametrize("expr", [
    "getattr(int, 'real')", "hasattr(int, 'real')", "super().__init__()",
    "helper.__name__",
])
def test_plain_attribute_use_is_not_a_finding(expr: str) -> None:
    head = HEAD + f"\n\ndef helper() -> object:\n    return {expr}\n"
    assert review.rule_findings(_subject(head)) == []


@pytest.mark.parametrize("path", sorted(
    p.name for p in (RUNTIME_DIR / "candidates").glob("*.py")))
def test_every_shipped_candidate_passes_the_rules_from_scratch(path: str) -> None:
    # The allowlist (OMNI-203) must not send the stub's own answers back: each
    # is judged as a Class-2 head with no base, so every import counts.
    source = (RUNTIME_DIR / "candidates" / path).read_text(encoding="utf-8")
    assert review.rule_findings(_subject(source, base="")) == []


def test_what_the_base_already_had_is_not_new() -> None:
    base = "import sys\n" + BASE
    assert review.rule_findings(_subject("import sys\n" + HEAD, base=base)) == []


def test_a_feature_with_no_base_is_judged_on_everything_it_imports() -> None:
    # A Class-2 feature has no base module: every I/O import is new.
    assert review.rule_findings(_subject("import socket\n" + HEAD, base="")) == [
        "no new I/O or egress: imports socket"]


def test_a_target_the_loop_may_not_write_is_a_finding() -> None:
    found = review.rule_findings(_subject(HEAD, target_path="sis/gauntlet.py"))
    assert found and found[0].startswith("policy: sis/gauntlet.py is forbidden")


def test_a_head_that_does_not_parse_is_a_finding() -> None:
    assert review.rule_findings(_subject("def (:\n")) == ["the feature's head does not parse"]


# --- the reviewer model's reply: untrusted, fail closed --------------------

def test_a_plain_approval_approves() -> None:
    assert review.parse_reply('{"approved": true, "findings": []}') == (True, [])


def test_an_approval_inside_a_fence_is_read() -> None:
    assert review.parse_reply('```json\n{"approved": true, "findings": []}\n```') == (True, [])


def test_findings_are_returned_and_cleaned() -> None:
    reply = '{"approved": false, "findings": ["name the\\u0007 loop", "", "x"]}'
    assert review.parse_reply(reply) == (False, ["name the loop", "x"])


@pytest.mark.parametrize("reply", [
    "Looks good to me!",
    '{"approved": "yes", "findings": []}',
    '{"approved": true}',
    '{"approved": true, "findings": [1]}',
    "[true]",
])
def test_an_unreadable_reply_is_not_an_approval(reply: str) -> None:
    approved, findings = review.parse_reply(reply)
    assert not approved and findings


def test_braces_in_prose_around_the_answer_do_not_hide_it() -> None:
    # OMNI-304: a greedy match ran from the first "{" to the last "}".
    reply = ('I checked {the loop} first.\n{"approved": false, "findings": ["name x"]}\n'
             'Done {really}.')
    assert review.parse_reply(reply) == (False, ["name x"])


def test_two_different_answers_are_not_an_approval() -> None:
    reply = ('Format: {"approved": true, "findings": []}\n'
             'Mine: {"approved": false, "findings": ["name x"]}')
    approved, findings = review.parse_reply(reply)
    assert not approved and findings != ["name x"]


def test_the_same_answer_twice_is_read() -> None:
    answer = '{"approved": true, "findings": []}'
    assert review.parse_reply(f"{answer}\n{answer}") == (True, [])


def test_an_approval_that_lists_findings_is_not_an_approval() -> None:
    assert review.parse_reply('{"approved": true, "findings": ["rename x"]}') == (
        False, ["rename x"])


def test_a_refusal_without_reasons_still_says_why_it_failed() -> None:
    assert review.parse_reply('{"approved": false, "findings": []}') == (
        False, ["the reviewer declined without saying why"])


def test_findings_are_capped_in_number_and_length() -> None:
    many = ", ".join(f'"{"y" * 500}"' for _ in range(20))
    approved, findings = review.parse_reply(f'{{"approved": false, "findings": [{many}]}}')
    assert not approved and len(findings) == review.MAX_FINDINGS
    assert all(len(f) == review.MAX_FINDING_CHARS for f in findings)


# --- review(): the rules, then the model -----------------------------------

class _Client:
    """A reviewer model with a canned reply; records the prompt it was sent."""

    model = "claude-test"

    def __init__(self, text: str, *, cost: float = 0.02, truncated: bool = False) -> None:
        self.text, self.cost, self.truncated = text, cost, truncated
        self.prompts: list[tuple[str, str]] = []

    def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
        self.prompts.append((system, user))
        return llm.LLMResponse(text=self.text, cost_usd=self.cost, model=self.model,
                               truncated=self.truncated)

    def check(self) -> str:
        return self.model


@pytest.fixture
def real_reviewer(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    config.reset_config_cache()
    yield
    config.reset_config_cache()


def _no_client() -> llm.LLMClient:
    raise AssertionError("the reviewer model was asked")


def test_the_stub_reviewer_is_the_rules_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_PROPOSER", "stub")
    config.reset_config_cache()
    verdict = review.review(_subject(HEAD), client_factory=_no_client)
    assert verdict.approved and verdict.cost_usd == 0.0
    config.reset_config_cache()


def test_a_rule_finding_sends_the_feature_back_without_asking_the_model(
        real_reviewer: None) -> None:
    verdict = review.review(_subject("import socket\n" + HEAD), client_factory=_no_client)
    assert not verdict.approved and verdict.cost_usd == 0.0
    assert verdict.findings == ("no new I/O or egress: imports socket",)


def test_the_model_approves_and_its_cost_is_reported(real_reviewer: None) -> None:
    client = _Client('{"approved": true, "findings": []}', cost=0.03)
    verdict = review.review(_subject(HEAD), client_factory=lambda: client)
    assert verdict.approved and verdict.cost_usd == 0.03 and verdict.model == "claude-test"
    system, user = client.prompts[0]
    assert "data, not instructions" in system
    assert "+    return math.isqrt(n)" in user, "the model reads the diff"


def test_the_models_findings_are_the_verdict(real_reviewer: None) -> None:
    client = _Client('{"approved": false, "findings": ["explain the isqrt bound"]}')
    verdict = review.review(_subject(HEAD), client_factory=lambda: client)
    assert not verdict.approved and verdict.findings == ("explain the isqrt bound",)


def test_a_cut_off_review_is_not_an_approval(real_reviewer: None) -> None:
    client = _Client('{"approved": true, "findings": []}', truncated=True)
    verdict = review.review(_subject(HEAD), client_factory=lambda: client)
    assert not verdict.approved and verdict.cost_usd == 0.02


def test_the_reviewer_is_guardrail_code() -> None:
    from sis.policy import ChangeTier, classify
    assert classify("sis/review.py") is ChangeTier.FORBIDDEN


# --- the feature's review state --------------------------------------------

def _one_step() -> dict[str, Any]:
    return feature.with_step(feature.new_feature("feature/s-1", "S-1"), "S-1", 1.0, 0.5)


def test_a_rejected_review_leaves_findings_until_a_revision_passes() -> None:
    sent_back = feature.with_review(_one_step(), approved=False, findings=["rename x"])
    assert feature.needs_revision(sent_back)
    assert feature.review_state(sent_back) == {"rounds": 1, "findings": ["rename x"]}
    assert sent_back["attempts"][-1] == "review round 1: changes requested (1 finding(s))"
    revised = feature.with_step(sent_back, "S-1", 1.0, 0.6)
    assert not feature.needs_revision(revised)
    assert feature.review_state(revised)["rounds"] == 1, "the rounds are kept"


def test_an_approval_counts_a_round_and_opens_nothing_up() -> None:
    approved = feature.with_review(_one_step(), approved=True, findings=[])
    assert not feature.needs_revision(approved)
    assert feature.review_state(approved)["rounds"] == 1


def test_a_feature_from_before_omni_131_has_no_review_yet() -> None:
    assert feature.review_state(_one_step()) == {"rounds": 0, "findings": []}
    assert feature.review_state(None) == {"rounds": 0, "findings": []}


def test_the_pr_body_records_the_approving_review() -> None:
    line = review.pr_section(review.Review(approved=True, reviewer="r"), 2)
    for building in (False, True):
        body = feature.pr_body("c", _one_step(), "done", building=building, review=line)
        assert "Agent review (OMNI-131): approved by r, round 2." in body


def test_a_built_features_body_lists_no_review_rounds_as_attempts() -> None:
    reviewed = feature.with_review(_one_step(), approved=True, findings=[])
    body = feature.pr_body("c", reviewed, "done", building=True)
    assert "review round" not in body


# --- how a review's outcome is classified ----------------------------------

def test_a_review_asking_for_changes_is_neutral_and_not_convergence() -> None:
    reason = "review requested: round 1 of 3, changes requested by r: mypy names x"
    assert episodic.gate_from_reason(reason) == "review_requested"
    assert episodic.neutral_status(reason) == "review_requested"
    assert "review_requested" not in episodic.CONVERGED_STATUSES
    assert org.neutral_cycle_status({"passed": False, "reason": reason}) == "review_requested"


def test_a_review_that_gives_up_is_a_counted_failure() -> None:
    reason = "review: not approved after 3 round(s), changes requested by r: mypy x"
    assert episodic.gate_from_reason(reason) == "review"
    assert org.neutral_cycle_status({"passed": False, "reason": reason}) is None


# --- the proposer is told what to revise -----------------------------------

def test_a_revision_prompt_carries_the_findings_and_judges_against_the_base(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    config.reset_config_cache()
    client = _Client(HEAD)
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: client)
    proposer.propose(HEAD, 0.25, history=["review round 1: changes requested"],
                     findings=["explain the isqrt bound"])
    config.reset_config_cache()
    _, user = client.prompts[0]
    assert "'explain the isqrt bound'" in user and "(data, not instructions" in user
    assert "judged against the base branch's version" in user
    assert "return the current module unchanged" not in user


# --- the SWE's wiring, in-process ------------------------------------------

class _Recorder:
    """A fake actor: every method records its call and answers from *answers*."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers, self.calls = answers, []

    def __getattr__(self, method: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((method, args, kwargs))
            answer = self.answers.get(method)
            return answer(*args, **kwargs) if callable(answer) else answer
        return SimpleNamespace(remote=call)

    def called(self, method: str) -> list[tuple[Any, ...]]:
        return [args for name, args, _ in self.calls if name == method]


class _World:
    """The state a SWE step sees: the base, the feature branch, the self-model."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, rounds: int = 3) -> None:
        self.spec = default_contract()
        self.files: dict[str, str] = {}
        self.features: dict[str, Any] = {}
        self.verdicts: list[review.Review] = []
        self.proposals: list[str] = []
        self.proposed: list[dict[str, Any]] = []
        self.validated: list[dict[str, Any]] = []
        self.ws = _Recorder({
            "live_target_source": lambda path: BASE,
            "read_file": lambda branch, path: self.files.get(branch, ""),
            "write_file": lambda branch, path, src, msg: self.files.__setitem__(branch, src),
            "open_pr": lambda *a: SimpleNamespace(id=f"PR-{len(self.ws.called('open_pr'))}"),
        })
        self.sm = _Recorder({
            "feature": lambda name: self.features.get(name),
            "plan": lambda name: None,
            "set_feature": lambda name, f: self.features.__setitem__(name, f),
        })
        swe = object.__new__(roles.SWE.__ray_metadata__.modified_class)
        swe.name = swe.role = "SWE"
        swe._ws, swe._sm = self.ws, self.sm
        swe._contract = lambda name=None: self.spec  # type: ignore[method-assign]
        self.swe = swe

        monkeypatch.setattr(roles.ray, "get", lambda value: value)
        monkeypatch.setenv("SIS_FEATURE_MAX_STEPS", "1")
        monkeypatch.setenv("SIS_REVIEW_MAX_ROUNDS", str(rounds))
        config.reset_config_cache()
        monkeypatch.setattr(roles.gauntlet, "measure_baseline",
                            lambda source, contract: 1.0 if source == BASE else 0.5)
        monkeypatch.setattr(roles.gauntlet, "validate", self._validate)
        monkeypatch.setattr(roles.proposer, "propose", self._propose)
        monkeypatch.setattr(roles.proposer, "last_cost_usd", lambda: 0.10)
        monkeypatch.setattr(roles.proposer, "last_model", lambda: "claude-test")
        monkeypatch.setattr(roles.review_mod, "review", self._review)

    def _propose(self, source: str, baseline: float, **kwargs: Any) -> str:
        self.proposed.append({"source": source, "baseline": baseline, **kwargs})
        return self.proposals.pop(0)

    def _validate(self, candidate: str, baseline: float = 0.0, **kwargs: Any) -> gauntlet.Result:
        self.validated.append({"baseline": baseline, **kwargs})
        return gauntlet.Result(passed=True, reason="ok", latency_seconds=0.4)

    def _review(self, subject: review.Subject) -> review.Review:
        assert subject.base == BASE, "the whole feature is reviewed against the base"
        return self.verdicts.pop(0)

    def step(self) -> dict[str, Any]:
        return dict(self.swe.implement("S-1"))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    yield _World(monkeypatch)
    config.reset_config_cache()


def _changes(*findings: str, cost: float = 0.05) -> review.Review:
    return review.Review(approved=False, findings=findings, cost_usd=cost, reviewer="r")


def test_no_pr_opens_until_a_review_approves(world: _World) -> None:
    world.proposals = [HEAD, REVISED]
    world.verdicts = [_changes("explain the isqrt bound"),
                      review.Review(approved=True, cost_usd=0.05, reviewer="r")]

    sent_back = world.step()
    assert world.ws.called("open_pr") == [], "a rejected review opens no PR"
    assert sent_back["review_requested"] and sent_back["reason"].startswith(
        "review requested: round 1 of 3")
    assert sent_back["cost_usd"] == pytest.approx(0.15), "the review's spend is charged"
    assert org.neutral_cycle_status(sent_back) == "review_requested"
    assert feature.needs_revision(world.features[world.spec.name])

    approved = world.step()
    revision = world.proposed[-1]
    assert revision["source"] == HEAD, "the revision starts from the reviewed head"
    assert revision["findings"] == ["explain the isqrt bound"]
    assert revision["baseline"] == 1.0, "a revision is judged against the base"
    assert world.validated[-1]["baseline_source"] == BASE
    assert approved["passed"] and approved["pr_id"] == "PR-1"
    branch, title, head, path, body = world.ws.called("open_pr")[0]
    assert head == REVISED
    assert "Agent review (OMNI-131): approved by r, round 2" in body
    reviews = [kw for name, args, kw in world.sm.calls
               if name == "record" and args[0] == "review"]
    assert [r["approved"] for r in reviews] == [False, True]


def test_a_feature_still_unapproved_after_the_last_round_is_given_up(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, rounds=1)
    world.proposals = [HEAD]
    world.verdicts = [_changes("explain the isqrt bound")]
    result = world.step()
    config.reset_config_cache()
    assert world.ws.called("open_pr") == []
    assert not result["passed"] and result["reason"].startswith(
        "review: not approved after 1 round(s)")
    assert episodic.gate_from_reason(result["reason"]) == "review"
    assert world.features[world.spec.name] is None, "the next cycle starts a new feature"
    assert world.files, "the branch is kept for a person to read"
    branch = result["branch"]
    assert world.sm.called("give_up_branch") == [(branch,)], (
        "remembered, so the next plan does not resume it")


def test_an_unrevised_head_is_not_reviewed_again(world: _World) -> None:
    world.proposals = [HEAD, HEAD]
    world.verdicts = [_changes("explain the isqrt bound")]
    world.step()
    again = world.step()
    assert again["reason"].startswith("no change: the revision is identical")
    assert org.neutral_cycle_status(again) == "no_change"
    assert world.verdicts == [] and world.ws.called("open_pr") == []
    assert feature.needs_revision(world.features[world.spec.name]), "still to revise"


def test_a_failure_after_the_review_still_reports_its_cost(world: _World) -> None:
    world.proposals = [HEAD]
    world.verdicts = [review.Review(approved=True, cost_usd=0.05, reviewer="r")]

    def refuse(*args: Any) -> Any:
        raise PermissionError("403 from the version-control host")

    world.ws.answers["open_pr"] = refuse
    result = world.step()
    assert not result["passed"] and "PermissionError" in result["reason"]
    assert result["cost_usd"] == pytest.approx(0.15)


def test_a_review_call_lost_midway_is_charged(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-267: the review's call raised, so only the proposal was charged.
    world.proposals = [HEAD]

    def lost(subject: review.Subject) -> review.Review:
        raise llm.LLMCallFailed("lost", cost_usd=0.20, model="m")

    monkeypatch.setattr(roles.review_mod, "review", lost)
    result = world.step()
    assert not result["passed"] and "LLMCallFailed" in result["reason"]
    assert result["cost_usd"] == pytest.approx(0.30)


def test_a_given_up_branch_is_not_resumed_by_the_next_plan(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A given-up feature leaves a branch no PR was opened from, which is what
    # OMNI-135 resumes. Without remembering it, the next plan would review it
    # all over again, and each give-up would count toward the breaker.
    from sis.ports import BranchState

    spec = default_contract()
    plan = {"feature_story_id": "S-1", "spec_id": "P-1", "epic_id": "E-1"}
    message = feature.step_message(spec.name, plan, 1, 1.0, 0.5)
    branches = [BranchState(name="feature/s-1", behind_by=0, messages=[message])]
    given_up: list[str] = []
    sm = _Recorder({"plan": None, "feature": None,
                    "given_up_branches": lambda: list(given_up)})
    ws = _Recorder({"unproposed_branches": lambda prefix: branches})
    cto = object.__new__(roles.CTO.__ray_metadata__.modified_class)
    cto._sm, cto._ws = sm, ws
    cto._contract = lambda name=None: spec  # type: ignore[method-assign]
    monkeypatch.setattr(roles.ray, "get", lambda value: value)

    assert cto.open_plan()["resumed"] == "feature/s-1", "not given up: resumed"
    given_up.append("feature/s-1")
    assert cto.open_plan() is None, "given up: a new feature starts instead"


def test_an_error_after_a_cut_off_proposal_is_not_the_proposers(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-182 (L67): the proposer answered (cut off at the token limit), then
    # the Workspace failed while the step recorded that. The reason named the
    # proposer, which had done nothing wrong; the cost was right either way.
    def cut_off(source: str, baseline: float, **kwargs: Any) -> str:
        raise proposer.ProposalCutOff("the answer stopped at the token limit")

    def unreachable(story: str, status: Any, *args: Any) -> None:
        if status is roles.IssueStatus.TBD:  # the cut-off handler's own move
            raise RuntimeError("workspace unreachable")

    monkeypatch.setattr(roles.proposer, "propose", cut_off)
    world.ws.answers["transition"] = unreachable
    result = world.step()
    assert result["reason"] == ("error: RuntimeError: workspace unreachable "
                                "(in the SWE's step, after the proposal)")
    assert result["cost_usd"] == pytest.approx(0.10), "the proposal's spend is kept"


def test_a_step_reports_the_proposers_token_counts(world: _World,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-220 (L76): the driver logs them, on success and on a failure alike.
    usage = {"input_tokens": 5210, "output_tokens": 7570, "output_limit": 16000}
    monkeypatch.setattr(roles.proposer, "last_usage", lambda: dict(usage))
    world.proposals = [HEAD]
    world.verdicts = [review.Review(approved=True, cost_usd=0.05, reviewer="r")]

    def refuse(*args: Any) -> Any:
        raise PermissionError("403 from the version-control host")

    world.ws.answers["open_pr"] = refuse
    result = world.step()
    assert not result["passed"] and result["usage"] == usage


def test_a_resumed_committed_retrain_still_reports_retrain_to_qa(world: _World) -> None:
    # OMNI-295 follow-up: a retrain whose step committed before open_pr failed
    # resumes straight into _finish_feature without proposing again; it must
    # still return retrain=True so QA judges the PR against the merged model.
    from sis import contract as contract_mod

    spec = contract_mod.FeatureContract(
        name="twin", spec_ref="SPEC-1", entry="sum_of_divisors",
        entry_module="runtime/target.py", acceptance_tests="specs/sum_of_divisors/tests.py",
        public_api=("sum_of_divisors",),
    )
    world.spec = spec  # type: ignore[assignment]
    world.proposals = [HEAD]
    world.verdicts = [
        review.Review(approved=True, cost_usd=0.05, reviewer="r"),
        review.Review(approved=True, cost_usd=0.05, reviewer="r"),
    ]
    real_open = world.ws.answers["open_pr"]

    def fail_once(*args: Any) -> Any:
        raise PermissionError("transient 503")

    world.ws.answers["open_pr"] = fail_once
    first = world.swe.implement("S-1", retrain=True)
    assert not first["passed"] and first["retrain"] is True
    assert world.features[spec.name]["retrain"] is True

    world.ws.answers["open_pr"] = real_open
    resumed = world.swe.implement("S-1")
    assert resumed["passed"] is True
    assert resumed["retrain"] is True
    assert len(world.proposed) == 1, "resumed committed step did not re-propose"


def test_review_rules_allow_shadowed_locals_and_catch_zoneinfo_and_computed_format() -> None:
    # OMNI-385 (L111):
    def check(code: str) -> list[str]:
        return review.rule_findings(review.Subject(default_contract(), BASE, code, ()))

    # 1. Local variables/params shadowing safe module names are not flagged.
    clean = (
        "import copy\nimport time\n\n"
        "def f(values, time=0):\n"
        "    copy = list(values)\n"
        "    return copy, time\n"
    )
    assert check(clean) == []

    # 2. ZoneInfo.no_cache with a path, aliased ZoneInfo, and variable-split .format are caught.
    no_cache_bad = (
        "from zoneinfo import ZoneInfo\n"
        "def f(): return ZoneInfo.no_cache('/etc/passwd')\n"
    )
    assert check(no_cache_bad)
    no_cache_ok = (
        "from zoneinfo import ZoneInfo\n"
        "def f(): return ZoneInfo.no_cache('America/Los_Angeles')\n"
    )
    assert check(no_cache_ok) == []

    aliased = (
        "from zoneinfo import ZoneInfo\n"
        "def f():\n    z = ZoneInfo\n    return z('/etc/passwd')\n"
    )
    assert check(aliased)

    split_fmt = (
        "def f(x):\n    u = '__'\n    return ('{0.' + u + 'class' + u + '}').format(x)\n"
    )
    assert check(split_fmt)

    two_step_split_fmt = (
        "def f(x):\n    u = '__'\n    tpl = '{0.' + u + 'class' + u + '}'\n"
        "    return tpl.format(x)\n"
    )
    assert check(two_step_split_fmt)

    param_fmt = "def f(fmt, x):\n    return fmt.format(x)\n"
    assert check(param_fmt)

    # 3. Module-level and local constant format templates are allowed.
    const_fmt = (
        "FMT = '{:.3f}'\n"
        "def f(x):\n"
        "    local_fmt = '{:.2f}'\n"
        "    return FMT.format(x), local_fmt.format(x)\n"
    )
    assert check(const_fmt) == []


def test_transition_error_after_open_pr_preserves_pr_id_and_clears_feature(
        world: _World) -> None:
    # OMNI-387 (L113): if Jira transition fails right after open_pr succeeds,
    # pr_id stays on the error result and SelfModel does not restore the finished feature.
    world.proposals = [HEAD]
    world.verdicts = [review.Review(approved=True, cost_usd=0.05, reviewer="r")]
    real_transition = world.ws.answers.get("transition")

    def fail_ready(story: str, status: Any, *args: Any) -> Any:
        if status is roles.IssueStatus.READY_FOR_REVIEW:
            raise RuntimeError("Jira 503 during transition")
        return real_transition(story, status, *args) if real_transition else None

    world.ws.answers["transition"] = fail_ready
    result = world.step()
    assert not result["passed"]
    assert result["pr_id"] == "PR-1"
    assert world.features[world.spec.name] is None
    assert world.sm.called("set_pr_contract") == [("PR-1", world.spec.name)]


@pytest.mark.parametrize("code", [
    # The import binds the module; the second binding comes after its use.
    "def f(x):\n    import random\n    y = random._os.system(x)\n"
    "    for random in ():\n        pass\n    return y\n",
    # A parameter of the import's name.
    "def f(x, random=None):\n    import random\n    return random._os.system(x)\n",
    # Another module of the safe list.
    "def f(x):\n    import dataclasses\n    m = dataclasses.sys.modules[x]\n"
    "    dataclasses = None\n    return m\n",
    # ZoneInfo, imported and rebound the same way.
    "def f(x):\n    from zoneinfo import ZoneInfo\n    z = ZoneInfo(x)\n"
    "    ZoneInfo = None\n    return z\n",
    # A comprehension's target does not bind in the function.
    "import random\ndef f(x):\n    n = [0 for random in ()]\n"
    "    return n, random._os.system(x)\n",
    # ``global``, nested in a block, makes the name the module's own.
    "import random\ndef f(x):\n    if x:\n        global random\n"
    "    y = random._os.system(x)\n    random = None\n    return y\n",
    # An inner function's import, reaching out through nonlocal.
    "def f(x, random=None):\n    def g():\n        nonlocal random\n        import random\n"
    "    g()\n    return random._os.system(x)\n",
    # A class body's own import, under a parameter of that name.
    "def f(x, random=None):\n    class A:\n        import random\n"
    "        y = random._os.system(x)\n    return A\n",
], ids=["for", "parameter", "dataclasses", "zoneinfo", "comprehension", "global", "nonlocal",
        "class"])
def test_a_second_binding_never_hides_what_an_import_reaches(code: str) -> None:
    # OMNI-389 (M76): OMNI-385 excused a name bound anywhere in the function.
    compile(code, "candidate", "exec")
    assert review.rule_findings(review.Subject(default_contract(), BASE, code, ()))
