"""Write the docker sandbox's gate tools, pinned and hash-locked, from poetry.lock.

``Dockerfile.gauntlet`` installs the tools the gates run inside the sandbox
(mypy, pytest) from ``gauntlet-requirements.txt`` with
``pip --require-hashes --no-deps``, so the image runs the versions CI and the
subprocess sandbox run, never whatever was newest when it was built (OMNI-83,
L38). The file lists those tools and everything they need on the image's
platform (CPython 3.14, Linux), each with every hash ``poetry.lock`` records.

The image carries the file's sha256 as a label, and
``gauntlet.ensure_sandbox_ready`` refuses an image built from other pins. This
script writes that label line into the Dockerfile too.

    poetry run python scripts/gauntlet_requirements.py           # write both
    poetry run python scripts/gauntlet_requirements.py --check   # exit 1 if stale

Run it after ``poetry lock`` changes one of these packages, then rebuild the image.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from packaging.markers import Marker

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "poetry.lock"
REQUIREMENTS = ROOT / "gauntlet-requirements.txt"
DOCKERFILE = ROOT / "Dockerfile.gauntlet"

# What the gates run inside the sandbox. Not hypothesis: the invariant gate's
# harness, which generates the inputs, runs on the host (OMNI-146).
TOOLS = ("mypy", "pytest")
# The image's platform (python:3.14-slim), for the lock's environment markers.
IMAGE_ENV = {
    "python_version": "3.14", "python_full_version": "3.14.0",
    "implementation_name": "cpython", "platform_python_implementation": "CPython",
    "sys_platform": "linux", "platform_system": "Linux", "os_name": "posix",
    "platform_machine": "x86_64", "extra": "",
}
LABEL = "sis.gauntlet.requirements"
_LABEL_LINE = re.compile(rf"^LABEL {re.escape(LABEL)}=\S*$", re.M)

HEADER = (
    "# The docker sandbox's gate tools, pinned and hash-locked (OMNI-83).\n"
    "# Generated from poetry.lock by scripts/gauntlet_requirements.py; do not edit.\n"
    "# Dockerfile.gauntlet installs it with pip --require-hashes --no-deps.\n"
)


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _applies(spec: Any) -> bool:
    """Whether a lock dependency entry applies on the image's platform."""
    if isinstance(spec, list):
        return any(_applies(s) for s in spec)
    if isinstance(spec, Mapping):
        if spec.get("optional"):
            return False
        markers = spec.get("markers")
        return markers is None or Marker(str(markers)).evaluate(dict(IMAGE_ENV))
    return True


def closure(packages: Mapping[str, Mapping[str, Any]], roots: tuple[str, ...]) -> list[str]:
    """The roots and everything they need on the image's platform. Pure."""
    seen: set[str] = set()
    todo = [_canonical(r) for r in roots]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        if name not in packages:
            raise SystemExit(f"poetry.lock has no package {name!r}; run `poetry lock`")
        seen.add(name)
        for dep, spec in packages[name].get("dependencies", {}).items():
            if _applies(spec):
                todo.append(_canonical(dep))
    return sorted(seen)


def render(lock: Mapping[str, Any]) -> str:
    """The requirements file for *lock*'s versions of :data:`TOOLS`. Pure."""
    packages = {_canonical(p["name"]): p for p in lock["package"]}
    lines = [HEADER]
    for name in closure(packages, TOOLS):
        package = packages[name]
        hashes = sorted(f["hash"] for f in package.get("files", []))
        if not hashes:
            raise SystemExit(f"poetry.lock records no file hashes for {name}")
        entry = [f"{name}=={package['version']}", *(f"    --hash={h}" for h in hashes)]
        lines.append(" \\\n".join(entry) + "\n")
    return "".join(lines)


def label_line(requirements: str) -> str:
    """The Dockerfile's LABEL line naming *requirements*' sha256. Pure."""
    return f"LABEL {LABEL}={sha256(requirements)}"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def with_label(dockerfile: str, requirements: str) -> str:
    """*dockerfile* with its label line naming *requirements*. Pure."""
    if len(_LABEL_LINE.findall(dockerfile)) != 1:
        raise SystemExit(f"Dockerfile.gauntlet needs exactly one `LABEL {LABEL}=...` line")
    return _LABEL_LINE.sub(label_line(requirements), dockerfile)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if either file is not what poetry.lock gives")
    args = parser.parse_args(argv)
    with LOCK.open("rb") as fh:
        wanted = render(tomllib.load(fh))
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    wanted_dockerfile = with_label(dockerfile, wanted)
    current = REQUIREMENTS.read_text(encoding="utf-8") if REQUIREMENTS.exists() else ""
    if args.check:
        stale = [p.name for p, now, want in ((REQUIREMENTS, current, wanted),
                                             (DOCKERFILE, dockerfile, wanted_dockerfile))
                 if now != want]
        if stale:
            print(f"stale: {', '.join(stale)}; run scripts/gauntlet_requirements.py",
                  file=sys.stderr)
            return 1
        return 0
    REQUIREMENTS.write_text(wanted, encoding="utf-8")
    DOCKERFILE.write_text(wanted_dockerfile, encoding="utf-8")
    print(f"wrote {REQUIREMENTS.name} ({wanted.count('==')} packages) and its label")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
