"""scripts/aws_secret.py — put the AWS run's credentials into Secrets Manager.

OMNI-29 (docs/AWS_RUN.md). The run box reads one JSON secret: the content of
``secrets.local.yml`` plus the LLM keys it exports at run time. This builds
that document from the local file and each provider's variable
(``$ANTHROPIC_API_KEY``, ``$GEMINI_API_KEY``, ``$OPENAI_API_KEY``, OMNI-293)
and uploads it straight to Secrets Manager — no plaintext ``secrets.aws.json``
on disk, and no credential value ever printed. Every key found goes up; the
providers the run uses (``--provider``, Anthropic by default) must have one.

Usage:
    poetry run python scripts/aws_secret.py            # dry run: where it would route
    poetry run python scripts/aws_secret.py --upload   # after `tofu apply` created the secret
    poetry run python scripts/aws_secret.py --upload --provider gemini   # a Gemini run

Dry run is the default because an upload replaces the secret's current value.
Both modes refuse a secrets file that routes the loop at the real planning
board or the engine's own repo: a run files real Jira issues, Confluence pages
and GitHub PRs, and those belong in the scratch tenant (``TES`` +
``ozumpe/testrun``), never in ``OMNI`` or ``ozumpe/omnibase``.
"""

from __future__ import annotations

import argparse
import copy
import http.client
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from sis.llm import KEY_ENV  # noqa: E402
from sis.settings import (  # noqa: E402
    FileSecretSource,
    Settings,
    load_settings,
    space_keys,
    version_control_base,
)

DEFAULT_SECRET_ID = "sis/first-run/credentials"  # infra/aws variables.tf secret_name
DEFAULT_REGION = "us-east-1"

# Where a run must never file artifacts. The planning board is where humans
# track the engine's own work; the engine repo is the code under development.
PROTECTED_JIRA_PROJECTS = frozenset({"OMNI"})
PROTECTED_REPOS = frozenset({"ozumpe/omnibase"})
# SD is the engine's own docs space; a run's specs and charter go to a scratch one.
PROTECTED_CONFLUENCE_SPACES = frozenset({"SD"})


def build_payload(raw: dict[str, Any], keys: Mapping[str, str]) -> dict[str, Any]:
    """The secret document: the local secrets plus ``<provider>.api_key`` for each of *keys*.

    Nested under the provider's name because that is where the box's
    ``jq -r .<provider>.api_key`` reads it, and where ``sis.settings`` finds
    a key whose variable is unset. Empty keys are left out.
    """
    payload = copy.deepcopy(raw)
    for provider, key in keys.items():
        if not key:
            continue
        section = payload.get(provider)
        payload[provider] = {**(section if isinstance(section, dict) else {}),
                             "api_key": key}
    return payload


def existing_key(raw: dict[str, Any], provider: str) -> str:
    """*provider*'s ``<provider>.api_key`` already in the secrets file, or ''.

    Anthropic's may also be the flat ``anthropic_api_key`` older files used.
    """
    section = raw.get(provider)
    if isinstance(section, dict):
        return str(section.get("api_key") or "")
    return str(raw.get("anthropic_api_key") or "") if provider == "anthropic" else ""


def existing_anthropic_key(raw: dict[str, Any]) -> str:
    """An ``anthropic.api_key`` already carried in the secrets file, or ''."""
    return existing_key(raw, "anthropic")


def resolve_key(raw: dict[str, Any], environ: Mapping[str, str],
                provider: str) -> tuple[str, str, list[str]]:
    """*provider*'s key to upload, where it came from, and warnings about the choice.

    Its variable (``KEY_ENV``) wins over the file, as ``$ANTHROPIC_API_KEY``
    always has. A stale key exported in the shell used to win silently over
    the one in ``secrets.local.yml``, so when both are set and differ that is
    said. Surrounding whitespace (a pasted newline) is trimmed.
    """
    variable = KEY_ENV[provider]
    from_env = environ.get(variable, "").strip()
    from_file = existing_key(raw, provider).strip()
    warnings: list[str] = []
    if from_env and from_file and from_env != from_file:
        warnings.append(
            f"${variable} (ending {key_hint(from_env)}) differs from the key in "
            f"the secrets file (ending {key_hint(from_file)}); using ${variable}. "
            "Unset it to upload the file's key.")
    if from_env:
        return from_env, f"${variable}", warnings
    if from_file:
        return from_file, f"the secrets file ({provider}.api_key)", warnings
    return "", "", warnings


def resolve_anthropic_key(raw: dict[str, Any],
                          environ: Mapping[str, str]) -> tuple[str, str, list[str]]:
    """:func:`resolve_key` for Anthropic."""
    return resolve_key(raw, environ, "anthropic")


def key_hint(key: str) -> str:
    """The key's last four characters, to compare with the Anthropic console; never more."""
    return "…" + key[-4:] if len(key) >= 12 else "(too short to be a key)"


def check_anthropic_key(key: str) -> str | None:
    """None if Anthropic accepts the key, else why not. Free: ``GET /v1/models``.

    Plain urllib, so the upload needs no ``anthropic`` SDK on the laptop.
    """
    if not key.startswith("sk-ant-") or any(c.isspace() for c in key):
        return "it does not look like an Anthropic API key (sk-ant-…, no spaces)"
    request = urllib.request.Request(
        "https://api.anthropic.com/v1/models?limit=1",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(request, timeout=20):
            return None
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return "Anthropic rejected it (401 invalid x-api-key)"
        return f"Anthropic answered HTTP {exc.code}"
    except (OSError, http.client.HTTPException) as exc:
        # OSError covers URLError, timeouts and a reset socket; HTTPException a
        # response cut off mid-read (RemoteDisconnected, IncompleteRead).
        return f"Anthropic could not be reached ({exc!r})"


def _check_get(provider: str, url: str, headers: dict[str, str]) -> str | None:
    """None if a free ``GET`` *url* with *headers* is answered, else why not."""
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20):
            return None
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403):
            return f"{provider} rejected it (HTTP {exc.code})"
        return f"{provider} answered HTTP {exc.code}"
    except (OSError, http.client.HTTPException) as exc:
        return f"{provider} could not be reached ({exc!r})"


def check_key(provider: str, key: str) -> str | None:
    """None if *provider* accepts *key*, else why not. Free: each lists its models.

    The base URLs are the configuration's (``adapters.<provider>_base_url``),
    as the run's own clients use them.
    """
    if provider == "anthropic":
        return check_anthropic_key(key)
    if any(c.isspace() for c in key):
        return "it does not look like an API key (it has spaces)"
    from sis import config

    if provider == "gemini":
        base = str(config.get("adapters.gemini_base_url")).rstrip("/")
        return _check_get("Gemini", f"{base}/models?pageSize=1", {"x-goog-api-key": key})
    if provider == "openai":
        base = str(config.get("adapters.openai_base_url")).rstrip("/")
        return _check_get("the openai provider", f"{base}/models",
                          {"Authorization": f"Bearer {key}"})
    return f"no key check for provider {provider!r}"


def routing_problems(settings: Settings) -> list[str]:
    """Why these settings must not be uploaded for a run, or [] if they may."""
    problems: list[str] = []
    if settings.atlassian is None:
        problems.append("no Atlassian credentials (atlassian.base_url + api_token)")
    elif settings.atlassian.jira_project.upper() in PROTECTED_JIRA_PROJECTS:
        problems.append(
            f"jira_project is {settings.atlassian.jira_project!r} — the run would file "
            "real issues on the planning board; point it at the scratch project (TES)"
        )
    if settings.atlassian is not None:
        protected = sorted(f"{role}_space" for role, key in space_keys(settings).items()
                           if key.upper() in PROTECTED_CONFLUENCE_SPACES)
        if protected:
            problems.append(
                f"{', '.join(protected)} is the real docs space (SD) — the run would "
                "write real Confluence pages there; point it at a scratch space"
            )
    if settings.github is None:
        problems.append("no GitHub credentials (github.token)")
    else:
        repo = f"{settings.github.owner}/{settings.github.repo}".lower()
        if repo in PROTECTED_REPOS:
            problems.append(
                f"github repo is {repo!r} — the run would open PRs against the engine "
                "itself; point it at the throwaway repo (ozumpe/testrun)"
            )
    return problems


def describe(settings: Settings, keys: Mapping[str, str]) -> list[str]:
    """Human-readable, value-free summary: where the run routes, what is set."""
    lines = ["Routing (not secret):"]
    if settings.atlassian is not None:
        spaces = ", ".join(sorted(set(space_keys(settings).values())))
        lines.append(f"  Jira project     {settings.atlassian.jira_project}")
        lines.append(f"  Confluence       {settings.atlassian.base_url}  spaces: {spaces}")
    if settings.github is not None:
        lines.append(f"  GitHub           {settings.github.owner}/{settings.github.repo}"
                     f"  (base branch {version_control_base(settings)})")
    lines.append("Credentials (presence only, never values):")
    for name, present in (
        ("Atlassian API token", settings.atlassian is not None
         and bool(settings.atlassian.api_token)),
        ("GitHub token", settings.github is not None and bool(settings.github.token)),
        *((f"{provider} API key", bool(keys.get(provider))) for provider in KEY_ENV),
    ):
        lines.append(f"  {'✓' if present else '✗'} {name}")
    return lines


def upload(payload: dict[str, Any], secret_id: str, region: str) -> str:
    """put-secret-value; returns the new version id. The value never touches disk."""
    import boto3  # lazy: `poetry install --with real`

    client = boto3.client("secretsmanager", region_name=region)
    response = client.put_secret_value(SecretId=secret_id, SecretString=json.dumps(payload))
    return str(response.get("VersionId", "?"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Put the AWS run's credentials into Secrets Manager (OMNI-29).")
    parser.add_argument("--upload", action="store_true",
                        help="actually put the value (default: dry run)")
    parser.add_argument("--secrets-file", default=str(REPO_ROOT / "secrets.local.yml"))
    parser.add_argument("--secret-id", default=DEFAULT_SECRET_ID)
    parser.add_argument("--provider", action="append", choices=sorted(KEY_ENV),
                        help="an LLM provider the run uses, whose key must be there "
                             "(repeat for several; default: anthropic)")
    parser.add_argument("--skip-key-check", action="store_true",
                        help="upload without first asking each provider whether it "
                             "accepts its key")
    parser.add_argument("--region", default=DEFAULT_REGION)
    args = parser.parse_args(argv)
    needed = sorted(set(args.provider or ["anthropic"]))

    path = pathlib.Path(args.secrets_file)
    if not path.exists():
        print(f"✗ {path} not found — copy secrets.example.yml and fill it in first.")
        return 1
    raw = FileSecretSource(path).load()
    settings = load_settings(FileSecretSource(path))
    keys: dict[str, str] = {}
    sources: dict[str, str] = {}
    warnings: list[str] = []
    for provider in KEY_ENV:
        key, source, said = resolve_key(raw, dict(os.environ), provider)
        if key:
            keys[provider], sources[provider] = key, source
        warnings.extend(said)

    print("\n".join(describe(settings, keys)))
    for provider, key in keys.items():
        print(f"  {provider} key from {sources[provider]}, ending {key_hint(key)}")
    for warning in warnings:
        print(f"  ! {warning}")
    problems = routing_problems(settings)
    if problems:
        print("\n✗ Refusing: " + "; ".join(problems))
        return 1
    missing = [provider for provider in needed if not keys.get(provider)]
    if not args.upload:
        if not args.skip_key_check:
            for provider, key in keys.items():
                rejected = check_key(provider, key)
                print(f"  ✓ {provider} accepts the key" if rejected is None
                      else f"  ✗ {provider} key: {rejected}")
        print(f"\nDry run. With --upload this becomes {args.secret_id!r} in {args.region}."
              + "".join(f"\nExport {KEY_ENV[p]} or set {p}.api_key in the file first."
                        for p in missing))
        return 0
    if missing:
        print("\n✗ Refusing: " + "; ".join(f"{KEY_ENV[p]} is not set" for p in missing)
              + " (the run's proposer or reviewer needs it).")
        return 1
    upload_keys = dict(keys)
    if not args.skip_key_check:
        for provider, key in keys.items():
            rejected = check_key(provider, key)
            if rejected is not None:
                if provider in needed:
                    print(f"\n✗ Refusing: the {provider} key ending {key_hint(key)}: "
                          f"{rejected}. Pass --skip-key-check to upload it anyway.")
                    return 1
                print(f"  ! Skipping unneeded {provider} key ending {key_hint(key)}: {rejected}")
                upload_keys.pop(provider, None)
            else:
                print(f"  ✓ {provider} accepts the key")
    version = upload(build_payload(raw, upload_keys), args.secret_id, args.region)
    print(f"\n✓ Uploaded {args.secret_id!r} in {args.region} (version {version}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
