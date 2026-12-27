"""The docs name only files, functions and config keys that exist.

Docs drift by naming things the code has since renamed or removed. Every
backticked repository path (``sis/…``, ``scripts/…``, ``tests/…``, ``docs/…``,
``infra/…``, ``specs/…``, ``hooks/…``, ``.github/…``), every ``module.name`` of a
``sis`` module, and every ``section.key`` of a config section in the Markdown
outside the history files must resolve. Fenced code blocks are not checked.
"""

from __future__ import annotations

import ast
import functools
import pathlib
import re

import pytest

from sis.paths import PROJECT_ROOT

pytestmark = pytest.mark.docs

# History: these record what was true when written, so old names stay.
_HISTORY = {"CHANGELOG.md", "docs/KNOWN_ISSUES.md"}
_SKIP_DIRS = {".git", ".venv", "node_modules", "runtime", ".pytest_cache"}
_PREFIXES = ("sis/", "scripts/", "tests/", "docs/", "infra/", "specs/", "hooks/",
             ".github/")
_PATH = re.compile(r"^[\w.-]+(/[\w.-]+)+$")
_DOTTED = re.compile(r"(?:sis\.)?(\w+)\.(\w+)(?:\(\))?")
# Named on purpose though absent: a design not built, a file each operator makes.
_ALLOWED = {
    ("docs/DELIVERY_CONTRACT.md", "sis/delivery.py"),
    ("docs/AWS_RUN.md", "infra/aws/terraform.tfvars"),
    ("docs/AWS_RUN.md", "infra/aws/scheduled_runner_policy.local.json"),   # gitignored, rendered
    ("docs/CLASS2_CONTRACT.md", "contract.gates()"),
    ("docs/ENGINE_RULES.md", "specs/fixture_signer.pem"),   # a human adds it (OMNI-215)
}


def _docs() -> list[pathlib.Path]:
    out = []
    for path in PROJECT_ROOT.rglob("*.md"):
        rel = path.relative_to(PROJECT_ROOT)
        if set(rel.parts) & _SKIP_DIRS or rel.as_posix() in _HISTORY or path.is_symlink():
            continue
        out.append(path)
    return sorted(out)


@functools.cache
def _config_keys() -> frozenset[tuple[str, str]]:
    text = (PROJECT_ROOT / "sis" / "config.py").read_text(encoding="utf-8")
    return frozenset(re.findall(r'Key\(\s*"(\w+)",\s*"(\w+)"', text))


@functools.cache
def _names(module: str) -> frozenset[str] | None:
    path = PROJECT_ROOT / "sis" / f"{module}.py"
    if not path.exists():
        return None
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return frozenset(names)


def _unfenced(text: str) -> str:
    """*text* without its fenced code blocks, each kept as its blank lines so line numbers hold."""
    return re.sub(r"```.*?```", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)


def stale_references(rel: str, text: str) -> list[str]:
    """What the doc at *rel* names in backticks that does not exist."""
    text = _unfenced(text)
    sections = {a for a, _ in _config_keys()}
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for token in re.findall(r"`([^`\n]+)`", line):
            token = token.strip()
            if any(c in token for c in " <>*{}$") or (rel, token) in _ALLOWED:
                continue
            if _PATH.match(token):
                if (token.startswith(_PREFIXES) and not token.endswith("/")
                        and "private" not in token and not token.startswith("specs/_")
                        and not (PROJECT_ROOT / token).exists()):
                    found.append(f"{rel}:{number}: no file {token}")
                continue
            dotted = _DOTTED.fullmatch(token)
            if dotted is None:
                continue
            module, name = dotted.groups()
            if name in {"py", "md", "yml", "json", "jsonl", "log", "toml"}:
                continue  # a file name, not module.name
            if module in sections and (module, name) not in _config_keys() \
                    and _names(module) is None:
                found.append(f"{rel}:{number}: no config key {token}")
            elif (names := _names(module)) is not None and name not in names \
                    and (module, name) not in _config_keys():
                found.append(f"{rel}:{number}: sis/{module}.py has no {name}")
    return found


def test_the_docs_name_only_what_exists() -> None:
    stale = [line for doc in _docs()
             for line in stale_references(doc.relative_to(PROJECT_ROOT).as_posix(),
                                          doc.read_text(encoding="utf-8"))]
    assert not stale, "docs name what no longer exists:\n" + "\n".join(stale)


def test_the_check_sees_a_stale_name() -> None:
    # The negative control: a check that never fires proves nothing.
    found = stale_references(
        "docs/x.md", "See `sis/no_such_module.py`, `gauntlet.no_such_fn`, "
        "`sandbox.no_such_key` and `gauntlet.validate`.\n"
        "```\n`sis/ignored_in_a_fence.py`\n```\n")
    assert found == ["docs/x.md:1: no file sis/no_such_module.py",
                     "docs/x.md:1: sis/gauntlet.py has no no_such_fn",
                     "docs/x.md:1: no config key sandbox.no_such_key"], found


# --- OMNI-272: files named without backticks, and fixed defects still called open ---

# Repository files the docs name as plain words, which the backtick check misses.
_REPO_FILE = re.compile(r"\b(CODEOWNERS|Caddyfile|Dockerfile(?:\.[\w-]+)?)\b")
_ABSENT_ON_PURPOSE = {
    ("docs/OPERATOR_FRONTEND.md", "Caddyfile"),
    ("docs/OPERATOR_FRONTEND.md", "Dockerfile.frontend"),
}
# A sentence that calls a defect open.
_CALLED_OPEN = re.compile(r"known [\w-]+ defect|defect is still open|not (?:yet )?fixed|is unfixed",
                          re.I)


@functools.cache
def _resolved_keys() -> frozenset[str]:
    """The Jira keys under KNOWN_ISSUES' Resolved sections."""
    text = (PROJECT_ROOT / "docs" / "KNOWN_ISSUES.md").read_text(encoding="utf-8")
    keys: set[str] = set()
    resolved = False
    for line in text.splitlines():
        if line.startswith("## "):
            resolved = line.startswith("## Resolved")
        elif resolved:
            keys.update(re.findall(r"\[(OMNI-\d+)\]", line))
    return frozenset(keys)


def contradictions(rel: str, text: str, resolved: frozenset[str]) -> list[str]:
    """Plain-word repository files that do not exist, and fixed defects called open."""
    text = _unfenced(text)
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for name in _REPO_FILE.findall(line):
            if name == "Dockerfile" or (rel, name) in _ABSENT_ON_PURPOSE:
                continue
            if not any((PROJECT_ROOT / where / name).exists() for where in ("", ".github")):
                found.append(f"{rel}:{number}: no file {name}")
        if _CALLED_OPEN.search(line):
            for key in sorted(set(re.findall(r"OMNI-\d+", line)) & resolved):
                found.append(f"{rel}:{number}: calls {key} open, but it is resolved")
    return found


def test_the_docs_contradict_neither_the_tree_nor_the_known_issues() -> None:
    found = [line for doc in _docs()
             for line in contradictions(doc.relative_to(PROJECT_ROOT).as_posix(),
                                        doc.read_text(encoding="utf-8"), _resolved_keys())]
    assert not found, "docs contradict the repository:\n" + "\n".join(found)


def test_the_contradiction_check_fires() -> None:
    # Negative control, in the shapes the mid-point review found (OMNI-272).
    found = contradictions(
        "DESIGN.md",
        "Branch protection + CODEOWNERS.\n"
        "The console has a known authentication defect (OMNI-53).\n"
        "Built from Dockerfile.gauntlet; OMNI-53 is fixed.\n",
        frozenset({"OMNI-53"}))
    assert found == ["DESIGN.md:1: no file CODEOWNERS",
                     "DESIGN.md:2: calls OMNI-53 open, but it is resolved"], found
