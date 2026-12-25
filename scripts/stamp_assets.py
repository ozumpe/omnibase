"""scripts/stamp_assets.py — stamp the landing page's CSS and JS with content hashes (OMNI-333).

GitHub Pages serves every file with a ten-minute cache. Right after a deploy a
returning visitor could get the new ``index.html`` with the old ``style.css``
or scripts, and a broken layout until a hard refresh. The Pages workflow runs
this on the checked-out ``site/`` just before the upload, so each local
``.css``/``.js`` reference in ``index.html`` becomes ``name?v=<hash>``: the
first ten hex digits of the file's sha256. An unchanged file keeps its stamp,
so its cache still works. The committed ``index.html`` stays unstamped.

Usage:
    poetry run python scripts/stamp_assets.py [site]
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import sys
from collections.abc import Mapping

DEFAULT_SITE = pathlib.Path(__file__).resolve().parent.parent / "site"
HASH_LENGTH = 10

# href="x.css" / src="x.js", a relative path with an optional old ?v= stamp.
_REF = re.compile(
    r'(?P<attr>href|src)="(?P<name>(?![a-z][a-z0-9+.-]*:|/)[^"?#]+\.(?:css|js))(?:\?v=[^"]*)?"')


def referenced(html: str) -> list[str]:
    """The local CSS and JS files *html* references, in order, each once."""
    names: list[str] = []
    for match in _REF.finditer(html):
        if match["name"] not in names:
            names.append(match["name"])
    return names


def stamp(html: str, hashes: Mapping[str, str]) -> str:
    """*html* with each local CSS/JS reference stamped ``?v=<hash>`` from *hashes*. Pure.

    A reference with no hash is left as it is; an old stamp is replaced, never
    stacked.
    """
    def replace(match: re.Match[str]) -> str:
        digest = hashes.get(match["name"])
        if digest is None:
            return match[0]
        return f'{match["attr"]}="{match["name"]}?v={digest}"'

    return _REF.sub(replace, html)


def digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:HASH_LENGTH]


def stamp_site(site: pathlib.Path = DEFAULT_SITE) -> dict[str, str]:
    """Stamp ``site/index.html`` in place; the hash of each asset stamped.

    A referenced asset that is missing refuses the stamp, so a broken page is
    never deployed.
    """
    index = site / "index.html"
    html = index.read_text(encoding="utf-8")
    hashes: dict[str, str] = {}
    for name in referenced(html):
        path = site / name
        if not path.is_file():
            raise FileNotFoundError(f"{name}: referenced by index.html but not in {site}")
        hashes[name] = digest(path)
    index.write_text(stamp(html, hashes), encoding="utf-8")
    return hashes


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    site = pathlib.Path(args[0]) if args else DEFAULT_SITE
    for name, value in stamp_site(site).items():
        print(f"{name}?v={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
