"""scripts/runner_policy.py — the scheduled runner's IAM policy for your account (OMNI-273).

    poetry run python scripts/runner_policy.py            # aws.account_id, secrets.local.yml
    poetry run python scripts/runner_policy.py --account-id 123456789012

The repository holds only ``infra/aws/scheduled_runner_policy.template.json``,
with ``${account_id}`` where your AWS account ID goes. This writes the policy
you give the scheduled task's IAM user to
``infra/aws/scheduled_runner_policy.local.json`` (gitignored), filled in from
``--account-id`` or, without it, ``aws.account_id`` in the local secrets file
(``adapters.secrets_file``). Nothing is sent anywhere.

Exit 1 if no account ID is given or it is not twelve digits.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis import config  # noqa: E402
from sis.paths import PROJECT_ROOT  # noqa: E402

TEMPLATE = PROJECT_ROOT / "infra" / "aws" / "scheduled_runner_policy.template.json"
OUT = PROJECT_ROOT / "infra" / "aws" / "scheduled_runner_policy.local.json"
PLACEHOLDER = "${account_id}"
_ACCOUNT = re.compile(r"\d{12}")


def render(template: str, account_id: str) -> str:
    """*template* with *account_id* filled in. Pure; raises ValueError on a bad ID."""
    if not _ACCOUNT.fullmatch(account_id):
        raise ValueError(f"an AWS account ID is twelve digits, not {account_id!r}")
    if PLACEHOLDER not in template:
        raise ValueError(f"the template has no {PLACEHOLDER} to fill in")
    filled = template.replace(PLACEHOLDER, account_id)
    if "${" in filled:
        raise ValueError("the template has a placeholder this script does not fill in")
    json.loads(filled)
    return filled


def account_from(secrets: pathlib.Path) -> str | None:
    """``aws.account_id`` from the local secrets file, or None if it has none."""
    if not secrets.exists():
        return None
    import yaml

    data: Any = yaml.safe_load(secrets.read_text(encoding="utf-8")) or {}
    aws = data.get("aws") if isinstance(data, dict) else None
    value = aws.get("account_id") if isinstance(aws, dict) else None
    if value is not None and not isinstance(value, str):
        # Unquoted, YAML reads a number: a leading zero is dropped, or the
        # digits are read as octal. Neither can be undone here.
        raise ValueError(f"quote aws.account_id in {secrets}: YAML read it as a number")
    return (value.strip() or None) if value is not None else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/runner_policy.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account-id", default=None)
    parser.add_argument("--secrets", type=pathlib.Path, default=None,
                        help="the local secrets file (default: adapters.secrets_file)")
    parser.add_argument("--out", type=pathlib.Path, default=OUT)
    args = parser.parse_args(argv)
    secrets = args.secrets or PROJECT_ROOT / str(config.get("adapters.secrets_file"))
    try:
        account = args.account_id or account_from(secrets)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    if account is None:
        print(f"refused: no account ID; pass --account-id or set aws.account_id in {secrets}",
              file=sys.stderr)
        return 1
    try:
        policy = render(TEMPLATE.read_text(encoding="utf-8"), account)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    args.out.write_text(policy, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
