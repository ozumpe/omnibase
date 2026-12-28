"""scripts/adopt_fixture.py — put a signed fixture re-draft into ``specs/`` (OMNI-215).

    poetry run python scripts/adopt_fixture.py --attestation runtime/attestations/X.json
    poetry run python scripts/adopt_fixture.py --attestation X.json --files DIR

Reads the attestation the weekly AWS run left (``aws_scheduled_run.py run
--redraft``), fetches the re-draft's four public files from the artifacts
bucket (or takes them from ``--files``), and hands both to
``sis.contract_author.promote_attested``. That checks the signature against
``specs/fixture_signer.pem`` and that the files are a rotation of the fixture
now in ``specs/``, and refuses anything else. It never fetches the private
episodes: they stay in the bucket.

Run it on a checkout of develop, then commit ``specs/`` through a pull request.
A human still merges it. Exit 1 if it is refused, with the reason and nothing
written.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections.abc import Callable, Sequence
from typing import Any

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from aws_scheduled_run import DEFAULT_NAME, DEFAULT_REGION, REDRAFTS  # noqa: E402

from sis import contract_author, operator  # noqa: E402
from sis.backtest import PRIVATE_INDEX  # noqa: E402
from sis.fixture_attestation import (  # noqa: E402
    PUBLIC_FILES,
    AttestationRefused,
    Statement,
)

MAX_FILE_BYTES = 8 * 1024 * 1024


def unverified(attestation: str) -> Statement:
    """What the attestation says, before its signature is checked: where to look only."""
    try:
        return Statement.parse(json.loads(attestation)["statement"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AttestationRefused(f"not an attestation: {exc}") from None


def from_bucket(statement: Statement, s3: Any, bucket: str) -> dict[str, str]:
    """The re-draft's public files, from where the box put them."""
    where = f"{REDRAFTS}/{statement.fixture}/{statement.files.get(PRIVATE_INDEX, '')}"
    files = {}
    for path in sorted(PUBLIC_FILES):
        body = s3.get_object(Bucket=bucket, Key=f"{where}/{path}")["Body"].read(
            MAX_FILE_BYTES + 1)
        if len(body) > MAX_FILE_BYTES:
            raise AttestationRefused(f"{path} is over {MAX_FILE_BYTES} bytes")
        files[path] = body.decode("utf-8")
    return files


def _bucket_reader(region: str, name: str) -> tuple[Any, str]:
    import boto3

    account = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    return boto3.client("s3", region_name=region), f"{name}-artifacts-{account}"


def main(argv: Sequence[str] | None = None, *, specs_dir: pathlib.Path | None = None,
         audit: pathlib.Path | None = None,
         reader: Callable[[str, str], tuple[Any, str]] = _bucket_reader) -> int:
    parser = argparse.ArgumentParser(prog="scripts/adopt_fixture.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--attestation", type=pathlib.Path, required=True)
    parser.add_argument("--files", type=pathlib.Path, default=None,
                        help="a directory with the four files, instead of the bucket")
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--name", default=DEFAULT_NAME, help="the base stack's name_prefix")
    args = parser.parse_args(argv)
    try:
        attestation = args.attestation.read_text(encoding="utf-8")
        said = unverified(attestation)
        files = ({path: (args.files / path).read_text(encoding="utf-8")
                  for path in sorted(PUBLIC_FILES)} if args.files is not None
                 else from_bucket(said, *reader(args.region, args.name)))
        target, statement = contract_author.promote_attested(
            files, attestation, specs_dir=specs_dir)
    except Exception as exc:  # noqa: BLE001 - a missing file, a refused key: one line each
        kind = "" if isinstance(exc, AttestationRefused) else f"{type(exc).__name__}: "
        print(f"refused: {kind}{exc}", file=sys.stderr)
        return 1
    operator.append_audit([operator.AuditEntry(
        at=operator._audit_now(), path=f"specs/{statement.fixture}", tier="contract-author",
        before={"private.json": statement.replaces},
        after={"private.json": statement.files[PRIVATE_INDEX], "files": sorted(files)},
        justification=f"signed re-draft of run {statement.run_id}, {statement.release}",
        note="scripts/adopt_fixture.py", operator=operator.local_operator(),
    )], audit or operator.OPERATOR_AUDIT_JSONL)
    print(f"promoted {statement.fixture} into {target}: {statement.episodes} held-out week(s) "
          f"{statement.first} to {statement.last}, drafted by run {statement.run_id} on "
          f"{statement.release}")
    print("The old held-out weeks are now training history, and the holdout budget starts "
          "at zero. Commit specs/ through a pull request.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
