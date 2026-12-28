"""sis.fixture_attestation — a signed re-draft of a fixture a human already approved.

``docs/ENGINE_RULES.md`` § Hard rules ("The one write path into specs/").

A rotation (``scripts/build_fixture.py --rotate``) asks the same question of
the same series over newer weeks. The weekly AWS box drafts it before its loop
starts, and an AWS document of the base stack signs what the box says it built,
with a key only that document's role may use. This module says what is signed
(:class:`Statement`), checks the signature (:func:`verify`), and checks that
the files are such a re-draft and nothing more (:func:`check_redraft`).

What it lets through is narrow on purpose. A fixture nobody approved, another
series, another question, weeks that are not all newer than the held-out ones,
or any file but the four a rotation writes is refused, and waits for a human's
review. The trusted key is ``specs/fixture_signer.pem``: only a human writes
``specs/``, and without that file every attestation is refused.

Pure, but for :func:`check_redraft`'s scratch directory.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sis.backtest import (
    PRIVATE_DIR,
    PRIVATE_INDEX,
    PRIVATE_INDEX_SCHEMA,
    TRAINING_FILE,
    Backtest,
    check_training,
    load_training,
    sha256_hex,
)

STATEMENT_SCHEMA = 1
KIND = "fixture-redraft"
#: What a rotation writes that git keeps, and all an attestation can carry.
PUBLIC_FILES = frozenset({PRIVATE_INDEX, TRAINING_FILE, "README.md", "release_calendar.json"})
#: Repo-relative. Under specs/, so only a human adds or replaces it.
SIGNER_KEY = "fixture_signer.pem"
#: Under specs/: every attestation a promotion used, one file each, never edited.
ATTESTATIONS_DIR = "attestations"
#: One signed message's limit at AWS KMS.
MAX_STATEMENT_BYTES = 4096
WEEK = timedelta(weeks=1)

_SHA = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[a-z_][a-z0-9_]{0,63}")
_RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z")
_RELEASE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
_SHOWN = re.compile(r"given everything known then \(([^;()]*); latest vintage")
_TRACE = re.compile(r"trace lines, canonical sha256 `([0-9a-f]{64})`")


class AttestationRefused(ValueError):
    """The attestation, or what it covers, is not a re-draft that needs no review."""


def _refuse(why: str) -> AttestationRefused:
    return AttestationRefused(why)


@dataclass(frozen=True)
class Statement:
    """What the box built, as it is signed. Digests, dates and names, never a value."""

    fixture: str
    spec_ref: str
    replaces: str                 # sha256 of the committed private.json it was built against
    files: Mapping[str, str]      # each public file's sha256
    series: tuple[str, ...]       # every series the episodes show, the target included
    first: str                    # the first and last held-out week, and how many
    last: str
    episodes: int
    trace: str                    # canonical sha256 of the trace lines it was built from
    source: str                   # sha256 of the publisher's file it was compared with
    release: str                  # the release tag of the box
    run_id: str

    def text(self) -> str:
        """The one line that is signed: the only spelling :func:`parse` accepts."""
        body = {**asdict(self), "schema": STATEMENT_SCHEMA, "kind": KIND}
        return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @classmethod
    def parse(cls, text: str) -> Statement:
        if len(text.encode("utf-8")) > MAX_STATEMENT_BYTES:
            raise _refuse(f"the statement is over {MAX_STATEMENT_BYTES} bytes")
        try:
            body = json.loads(text)
        except (ValueError, RecursionError):
            raise _refuse("the statement is not JSON") from None
        if not isinstance(body, dict) \
                or not _is_schema(body.pop("schema", None), STATEMENT_SCHEMA) \
                or body.pop("kind", None) != KIND:
            raise _refuse(f"not a schema-{STATEMENT_SCHEMA} {KIND} statement")
        if set(body) != set(cls.__dataclass_fields__):
            raise _refuse("the statement's fields are not a re-draft's")
        files, series = body["files"], body["series"]
        texts = [body[name] for name in body if name not in ("files", "series", "episodes")]
        if not (all(isinstance(value, str) for value in texts)
                and type(body["episodes"]) is int
                and isinstance(files, dict) and isinstance(series, list)
                and all(isinstance(value, str) for value in [*files.values(), *series])):
            raise _refuse("the statement's fields have the wrong types")
        shapes = [(_NAME, body["fixture"]), (_RUN_ID, body["run_id"]),
                  (_RELEASE, body["release"]),
                  *[(_SHA, digest) for digest in
                    (body["replaces"], body["trace"], body["source"], *files.values())]]
        if not all(shape.fullmatch(value) for shape, value in shapes):
            raise _refuse("the statement holds a malformed name, tag, run or digest")
        statement = cls(**{**body, "series": tuple(series)})
        if statement.text() != text:
            raise _refuse("the statement is not written the one way it is signed")
        return statement


def _is_schema(value: object, schema: int) -> bool:
    """Whether *value* is the number *schema*. JSON's ``true`` is not: Python calls it 1."""
    return type(value) is int and value == schema


def attestation_text(statement: str, signature: str) -> str:
    """The attestation as a file: the signed line as it is, and its base64 signature."""
    return json.dumps({"schema": STATEMENT_SCHEMA, "statement": statement,
                       "signature": signature}, sort_keys=True, indent=1) + "\n"


def verify(attestation: str, public_key: str) -> Statement:
    """The statement in *attestation*, if *public_key* (PEM, P-256) signed it."""
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    try:
        body = json.loads(attestation)
    except (ValueError, RecursionError):
        raise _refuse("the attestation is not JSON") from None
    if not isinstance(body, dict) or set(body) != {"schema", "statement", "signature"} \
            or not _is_schema(body["schema"], STATEMENT_SCHEMA) \
            or not isinstance(body["statement"], str) or not isinstance(body["signature"], str):
        raise _refuse(f"not a schema-{STATEMENT_SCHEMA} attestation")
    try:
        key = load_pem_public_key(public_key.encode("utf-8"))
    except (ValueError, UnsupportedAlgorithm):
        raise _refuse("the trusted key is not a PEM public key") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise _refuse("the trusted key is not a P-256 key")
    try:
        key.verify(base64.b64decode(body["signature"], validate=True),
                   body["statement"].encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, UnsupportedAlgorithm, binascii.Error, ValueError):
        raise _refuse("the signature is not the trusted key's over this statement") from None
    return Statement.parse(body["statement"])


def approved_series(readme: str) -> frozenset[str]:
    """The series a fixture's README says its episodes show, the target included."""
    found = _SHOWN.findall(readme)
    names = re.findall(r"`([^`]+)`", found[0]) if len(found) == 1 else []
    if not names:
        raise _refuse("the fixture's README does not name the series it shows")
    return frozenset(names)


def approved_trace(readme: str) -> str:
    """The canonical sha256 of the trace lines a fixture's README says it was built from."""
    found = _TRACE.findall(readme)
    if len(found) != 1:
        raise _refuse("the fixture's README does not name the trace it was built from")
    return str(found[0])


def _index(text: str, whose: str) -> list[dict[str, str]]:
    """The episodes of a private index, each named for its week and pointing at its files."""
    try:
        body = json.loads(text)
        episodes = body["episodes"]
        whole = set(body) == {"schema", "episodes"} \
            and _is_schema(body["schema"], PRIVATE_INDEX_SCHEMA)
        for episode in episodes:
            week = date.fromisoformat(episode["name"]).isoformat()
            stem = f"{PRIVATE_DIR}/backtests/{week}"
            whole = whole and episode == {
                "name": week, "fixture": f"{stem}_fixture.json",
                "expect": f"{stem}_expect.json",
                "fixture_sha256": episode["fixture_sha256"],
                "expect_sha256": episode["expect_sha256"]} \
                and all(_SHA.fullmatch(episode[key])
                        for key in ("fixture_sha256", "expect_sha256"))
        # As fixture_builder writes it: a repeated key would read as one of its two values.
        whole = whole and json.dumps(body, sort_keys=True, indent=1) + "\n" == text
    except (ValueError, KeyError, TypeError, RecursionError):
        whole, episodes = False, []
    if not whole or not episodes:
        raise _refuse(f"the {whose} {PRIVATE_INDEX} is not an index of dated weeks")
    return list(episodes)


def _weeks(episodes: list[dict[str, str]]) -> list[date]:
    return [date.fromisoformat(episode["name"]) for episode in episodes]


def _split(files: Mapping[str, str], whose: str) -> dict[str, Any]:
    try:
        body = json.loads(files[TRAINING_FILE])
        shown = sorted({(r["source"], r["series"]) for r in
                        [*body["state"]["readings"], *body["state"]["absent"]]})
        return {"target": body["target"], "first": body["first"], "shown": shown,
                "held_out_from": body["held_out_from"], "calendar": body["calendar"]}
    except (ValueError, KeyError, TypeError, RecursionError):
        raise _refuse(f"the {whose} {TRAINING_FILE} is not a training split") from None


def check_redraft(statement: Statement, old: Mapping[str, str], new: Mapping[str, str], *,
                  min_weeks: int) -> None:
    """Refuse unless *new* is the re-draft *statement* describes, of the approved *old*.

    *old* is the fixture's public files as committed, *new* the four files to
    promote. Everything a reader of ``specs/`` can check is checked again here;
    what only the private episodes show (that the committed weeks still rebuild,
    byte for byte) is the box's word, and so the signature's.
    """
    # Not at the top: both import sis.contract_author, which imports this module.
    from sis.adapters_real import EIA_RULES
    from sis.fixture_builder import ReleaseCalendar

    name = statement.fixture
    if PRIVATE_INDEX not in old or TRAINING_FILE not in old or "README.md" not in old:
        raise _refuse(f"{name!r} has no approved private fixture in specs/: a new fixture is "
                      "a human's to review, its licence included")
    if set(new) != PUBLIC_FILES or set(statement.files) != PUBLIC_FILES:
        raise _refuse(f"a re-draft is exactly {', '.join(sorted(PUBLIC_FILES))}")
    for path, text in sorted(new.items()):
        if sha256_hex(text) != statement.files[path]:
            raise _refuse(f"{path} is not the file that was signed")
    if sha256_hex(old[PRIVATE_INDEX]) != statement.replaces:
        raise _refuse(f"{name}: the held-out set in specs/ is not the one this replaces "
                      "(an earlier re-draft was promoted, or a human changed it)")

    held = _weeks(_index(old[PRIVATE_INDEX], "committed"))
    fresh = _weeks(_index(new[PRIVATE_INDEX], "new"))
    if fresh != sorted(set(fresh)) or fresh[0] <= max(held) \
            or any((week - max(held)) % WEEK for week in fresh):
        raise _refuse(f"{name}: a week is not newer than the held-out ones, which end "
                      f"{max(held)}")
    if len(fresh) < min_weeks:
        raise _refuse(f"{name}: {len(fresh)} week(s), and a rotation takes at least "
                      f"{min_weeks} (brakes.holdout_rotation_min_weeks)")
    if (statement.first, statement.last, statement.episodes) != (
            fresh[0].isoformat(), fresh[-1].isoformat(), len(fresh)):
        raise _refuse(f"{name}: the weeks are not the ones the statement names")

    approved = approved_series(old["README.md"])
    if approved_series(new["README.md"]) != approved \
            or statement.series != tuple(sorted(approved)):
        raise _refuse(f"{name}: it shows other series than the approved fixture; a new "
                      "input is a human's to review, its licence included")
    if approved_trace(new["README.md"]) != statement.trace:
        raise _refuse(f"{name}: its README names another trace than the statement")

    was, now = _split(old, "committed"), _split(new, "new")
    if any(was[key] != now[key] for key in ("target", "first", "shown")):
        raise _refuse(f"{name}: the training split shows another target, start or series "
                      "than the approved one")
    try:
        calendar = ReleaseCalendar.parse(new["release_calendar.json"])
        checked = {"checked_by": calendar.checked_by, "checked_on": calendar.checked_on}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        checked = {}
    if not checked or now["calendar"] != checked:
        raise _refuse(f"{name}: the release calendar is unchecked, or not the training split's")
    if now["held_out_from"] != fresh[0].isoformat():
        raise _refuse(f"{name}: the training split is not the one before {fresh[0]}")
    with tempfile.TemporaryDirectory(prefix="sis-redraft-") as scratch:
        (Path(scratch) / TRAINING_FILE).write_text(new[TRAINING_FILE], encoding="utf-8")
        try:
            check_training(
                load_training(TRAINING_FILE, root=Path(scratch), licensed=EIA_RULES.licensed),
                tuple(Backtest(name=week.isoformat(), fixture="-", expect="-")
                      for week in fresh), contract=name)
        except ValueError as exc:
            raise _refuse(str(exc)) from None


__all__ = ["ATTESTATIONS_DIR", "PUBLIC_FILES", "SIGNER_KEY", "AttestationRefused", "Statement",
           "approved_series", "approved_trace", "attestation_text", "check_redraft", "verify"]
