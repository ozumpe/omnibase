"""scripts/brand_assets.py — write the "Twin, teal" marks under docs/brand/ (OMNI-217).

    poetry run python scripts/brand_assets.py           # rewrite the SVGs
    poetry run python scripts/brand_assets.py --check   # exit 1 if any differs

Every file is drawn by :mod:`sis.brand`, so the committed marks, the
console's favicon and its header logo agree. ``social-preview.png`` (the
GitHub social preview, 1280x640) is a browser screenshot of
``social-preview.svg``, committed beside it; upload it under the repository's
Settings, Social preview.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis import brand  # noqa: E402
from sis.paths import PROJECT_ROOT  # noqa: E402

BRAND_DIR = PROJECT_ROOT / "docs" / "brand"


def assets() -> dict[str, str]:
    """Every SVG file under docs/brand/, by name. Pure."""
    return {
        "omnibase-mark.svg": brand.mark_svg(brand.OMNIBASE, size_px=64),
        "omnibase-mark-24.svg": brand.mark_svg(brand.OMNIBASE, size_px=24),
        "omnitrack-mark.svg": brand.mark_svg(brand.OMNITRACK, size_px=64),
        "mark-on-teal.svg": brand.mark_svg(brand.ON_TEAL, size_px=32),
        "favicon.svg": brand.favicon_svg(32),
        "avatar.svg": brand.favicon_svg(512),
        "social-preview.svg": brand.social_preview_svg(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="only compare, write nothing")
    args = parser.parse_args(argv)
    stale = [name for name, svg in assets().items()
             if not (BRAND_DIR / name).is_file()
             or (BRAND_DIR / name).read_text(encoding="utf-8") != svg]
    if args.check:
        for name in stale:
            print(f"[brand] docs/brand/{name} differs from sis.brand", file=sys.stderr)
        return 1 if stale else 0
    BRAND_DIR.mkdir(parents=True, exist_ok=True)
    for name, svg in assets().items():
        (BRAND_DIR / name).write_text(svg, encoding="utf-8")
    print(f"[brand] wrote {len(assets())} file(s) to docs/brand/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
