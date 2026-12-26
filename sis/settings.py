"""sis.settings — configuration & secrets loading, environment-portable.

The same code path works in two deployments, chosen by ``SIS_ENV``:

- ``local`` (default): secrets come from a **gitignored** YAML file
  (``secrets.local.yml`` by default, override with ``SIS_SECRETS_FILE``),
  falling back to ``SIS_*`` environment variables if the file is absent.
- ``aws``: secrets come from **AWS Secrets Manager** (the secret id is
  ``SIS_AWS_SECRET_ID``; the region is ``SIS_AWS_REGION`` or the AWS default).

Whichever source is used, it yields the same flat dict of keys, which is
parsed into typed, frozen settings objects. Credential fields are
**masked in repr()** so tokens never leak into logs or tracebacks.

Nothing here imports ``yaml`` or ``boto3`` at module load — those are
optional (``poetry install --with real``) and imported lazily, so local
in-memory runs need neither.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Protocol

from sis import config

DEFAULT_SECRETS_FILE = "secrets.local.yml"
_MASK = "***redacted***"


def _mask(value: str) -> str:
    """Show only the last 4 chars of a secret, masking the rest."""
    if not value:
        return ""
    return f"{_MASK}{value[-4:]}" if len(value) > 4 else _MASK


# --------------------------------------------------------------------------
# Typed settings (frozen; secrets masked in repr)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AtlassianSettings:
    base_url: str  # e.g. https://olafzumpe.atlassian.net
    email: str
    api_token: str = field(repr=False)
    cloud_id: str | None = None
    spec_space: str = "SD"
    proposal_space: str = "PROPOSALS"
    charter_space: str = "SD"  # top-level charter (CEO.set_charter) lives here
    jira_project: str = "SD"  # Jira project key for created epics/stories

    def __repr__(self) -> str:
        return (f"AtlassianSettings(base_url={self.base_url!r}, email={self.email!r}, "
                f"api_token={_mask(self.api_token)!r}, cloud_id={self.cloud_id!r})")


@dataclass(frozen=True)
class GitHubSettings:
    token: str = field(repr=False)
    owner: str = ""
    repo: str = ""
    default_base: str = "main"

    def __repr__(self) -> str:
        return (f"GitHubSettings(owner={self.owner!r}, repo={self.repo!r}, "
                f"token={_mask(self.token)!r}, default_base={self.default_base!r})")


@dataclass(frozen=True)
class AwsSettings:
    region: str = "us-east-1"
    secret_id: str | None = None


@dataclass(frozen=True)
class FrontendSettings:
    """OAuth credentials for the operator UI (OMNI-28).

    Credentials, so they live here rather than in ``config.yml`` — that file is
    committed. Which *provider* to use and who may sign in are configuration
    and stay in the schema; the client secret and the cookie key are not.
    """

    oauth_key: str = field(repr=False, default="")
    oauth_secret: str = field(repr=False, default="")
    # Signs the session cookie. Generated per-process when unset, which logs
    # everyone out on restart — correct for a single-operator tool, and far
    # better than shipping a constant that would let anyone forge a session.
    cookie_secret: str = field(repr=False, default="")

    def __repr__(self) -> str:
        return (f"FrontendSettings(oauth_key={_mask(self.oauth_key)!r}, "
                f"oauth_secret={_mask(self.oauth_secret)!r}, "
                f"cookie_secret={_mask(self.cookie_secret)!r})")


@dataclass(frozen=True)
class Settings:
    env: str = "local"
    adapters: str = "memory"  # "memory" | "real"
    atlassian: AtlassianSettings | None = None
    github: GitHubSettings | None = None
    aws: AwsSettings | None = None
    frontend: FrontendSettings | None = None
    # LLM provider -> API key, from each ``<provider>: {api_key: ...}`` block
    # (OMNI-275). Never shown: repr leaves it out.
    llm_keys: Mapping[str, str] = field(default_factory=dict, repr=False)

    def require_atlassian(self) -> AtlassianSettings:
        if self.atlassian is None:
            raise RuntimeError("Atlassian settings missing — check your secrets source")
        return self.atlassian

    def require_github(self) -> GitHubSettings:
        if self.github is None:
            raise RuntimeError("GitHub settings missing — check your secrets source")
        return self.github


# --------------------------------------------------------------------------
# Secret sources
# --------------------------------------------------------------------------


class SecretSource(Protocol):
    def load(self) -> dict[str, Any]: ...


class FileSecretSource:
    """Reads a flat secrets mapping from a YAML (or JSON) file on disk."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        text = self.path.read_text(encoding="utf-8")
        try:
            import yaml  # lazy: only needed for the file source
        except ModuleNotFoundError:
            return dict(json.loads(text))  # YAML is a superset; plain JSON still parses
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError(f"{self.path} must contain a top-level mapping")
        return dict(data)


class EnvSecretSource:
    """Reads secrets from ``SIS_*`` environment variables.

    Maps e.g. ``SIS_ATLASSIAN_API_TOKEN`` → ``atlassian_api_token``.

    Everything :mod:`sis.config` declares is skipped: those variables are
    *configuration*, they share the ``SIS_`` prefix by history, and scooping
    them up here would file ``SIS_BUDGET_USD`` as a credential named
    ``budget_usd``. The exclusion used to be a hand-written list of five names,
    which was correct when there were five and quietly wrong once the engine had
    twenty-seven — deriving it from the schema is what keeps it correct.
    """

    PREFIX = "SIS_"

    def load(self) -> dict[str, Any]:
        not_secrets = {key.env for key in config.SCHEMA}
        out: dict[str, Any] = {}
        for key, value in os.environ.items():
            if key.startswith(self.PREFIX) and key not in not_secrets:
                out[key[len(self.PREFIX):].lower()] = value
        return out


class AwsSecretsManagerSource:
    """Reads a JSON secret blob from AWS Secrets Manager (used in the cloud)."""

    def __init__(self, secret_id: str, region: str | None = None) -> None:
        self.secret_id = secret_id
        self.region = region

    def load(self) -> dict[str, Any]:
        import boto3  # lazy: only needed in the AWS deployment

        client = boto3.client("secretsmanager", region_name=self.region)
        response = client.get_secret_value(SecretId=self.secret_id)
        payload = response.get("SecretString") or "{}"
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("Secrets Manager payload must be a JSON object")
        return dict(data)


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------


def _build_settings(env: str, adapters: str, raw: dict[str, Any]) -> Settings:
    """Map a flat secrets dict onto the typed settings objects.

    Recognised keys (flat): atlassian_base_url, atlassian_email,
    atlassian_api_token, atlassian_cloud_id, atlassian_spec_space,
    atlassian_proposal_space, github_token, github_owner, github_repo,
    aws_region, aws_secret_id. Nested dicts (``atlassian: {...}``) are also
    accepted and flattened.
    """
    flat: dict[str, Any] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            for subkey, subval in value.items():
                flat[f"{key}_{subkey}"] = subval
        else:
            flat[key] = value

    atlassian: AtlassianSettings | None = None
    if flat.get("atlassian_base_url") and flat.get("atlassian_api_token"):
        atlassian = AtlassianSettings(
            base_url=str(flat["atlassian_base_url"]),
            email=str(flat.get("atlassian_email", "")),
            api_token=str(flat["atlassian_api_token"]),
            cloud_id=_opt_str(flat.get("atlassian_cloud_id")),
            spec_space=str(flat.get("atlassian_spec_space", "SD")),
            proposal_space=str(flat.get("atlassian_proposal_space", "PROPOSALS")),
            charter_space=str(flat.get("atlassian_charter_space", "SD")),
            jira_project=str(flat.get("atlassian_jira_project", "SD")),
        )

    github: GitHubSettings | None = None
    if flat.get("github_token"):
        github = GitHubSettings(
            token=str(flat["github_token"]),
            owner=str(flat.get("github_owner", "")),
            repo=str(flat.get("github_repo", "")),
            default_base=str(flat.get("github_default_base", "main")),
        )

    aws = AwsSettings(
        region=str(flat.get("aws_region") or config.get("adapters.aws_region")),
        secret_id=_opt_str(flat.get("aws_secret_id")),
    )

    frontend = FrontendSettings(
        oauth_key=str(flat.get("frontend_oauth_key", "")),
        oauth_secret=str(flat.get("frontend_oauth_secret", "")),
        cookie_secret=str(flat.get("frontend_cookie_secret", "")),
    )

    llm_keys = {key.removesuffix("_api_key"): str(value).strip()
                for key, value in flat.items()
                if key.endswith("_api_key") and value and str(value).strip()}

    return Settings(
        env=env, adapters=adapters, atlassian=atlassian, github=github, aws=aws,
        frontend=frontend, llm_keys=llm_keys,
    )


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _select_source() -> SecretSource:
    adapters = config.config().adapters
    if adapters.env == "aws":
        if not adapters.aws_secret_id:
            raise RuntimeError("adapters.env=aws requires adapters.aws_secret_id")
        return AwsSecretsManagerSource(adapters.aws_secret_id, adapters.aws_region)
    secrets_file = Path(adapters.secrets_file)
    if secrets_file.exists():
        return FileSecretSource(secrets_file)
    return EnvSecretSource()


def load_settings(source: SecretSource | None = None) -> Settings:
    """Load typed settings from the chosen secret source (auto-selected if None).

    Always reads the source. The convenience accessors below go through
    :func:`cached_settings` instead — see the note there.
    """
    settings = config.config().adapters
    env, adapters = settings.env, settings.mode
    src = source if source is not None else _select_source()
    try:
        raw = src.load()
    except FileNotFoundError:
        raw = {}
    return _build_settings(env, adapters, raw)


_CACHED: Settings | None = None


def cached_settings() -> Settings:
    """Process-wide cached settings, for accessors called on the hot path.

    ``space_keys()`` and ``version_control_base()`` are invoked several times
    per cycle from inside the Ray actors, and each call used to re-read and
    re-parse the whole secrets source — a redundant file read locally, and a
    redundant **Secrets Manager round-trip** under ``SIS_ENV=aws``. ``Settings``
    is frozen and a process's credentials do not change under it, so one load
    per process is enough.

    Only the no-argument path is cached: ``load_settings(source)`` still reads
    every time, so explicit-source callers (tests, ``check_connections.py``) are
    unaffected. Call :func:`reset_settings_cache` if you mutate the environment
    and need the next read to pick it up.
    """
    global _CACHED
    if _CACHED is None:
        _CACHED = load_settings()
    return _CACHED


def reset_settings_cache() -> None:
    """Drop the cached settings — for tests/tools that change the environment."""
    global _CACHED
    _CACHED = None


# Confluence space keys the org writes to when no Atlassian integration is
# configured (the in-memory path). Real runs use the AtlassianSettings values,
# so the space keys are configuration — not constants baked into the roles.
DEFAULT_SPACES: dict[str, str] = {
    "proposal": "PROPOSALS",
    "spec": "SPECS",
    "charter": "CHARTER",
}


def space_keys(settings: Settings | None = None) -> dict[str, str]:
    """Confluence space keys the org writes to: proposal / spec / charter.

    Sourced from :class:`AtlassianSettings` so a real tenant's spaces are
    configurable, not hardcoded. Falls back to :data:`DEFAULT_SPACES` when no
    Atlassian integration is configured (e.g. the default in-memory run), which
    keeps the local path credential-free and unchanged.
    """
    resolved = settings if settings is not None else cached_settings()
    atl = resolved.atlassian
    if atl is None:
        return dict(DEFAULT_SPACES)
    return {
        "proposal": atl.proposal_space,
        "spec": atl.spec_space,
        "charter": atl.charter_space,
    }


def version_control_base(settings: Settings | None = None) -> str:
    """The branch the loop forks feature branches from — GitHub's default base.

    Sourced from :class:`GitHubSettings` so it stays consistent with what
    ``VersionControl.live_target_source`` reads the merged target from. Falls
    back to ``"main"`` when no GitHub integration is configured (the in-memory
    path), which keeps the local run unchanged. See KNOWN_ISSUES.md M4.
    """
    resolved = settings if settings is not None else cached_settings()
    return resolved.github.default_base if resolved.github else "main"


def llm_key(provider: str, env_name: str | None) -> str | None:
    """An LLM provider's API key (OMNI-275): the variable *env_name* if set,
    else the secrets source's ``<provider>.api_key``; None if neither has one.

    A secrets source that cannot be read holds no key: the provider then
    refuses the call, which is where a missing key should show.
    """
    if env_name:
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    try:
        return cached_settings().llm_keys.get(provider) or None
    except Exception:  # noqa: BLE001 - an unreadable source holds no key
        return None


# An environment variable with such a name holds a credential.
_SECRET_NAME = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD)$", re.IGNORECASE)


def known_secrets() -> set[str]:
    """Every credential this process holds, to strip from what it records (OMNI-346).

    The environment's, by variable name, and the secrets source's.
    """
    found = {value.strip() for name, value in os.environ.items() if _SECRET_NAME.search(name)}
    try:
        held = cached_settings()
    except Exception:  # noqa: BLE001 - a source nobody can read gave nobody a key
        return {s for s in found if s}
    found.update(held.llm_keys.values())
    if held.atlassian is not None:
        found.add(held.atlassian.api_token)
        if held.atlassian.email and held.atlassian.api_token:
            pair = f"{held.atlassian.email}:{held.atlassian.api_token}".encode()
            found.add(base64.b64encode(pair).decode("ascii"))
    if held.github is not None:
        found.add(held.github.token)
    if held.frontend is not None:
        found.update((held.frontend.oauth_key, held.frontend.oauth_secret,
                      held.frontend.cookie_secret))
    return {s for s in found if s}


def settings_summary(settings: Settings) -> dict[str, Any]:
    """A safe, log-friendly view of which integrations are configured (no secrets)."""
    return {
        "env": settings.env,
        "adapters": settings.adapters,
        "atlassian_configured": settings.atlassian is not None,
        "github_configured": settings.github is not None,
        "llm_keys_configured": sorted(settings.llm_keys),
        "aws_region": settings.aws.region if settings.aws else None,
        # Touch dataclass fields so a refactor that drops repr-masking is caught.
        "credential_fields_masked": [f.name for f in fields(AtlassianSettings) if not f.repr],
    }
