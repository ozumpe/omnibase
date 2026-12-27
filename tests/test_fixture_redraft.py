"""OMNI-215: the weekly box re-drafts an approved fixture, an AWS document signs it,
and only that enters ``specs/`` without a human's review.

The whole chain on a synthetic trace: the job, the signer with a real P-256 key
in place of KMS, and the promotion. No network, no AWS.
"""

from __future__ import annotations

import base64
import copy
import datetime
import functools
import hashlib
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import replace
from types import ModuleType
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sis import contract_author
from sis import fixture_attestation as fa
from sis.adapters_real import EIA_RULES, EIABulk, eia_published
from sis.fixture_builder import FixtureRefused, ReleaseCalendar
from sis.paths import PROJECT_ROOT, SPECS_DIR
from sis.sensor_trace import Fetched, TraceRefused, capture_lines
from tests.test_fixture_builder import (
    CA,
    CA_PRICES,
    FETCHED,
    FRIDAYS,
    MONDAYS,
    SPOT,
    STOCK_LEVELS,
    STOCKS,
    US,
    US_PRICES,
    UTILISATION,
    WEEKDAYS,
    _series,
    _spot_calendar,
)

D = datetime.date.fromisoformat
NAME = "ca_price_wholesale"
RUN = "20261029T200000Z"
LA, SF = "PET.EMM_EPMRR_PTE_Y05LA_DPG.W", "PET.EMM_EPMRR_PTE_Y05SF_DPG.W"
KEY = ec.generate_private_key(ec.SECP256R1())
FIRST_TRAINING = D("2022-01-03")


def _module(path: pathlib.Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rd = _module(PROJECT_ROOT / "scripts" / "redraft_fixture.py")
bf = rd.build_fixture
adopt = _module(PROJECT_ROOT / "scripts" / "adopt_fixture.py")
signer = _module(PROJECT_ROOT / "infra" / "aws" / "attest_fixture.py")
sr = sys.modules["aws_scheduled_run"]


def _pem(key: ec.EllipticCurvePrivateKey = KEY) -> str:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def _sign(statement: str, key: ec.EllipticCurvePrivateKey = KEY) -> str:
    signature = key.sign(statement.encode(), ec.ECDSA(hashes.SHA256()))
    return fa.attestation_text(statement, base64.b64encode(signature).decode())


# --- the world: a trace, EIA's file, a calendar and an approved fixture ----------------


def _values(**changed: dict[str, float]) -> list[Fetched]:
    spot = {day.isoformat(): round(2.0 + day.toordinal() % 97 / 100, 3) for day in WEEKDAYS}
    gallon = "Dollars per Gallon"
    return [
        Fetched(STOCKS, "Thousand Barrels",
                _series(FRIDAYS, {**STOCK_LEVELS, **changed.get("stocks", {})}, 27000.0)),
        Fetched(UTILISATION, "Percent", _series(FRIDAYS, {}, 88.0)),
        Fetched(CA, gallon, _series(MONDAYS, {**CA_PRICES, **changed.get("ca", {})}, 4.60)),
        Fetched(LA, gallon, _series(MONDAYS, {}, 4.70)),
        Fetched(SF, gallon, _series(MONDAYS, {}, 4.80)),
        Fetched(US, gallon, _series(MONDAYS, US_PRICES, 3.90)),
        Fetched(SPOT, gallon, _series(WEEKDAYS, spot, 3.25))]


@functools.cache
def _trace_text(stocks: float = 27000.0) -> str:
    lines = capture_lines(
        [], _values(stocks={"2021-06-11": stocks}), EIA_RULES,
        capture="eia-20261015T020000.000000Z-abcdef01",
        fetched_at=FETCHED, published=eia_published,
        provenance={"url": "https://www.eia.gov/opendata/bulk/PET.zip", "sha256": "ab" * 32,
                    "attribution": "Source: U.S. Energy Information Administration (Oct 2026)"})
    return "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines)


def _calendar() -> ReleaseCalendar:
    raw = json.loads(_spot_calendar().raw)
    raw["reports"]["gdu"]["series"] += [LA, SF]
    raw["reports"]["wpsr"]["series"] += [UTILISATION]
    return ReleaseCalendar.parse(json.dumps(raw, sort_keys=True))


def _bulk(**changed: dict[str, float]) -> Callable[[pathlib.Path], EIABulk]:
    """EIA's file as downloaded now."""
    def fetch(directory: pathlib.Path) -> EIABulk:
        path = directory / "PET.zip"
        rows = [json.dumps({"series_id": f.series, "units": f.unit,
                            "last_updated": "2026-10-14T17:59:25-04:00",
                            "data": [[when.strftime("%Y%m%d"), value]  # type: ignore[attr-defined]
                                     for when, value in f.values]}, separators=(",", ":"))
                for f in _values(**changed)]
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("PET.txt", "".join(row + "\n" for row in rows))
        raw = path.read_bytes()
        return EIABulk(path, "https://www.eia.gov/opendata/bulk/PET.zip",
                       hashlib.sha256(raw).hexdigest(), len(raw))
    return fetch


class World:
    """A checkout's ``specs/`` with the approved fixture, the trace and the calendar."""

    def __init__(self, root: pathlib.Path) -> None:
        self.specs, self.trace = root / "specs", root / "eia.jsonl"
        self.calendar = root / "calendar.json"
        self.trace.write_text(_trace_text(), encoding="utf-8")
        self.calendar.write_text(_calendar().raw, encoding="utf-8")

    @property
    def home(self) -> pathlib.Path:
        return self.specs / NAME

    def redraft(self, **changed: dict[str, float]) -> tuple[fa.Statement, dict[str, str]]:
        statement, files = rd.redraft(NAME, self.trace, run_id=RUN, release="v0.13.0",
                                      calendar=self.calendar, fetch=_bulk(**changed))
        return statement, dict(files)

    def tree(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.specs)): p.read_bytes()
                for p in sorted(self.specs.rglob("*")) if p.is_file()}


@pytest.fixture
def world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> World:
    made = World(tmp_path)
    monkeypatch.setattr(bf, "SPECS", made.specs)
    monkeypatch.setitem(bf.TRAINING_FIRST, NAME, FIRST_TRAINING)
    monkeypatch.setitem(bf.FIXTURES, NAME, replace(bf.FIXTURES[NAME], first=D("2022-09-05")))
    monkeypatch.setenv("SIS_HOLDOUT_ROTATION_MIN_WEEKS", "4")
    made.home.mkdir(parents=True)
    for name, text in _approved().items():
        (made.home / name).write_text(text, encoding="utf-8")
    (made.specs / fa.SIGNER_KEY).write_text(_pem(), encoding="utf-8")
    return made


@functools.cache
def _approved() -> dict[str, str]:
    """What a human promoted: 5 September to 10 October 2022, and the split before it."""
    lines = [json.loads(line) for line in _trace_text().splitlines()]
    fixture = replace(bf.FIXTURES[NAME], first=D("2022-09-05"))
    question = fixture.ask(D("2022-10-10"))
    held = bf.build(lines, EIA_RULES, _calendar(), question, name=NAME,
                    spec_ref="OMNI-163", private=True).files
    split = bf.build_training(lines, EIA_RULES, _calendar(), question, first=FIRST_TRAINING,
                              name=NAME, spec_ref="OMNI-163").files
    return {name: text for name, text in {**held, **split}.items()
            if not name.startswith("private/")}


def _public(files: dict[str, str]) -> dict[str, str]:
    return {name: files[name] for name in fa.PUBLIC_FILES}


# --- the job on the box -----------------------------------------------------------------


def test_a_signed_redraft_of_an_approved_fixture_is_promoted(world: World) -> None:
    statement, files = world.redraft()
    assert (statement.first, statement.last) == ("2022-10-17", "2022-12-26")
    assert statement.series == tuple(sorted([CA, LA, SF, US, SPOT, STOCKS]))
    assert statement.replaces == hashlib.sha256(
        (world.home / "private.json").read_bytes()).hexdigest()
    signed = _sign(statement.text())
    target, said = contract_author.promote_attested(_public(files), signed,
                                                    specs_dir=world.specs)
    assert target == world.home and said == statement
    after = world.tree()
    assert after[f"{NAME}/private.json"].decode() == files["private.json"]
    assert json.loads(after[f"{NAME}/training.json"])["held_out_from"] == "2022-10-17"
    assert after[f"attestations/{NAME}_2022-10-17.json"].decode() == signed
    # Private episodes never come near git.
    assert not any("private/" in name for name in after)
    # The same attestation again: the set it replaces is gone.
    with pytest.raises(fa.AttestationRefused, match="not the one this replaces"):
        contract_author.promote_attested(_public(files), signed, specs_dir=world.specs)
    assert world.tree() == after


def test_nothing_signed_or_printed_holds_a_value(
        world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(rd, "redraft", functools.partial(rd.redraft, fetch=_bulk()))
    out = tmp_path / "out"
    assert rd.main(["--fixture", NAME, "--trace", str(world.trace), "--out", str(out),
                    "--run-id", RUN, "--release", "v0.13.0",
                    "--calendar", str(world.calendar)]) == 0
    said = capsys.readouterr().out + (out / "statement.json").read_text()
    spot = {json.dumps(r["value"]) for path in out.rglob("*_fixture.json")
            for r in json.loads(path.read_text())["args"][0]["readings"] if r["series"] == SPOT}
    assert spot and not any(value in said for value in spot)
    index = hashlib.sha256((out / "files" / "private.json").read_bytes()).hexdigest()
    assert f"SIS_REDRAFT drafted {index}" in said


def test_too_few_fresh_weeks_is_not_due_rather_than_refused(
        world: World, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("SIS_HOLDOUT_ROTATION_MIN_WEEKS", "30")
    assert rd.main(["--fixture", NAME, "--trace", str(world.trace), "--out",
                    str(tmp_path / "out"), "--run-id", RUN, "--release", "v0.13.0",
                    "--calendar", str(world.calendar)]) == 0
    said = capsys.readouterr().out
    assert said.startswith("SIS_REDRAFT not-due ") and "of 30" in said
    assert not (tmp_path / "out").exists()


def test_a_trace_whose_history_was_edited_is_refused(world: World) -> None:
    lines = world.trace.read_text().splitlines()
    old = next(n for n, line in enumerate(lines) if '"2022-06-06' in line and CA in line)
    body = json.loads(lines[old])
    lines[old] = json.dumps({**body, "value": body["value"] + 0.01}, sort_keys=True)
    world.trace.write_text("\n".join(lines) + "\n")
    with pytest.raises(TraceRefused, match="hash chain breaks"):
        world.redraft()
    # Written again whole, chain and all, it is still not the trace that was approved.
    world.trace.write_text(_trace_text(27001.0))
    with pytest.raises(FixtureRefused, match="no longer starts with"):
        world.redraft()


def test_an_approved_fixture_that_no_longer_rebuilds_is_refused(world: World) -> None:
    index = json.loads((world.home / "private.json").read_text())
    index["episodes"][0]["expect_sha256"] = "0" * 64
    (world.home / "private.json").write_text(
        json.dumps(index, sort_keys=True, indent=1) + "\n")
    with pytest.raises(FixtureRefused, match="byte for byte"):
        world.redraft()


def test_a_value_eia_now_gives_differently_is_refused(world: World) -> None:
    with pytest.raises(FixtureRefused, match="1 period.*2022-11-14"):
        world.redraft(ca={"2022-11-14": 9.99})
    # An old period no new week shows is not this draft's business.
    statement, _ = world.redraft(stocks={"2021-06-11": 27001.0})
    assert statement.episodes == 11


def test_a_series_the_approved_fixture_does_not_show_is_refused(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # What happened to the recipe: a series captured later joined "every series".
    monkeypatch.setitem(bf.FIXTURES, NAME, replace(
        bf.FIXTURES[NAME], inputs=bf.WHOLESALE_INPUTS | {UTILISATION}))
    with pytest.raises(FixtureRefused, match="other series"):
        world.redraft()


def test_a_fixture_nobody_approved_is_refused(world: World) -> None:
    (world.home / "private.json").unlink()
    with pytest.raises(FixtureRefused, match="a human's to review, its licence"):
        world.redraft()


def test_the_recipe_shows_what_the_committed_fixture_shows() -> None:
    readme = (SPECS_DIR / NAME / "README.md").read_text(encoding="utf-8")
    fixture = _module(PROJECT_ROOT / "scripts" / "build_fixture.py").FIXTURES[NAME]
    assert fixture.inputs | {fixture.target} == fa.approved_series(readme)


# --- the promotion ----------------------------------------------------------------------


def _refused(world: World, files: dict[str, str], attestation: str, why: str) -> None:
    before = world.tree()
    with pytest.raises(fa.AttestationRefused, match=why):
        contract_author.promote_attested(files, attestation, specs_dir=world.specs)
    assert world.tree() == before


def test_without_a_trusted_key_nothing_is_promoted(world: World) -> None:
    statement, files = world.redraft()
    (world.specs / fa.SIGNER_KEY).unlink()
    _refused(world, _public(files), _sign(statement.text()), "is not there")


def test_another_key_or_a_changed_statement_is_refused(world: World) -> None:
    statement, files = world.redraft()
    other = ec.generate_private_key(ec.SECP256R1())
    _refused(world, _public(files), _sign(statement.text(), other), "not the trusted key's")
    body = json.loads(_sign(statement.text()))
    body["statement"] = body["statement"].replace(RUN, "20261029T200001Z")
    _refused(world, _public(files), json.dumps(body), "not the trusted key's")
    body["signature"] = "?"
    _refused(world, _public(files), json.dumps(body), "not the trusted key's")
    _refused(world, _public(files), "[]", "attestation")


def test_a_file_that_was_not_signed_is_refused(world: World) -> None:
    statement, files = world.redraft()
    signed = _sign(statement.text())
    public = _public(files)
    _refused(world, {**public, "README.md": public["README.md"] + " "}, signed, "README.md is not")
    _refused(world, {**public, "tests.py": ""}, signed, "exactly")
    _refused(world, {k: v for k, v in public.items() if k != "training.json"}, signed, "exactly")


def test_a_brand_new_fixture_stops_at_a_human_even_when_signed(world: World) -> None:
    statement, files = world.redraft()
    brand_new = replace(statement, fixture="tx_price_wholesale")
    _refused(world, _public(files), _sign(brand_new.text()), "a new fixture is a human's")


def _signed_for(statement: fa.Statement, files: dict[str, str], **changed: Any) -> str:
    """A signature over *files* as they are: what a box that lied would get."""
    digests = {name: hashlib.sha256(files[name].encode()).hexdigest() for name in files}
    return _sign(replace(statement, files=digests, **changed).text())


def test_a_signed_draft_that_is_no_rotation_is_refused(world: World) -> None:
    # The signature says who built it; what may be built is checked again here.
    statement, files = world.redraft()
    public = _public(files)
    index = json.loads(public["private.json"])

    def with_index(change: Callable[[dict[str, Any]], None]) -> dict[str, str]:
        body = copy.deepcopy(index)
        change(body)
        return {**public, "private.json": json.dumps(body, sort_keys=True, indent=1) + "\n"}

    held = json.loads(_approved()["private.json"])["episodes"]
    old = with_index(lambda b: b["episodes"].insert(0, held[-1]))
    _refused(world, old, _signed_for(statement, old), "not newer")
    few = with_index(lambda b: b.update(episodes=b["episodes"][:3]))
    _refused(world, few, _signed_for(statement, few), "at least 4")
    out = with_index(lambda b: b["episodes"][0].update(fixture="private/../oracle.py"))
    _refused(world, out, _signed_for(statement, out), "not an index")
    twice = {**public, "private.json": public["private.json"].replace(
        '"schema": 1', '"schema": 1,\n "schema": 1')}
    _refused(world, twice, _signed_for(statement, twice), "not an index")
    _refused(world, public, _signed_for(statement, public, first="2022-10-24"), "statement names")
    _refused(world, public, _signed_for(statement, public, trace="0" * 64), "another trace")


def test_a_signed_draft_with_another_input_or_target_is_refused(world: World) -> None:
    statement, files = world.redraft()
    public = _public(files)
    more = {**public, "README.md": public["README.md"].replace(
        f"`{SPOT}`", f"`{SPOT}`, `{UTILISATION}`", 1)}
    _refused(world, more, _signed_for(statement, more), "other series")
    split = json.loads(public["training.json"])
    for change in ({"target": US}, {"held_out_from": "2022-10-24"},
                   {"calendar": {"checked_by": "me", "checked_on": "now"}}):
        other = {**public, "training.json": json.dumps({**split, **change})}
        _refused(world, other, _signed_for(statement, other), "training split|calendar")
    leaked = copy.deepcopy(split)
    leaked["state"]["readings"][-1]["series"] = SPOT
    other = {**public, "training.json": json.dumps(leaked)}
    _refused(world, other, _signed_for(statement, other), "another target, start or series")
    late = copy.deepcopy(split)
    late["state"]["readings"][-1]["event_time"] = "2022-10-24T00:00:00-04:00"
    other = {**public, "training.json": json.dumps(late)}
    _refused(world, other, _signed_for(statement, other), "must end before")


def test_every_committed_attestation_holds() -> None:
    # The pull request's own check: what claims a signature has one, and what it
    # signed is what git holds for as long as that set is the live one.
    kept = sorted((SPECS_DIR / fa.ATTESTATIONS_DIR).glob("*"))
    for path in kept:
        said = fa.verify(path.read_text(encoding="utf-8"),
                         (SPECS_DIR / fa.SIGNER_KEY).read_text(encoding="utf-8"))
        assert path.name == f"{said.fixture}_{said.first}.json"
        now = {name: hashlib.sha256((SPECS_DIR / said.fixture / name).read_bytes()).hexdigest()
               for name in fa.PUBLIC_FILES}
        if now["private.json"] == said.files["private.json"]:
            assert now == dict(said.files), path


# --- the adoption script ----------------------------------------------------------------


class _Bucket:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3's
        import io

        assert Bucket == "b"
        return {"Body": io.BytesIO(self.files[Key].encode())}


def test_the_adoption_script_fetches_only_the_public_files_and_audits(
        world: World, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    statement, files = world.redraft()
    folder = f"fixtures/{NAME}/{statement.files['private.json']}"
    bucket = _Bucket({f"{folder}/{name}": text for name, text in _public(files).items()})
    signed, audit = tmp_path / "signed.json", tmp_path / "audit.jsonl"
    signed.write_text(_sign(statement.text()))

    def run() -> int:
        return int(adopt.main(["--attestation", str(signed)], specs_dir=world.specs, audit=audit,
                              reader=lambda region, name: (bucket, "b")))

    assert run() == 0, capsys.readouterr().err
    assert "2022-10-17 to 2022-12-26" in capsys.readouterr().out
    [entry] = [json.loads(line) for line in audit.read_text().splitlines()]
    assert entry["path"] == f"specs/{NAME}" and RUN in entry["justification"]
    assert run() == 1 and "refused" in capsys.readouterr().err
    assert len(audit.read_text().splitlines()) == 1


# --- the signer -------------------------------------------------------------------------


class _AWS:
    """EC2, SSM and KMS as attest_fixture.py sees them."""

    class exceptions:  # noqa: N801 - boto3's
        InvocationDoesNotExist = KeyError

    def __init__(self, output: str, *, status: str = "Success", boxes: int = 1,
                 told: tuple[str, ...] = ("boot",), started_meanwhile: bool = False) -> None:
        self.output, self.status, self.boxes = output, status, boxes
        self.told, self.meanwhile = list(told), started_meanwhile
        self.signed: list[bytes] = []
        self.sent: list[dict[str, Any]] = []

    def client(self, name: str) -> _AWS:
        return self

    def describe_instances(self, Filters: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        asked = {f["Name"]: f["Values"] for f in Filters}
        assert asked["tag:sis:run-id"] == [RUN]
        assert asked["tag:sis:created-by"] == ["scheduled-run"]
        return {"Reservations": [{"Instances": [{"InstanceId": f"i-{n}"}
                                                for n in range(self.boxes)]}]}

    def list_commands(self, **asked: Any) -> dict[str, Any]:
        assert asked["InstanceId"] == "i-0"
        page = int(asked.get("NextToken") or 0)   # one command a page
        found = [{"DocumentName": "sis-first-run-box-step", "Parameters": {"Step": [step]}}
                 for step in self.told[page:page + 1]]
        more = str(page + 1) if page + 1 < len(self.told) else None
        return {"Commands": found, **({"NextToken": more} if more else {})}

    def send_command(self, **kw: Any) -> dict[str, Any]:
        self.sent.append(kw)
        if self.meanwhile:
            self.told.append("start")
        return {"Command": {"CommandId": "c"}}

    def get_command_invocation(self, **_: Any) -> dict[str, Any]:
        return {"Status": self.status, "StandardOutputContent": self.output}

    def sign(self, **kw: Any) -> dict[str, Any]:
        assert kw["MessageType"] == "RAW" and kw["SigningAlgorithm"] == "ECDSA_SHA_256"
        self.signed.append(kw["Message"])
        return {"Signature": KEY.sign(kw["Message"], ec.ECDSA(hashes.SHA256()))}


def _attest(aws: _AWS, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setitem(sys.modules, "boto3", aws)
    monkeypatch.setattr(signer.time, "sleep", lambda s: None)
    return dict(signer.attest({"Fixture": NAME, "RunId": RUN, "Name": "sis-first-run",
                               "StepDocument": "sis-first-run-box-step", "KeyId": "k"}, None))


def _said(statement: fa.Statement) -> str:
    return f"SIS_REDRAFT drafted {statement.files['private.json']}\n" \
           f"SIS_STATEMENT {statement.text()}\n"


def test_what_the_signer_signs_is_what_the_promotion_takes(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    statement, files = world.redraft()
    aws = _AWS(_said(statement))
    answer = _attest(aws, monkeypatch)
    assert answer["Outcome"].startswith("drafted ")
    assert aws.sent[0]["Parameters"] == {"Step": ["redraft"], "RunId": [RUN],
                                         "Options": [f"--fixture={NAME}"]}
    contract_author.promote_attested(_public(files), answer["Attestation"],
                                     specs_dir=world.specs)
    assert len(statement.text()) < 2500   # KMS signs at most 4096 bytes


@pytest.mark.parametrize("aws, why", [
    ({"told": ("boot", "tail", "start")}, "already told to start"),
    ({"started_meanwhile": True}, "already told to start"),
    ({"boxes": 0}, "0 running boxes"), ({"boxes": 2}, "2 running boxes")])
def test_a_box_whose_loop_may_have_run_is_never_signed_for(
        world: World, monkeypatch: pytest.MonkeyPatch, aws: dict[str, Any], why: str) -> None:
    statement, _ = world.redraft()
    fake = _AWS(_said(statement), **aws)
    with pytest.raises(RuntimeError, match=why):
        _attest(fake, monkeypatch)
    assert fake.signed == []


def test_a_draft_that_is_not_due_or_failed_is_not_signed(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    statement, _ = world.redraft()
    for output, status, says in (
            ("SIS_REDRAFT not-due 3 of 13\n", "Success", "not-due 3 of 13"),
            ("SIS_REDRAFT refused why\n", "Failed", "refused why"),
            (_said(statement), "Failed", "drafted"),
            ("", "TimedOut", "refused the redraft step ended TimedOut"),
            (f"SIS_REDRAFT drafted x\nSIS_STATEMENT {statement.text()}\nSIS_STATEMENT {{}}\n",
             "Success", "2 statements")):
        aws = _AWS(output, status=status)
        answer = _attest(aws, monkeypatch)
        assert says in answer["Outcome"] and answer["Attestation"] == "none"
        assert aws.signed == []


def test_a_statement_about_another_run_is_not_signed(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    statement, _ = world.redraft()
    aws = _AWS(_said(replace(statement, run_id="20261022T200000Z")))
    with pytest.raises(RuntimeError, match="another job"):
        _attest(aws, monkeypatch)
    assert aws.signed == []


# --- who may sign: the infrastructure -----------------------------------------------------

INFRA = PROJECT_ROOT / "infra" / "aws"


def test_neither_the_box_nor_the_runs_keys_can_sign() -> None:
    # The loop runs on the box, with the box's role.
    assert "kms" not in (INFRA / "main.tf").read_text()
    assert "kms" not in (INFRA / "scheduled_runner_policy.template.json").read_text()
    signing = (INFRA / "fixture_signer.tf").read_text()
    deny = signing.split('"OnlyTheAttesterSigns"')[1].split("},\n    ]")[0]
    assert 'Effect    = "Deny"' in deny and '"kms:Sign"' in deny
    assert 'ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.attester.arn }' in deny
    role = signing.split('resource "aws_iam_role" "attester"')[1]
    assert 'Service = "ssm.amazonaws.com"' in role and '"aws:SourceAccount"' in role
    documents = (INFRA / "run_documents.tf").read_text()
    attest = documents.split("  attest_fixture = jsonencode(")[1].split("  box_step = json")[0]
    assert "assumeRole = aws_iam_role.attester.arn" in attest
    assert f"timeoutSeconds = {sr.ATTEST_S}" in attest
    assert signer.GIVE_UP_S < sr.ATTEST_S
    assert "replace_triggered_by = [terraform_data.attest_fixture]" in documents


# --- the box step and the driver ----------------------------------------------------------

_TOOLS = {
    "aws": """#!/bin/bash
echo "aws $*" >> "$HOME/calls"
case "$*" in
  "s3 cp s3://b/traces/eia.jsonl "*) echo trace > "$4" ;;
  "s3 cp --recursive "*) [ -z "${FAKE_DENIED:-}" ] || { echo AccessDenied >&2; exit 1; } ;;
  *) echo "unexpected aws $*" >&2; exit 2 ;;
esac
""",
    "poetry": """#!/bin/bash
echo "poetry $*" >> "$HOME/calls"
while [ $# -gt 0 ]; do [ "$1" = --out ] && out=$2; shift; done
if [ -n "${FAKE_SAYS:-}" ]; then echo "$FAKE_SAYS"; exit "${FAKE_EXIT:-0}"; fi
if [ -n "${FAKE_EXIT:-}" ]; then echo "boom" >&2; exit "$FAKE_EXIT"; fi
mkdir -p "$out/files"; echo '{"kind":"x"}' > "$out/statement.json"
echo "SIS_REDRAFT drafted abc123"
""",
    "git": """#!/bin/bash
case "$1" in diff) exit "${FAKE_DIRTY:-0}" ;; describe) echo v0.13.0 ;; esac
""",
    "timeout": '#!/bin/bash\nshift; exec "$@"\n',   # macOS has none
}


def _box_redraft(tmp_path: pathlib.Path, **env: str) -> tuple[int, str, str]:
    home, tools = tmp_path / "home", tmp_path / "bin"
    (home / "omnibase").mkdir(parents=True)
    tools.mkdir()
    for name, text in _TOOLS.items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    script = tmp_path / "redraft.sh"
    script.write_text(sr.redraft_script(NAME, RUN))
    done = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, check=False,
        env={"HOME": str(home), "PATH": f"{tools}:{os.environ['PATH']}",
             "ARTIFACTS_BUCKET": "b", **env})
    calls = home / "calls"
    return done.returncode, done.stdout, calls.read_text() if calls.exists() else ""


def test_the_box_uploads_the_draft_under_its_own_digest_then_states_it(
        tmp_path: pathlib.Path) -> None:
    code, said, calls = _box_redraft(tmp_path)
    assert code == 0
    assert said == 'SIS_REDRAFT drafted abc123\nSIS_STATEMENT {"kind":"x"}\n'
    assert f"s3://b/fixtures/{NAME}/abc123/" in calls and "--release v0.13.0" in calls


@pytest.mark.parametrize("env, code, says", [
    ({"FAKE_DENIED": "1"}, 1, "could not upload the draft: AccessDenied"),
    ({"FAKE_DIRTY": "1"}, 1, "the clone was changed"),
    ({"FAKE_SAYS": "SIS_REDRAFT not-due 3 of 13"}, 0, "not-due 3 of 13"),
    ({"FAKE_SAYS": "SIS_REDRAFT refused why", "FAKE_EXIT": "1"}, 1, "refused why"),
    ({"FAKE_EXIT": "124"}, 1, "ended with code 124: boom"),
    ({"ARTIFACTS_BUCKET": ""}, 1, "ARTIFACTS_BUCKET is not set")])
def test_a_draft_the_box_did_not_finish_is_never_stated(
        tmp_path: pathlib.Path, env: dict[str, str], code: int, says: str) -> None:
    got, said, _ = _box_redraft(tmp_path, **env)
    assert got == code and says in said and "SIS_STATEMENT" not in said


def test_the_redraft_step_refuses_once_a_loop_was_started() -> None:
    commands = sr.redraft_commands(NAME, RUN)
    assert sr.RUNNER_PATH in commands[1] and "exit 3" in commands[1]
    for bad in ("x; id", "../x", "X"):
        with pytest.raises(ValueError, match="contract name"):
            sr.redraft_commands(bad, RUN)


def test_the_document_passes_the_fixture_to_the_boxs_copy(
        monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(sr, "run_step_here", lambda *a: ran.append(a) or 0)
    assert sr.main(["box", "redraft", f"--fixture={NAME}", "--run-id", RUN]) == 0
    assert ran == [(sr.Step.REDRAFT, RUN, None, NAME)]


class _Automation:
    def __init__(self, status: str = "Success", attestation: str = "{}",
                 outcome: str = "drafted abc") -> None:
        self.asked: list[dict[str, Any]] = []
        self.answer = {"AutomationExecutionStatus": status, "FailureMessage": "why",
                       "Outputs": {"attest.Outcome": [outcome],
                                   "attest.Attestation": [attestation]}}

    def start_automation_execution(self, **kw: Any) -> dict[str, Any]:
        self.asked.append(kw)
        return {"AutomationExecutionId": "e"}

    def get_automation_execution(self, **_: Any) -> dict[str, Any]:
        return {"AutomationExecution": self.answer}


def test_the_run_keeps_the_attestation_and_never_fails_for_one(tmp_path: pathlib.Path) -> None:
    def ask(ssm: Any) -> str:
        box = sr.Box(None, ssm, sleep=lambda s: None)
        return str(sr.ask_for_redraft(box, NAME, RUN, tmp_path / "kept"))

    ssm = _Automation()
    assert "signed; next: scripts/adopt_fixture.py" in ask(ssm)
    assert ssm.asked == [{"DocumentName": "sis-first-run-attest-fixture",
                          "DocumentVersion": "$DEFAULT",
                          "Parameters": {"Fixture": [NAME], "RunId": [RUN]}}]
    assert [p.name for p in (tmp_path / "kept").iterdir()] == [f"{NAME}-{RUN}.json"]
    assert "not-due 3 of 13" in ask(_Automation(attestation="none", outcome="not-due 3 of 13"))
    assert "failed (Failed): why" in ask(_Automation("Failed"))
    assert "did not finish" in ask(_Automation("InProgress"))
    assert "failed: AttributeError" in ask(object())
    assert len(list((tmp_path / "kept").iterdir())) == 1
