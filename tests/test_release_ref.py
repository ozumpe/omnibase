"""OMNI-63: the AWS box runs a release tag, and a run names the code it ran.

The Terraform checks are textual (there is no HCL parser in the dev deps) and
pin intent, not syntax — `tofu validate` is what checks syntax.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from sis.paths import PROJECT_ROOT
from sis.version import code_version

_INFRA = PROJECT_ROOT / "infra" / "aws"
# The instance itself, built by both the base stack and box/ (OMNI-169).
_BOX = _INFRA / "modules" / "box" / "main.tf"
_TAG = re.compile(r"^v\d+\.\d+\.\d+$")


def _default(variable: str, stack: Path = _INFRA) -> str:
    text = (stack / "variables.tf").read_text(encoding="utf-8")
    block = text[text.index(f'variable "{variable}"'):]
    block = block[:block.index("\n}\n")]
    match = re.search(r"^\s*default\s*=\s*(.+)$", block, re.M)
    assert match, f"{variable} has no default"
    return match.group(1).strip().strip('"')


def test_the_box_defaults_to_a_release_tag_matching_the_package_version() -> None:
    ref = _default("repo_ref")
    assert _TAG.match(ref), f"repo_ref defaults to {ref!r}, not a vX.Y.Z tag"
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "(.+)"$', pyproject, re.M)
    assert version and ref == f"v{version.group(1)}", (
        "the box's default tag and pyproject's version disagree — bump both when "
        "cutting a release (CLAUDE.md)")
    # The scheduled run's box stack must build the same release (OMNI-169).
    assert _default("repo_ref", _INFRA / "box") == ref
    assert _default("allow_branch_ref", _INFRA / "box") == "false"


def test_running_a_branch_needs_an_explicit_opt_in() -> None:
    assert _default("allow_branch_ref") == "false"
    main = _BOX.read_text(encoding="utf-8")
    assert "precondition" in main
    assert "var.allow_branch_ref" in main


def test_the_bootstrap_logs_the_code_it_runs() -> None:
    script = (PROJECT_ROOT / "scripts" / "aws_bootstrap.sh").read_text(encoding="utf-8")
    assert "rev-parse HEAD" in script and "describe --tags" in script


def test_code_version_names_this_checkout() -> None:
    version = code_version()
    head = subprocess.run(["git", "-C", str(PROJECT_ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert version["sha"] == head
    assert version["describe"] not in ("", "unknown")


def test_code_version_outside_a_repository_says_unknown(tmp_path: Path) -> None:
    assert code_version(tmp_path) == {"sha": "unknown", "describe": "unknown"}


@pytest.mark.docs  # reads docs/AWS_RUN.md: a docs-only PR must still run it
def test_the_box_knows_its_artifacts_bucket() -> None:
    # OMNI-124: the first run's sync took three attempts — the literal
    # <artifacts-bucket> placeholder, a guessed bucket, then the right one.
    user_data = (_BOX.parent / "user_data.sh.tftpl").read_text(encoding="utf-8")
    assert "export ARTIFACTS_BUCKET=${artifacts_bucket}" in user_data
    # And the loop's own name for it (OMNI-140): the config schema's env vars
    # all start with SIS_, so the bucket it syncs to cannot be the bare one.
    assert "export SIS_ARTIFACTS_BUCKET=${artifacts_bucket}" in user_data
    # Both stacks hand the module the one bucket (OMNI-169).
    base = (_INFRA / "main.tf").read_text(encoding="utf-8")
    assert "artifacts_bucket  = aws_s3_bucket.artifacts.bucket" in base
    box = (_INFRA / "box" / "main.tf").read_text(encoding="utf-8")
    assert 'artifacts_bucket  = "${var.name_prefix}-artifacts-${local.account}"' in box
    runbook = (PROJECT_ROOT / "docs" / "AWS_RUN.md").read_text(encoding="utf-8")
    assert "<artifacts-bucket>" not in runbook
    # Two uploads, the fetch of earlier runs' logs for the holdout budget
    # (OMNI-207), and reading one run's part of its folder (OMNI-144).
    assert runbook.count("s3://$ARTIFACTS_BUCKET/runs/") == 4


def test_a_new_tag_builds_a_new_box() -> None:
    # OMNI-137: repo_ref lives only in user_data, and a changed user_data used
    # to stop and start the same instance. cloud-init runs user_data on first
    # boot only, so `tofu apply` with a new release reported success and left
    # the box on the old tag, its loop killed.
    main = _BOX.read_text(encoding="utf-8")
    assert "user_data_replace_on_change = true" in main
