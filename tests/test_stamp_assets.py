"""The landing page's asset cache-busting and narrow-screen layout (OMNI-333)."""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import re
import shutil
from types import ModuleType

import pytest

from sis.paths import PROJECT_ROOT

SITE = PROJECT_ROOT / "site"
ASSETS = ("style.css", "tabs.js", "app.js", "map.js", "stocks.js", "supply.js",
          "sensors.js")


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "stamp_assets", PROJECT_ROOT / "scripts" / "stamp_assets.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _copy_site(tmp_path: pathlib.Path) -> pathlib.Path:
    site = tmp_path / "site"
    site.mkdir()
    for name in ("index.html", *ASSETS):
        shutil.copy(SITE / name, site / name)
    return site


def _digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:10]


def test_every_local_asset_gets_its_content_hash(tmp_path: pathlib.Path) -> None:
    site = _copy_site(tmp_path)
    stamped = _script().stamp_site(site)
    html = (site / "index.html").read_text(encoding="utf-8")
    assert sorted(stamped) == sorted(ASSETS)
    for name in ASSETS:
        assert f'"{name}?v={_digest(site / name)}"' in html
        assert f'"{name}"' not in html


def test_a_changed_asset_changes_its_stamp_only(tmp_path: pathlib.Path) -> None:
    script = _script()
    html = '<link rel="stylesheet" href="style.css"><script src="app.js"></script>'
    before = script.stamp(html, {"style.css": "aaa", "app.js": "bbb"})
    after = script.stamp(html, {"style.css": "ccc", "app.js": "bbb"})
    assert 'href="style.css?v=aaa"' in before and 'href="style.css?v=ccc"' in after
    assert 'src="app.js?v=bbb"' in before and 'src="app.js?v=bbb"' in after


def test_stamping_twice_does_not_stack_versions(tmp_path: pathlib.Path) -> None:
    script = _script()
    once = script.stamp('<script src="map.js"></script>', {"map.js": "111"})
    twice = script.stamp(once, {"map.js": "222"})
    assert twice == '<script src="map.js?v=222"></script>'


def test_external_and_data_references_are_left_alone() -> None:
    html = ('<link href="https://example.org/x.css"><script src="//cdn/y.js"></script>'
            '<a href="data/site.json">data</a>')
    assert _script().stamp(html, {}) == html


def test_a_missing_asset_refuses_the_stamp(tmp_path: pathlib.Path) -> None:
    site = _copy_site(tmp_path)
    (site / "map.js").unlink()
    with pytest.raises(FileNotFoundError, match="map.js"):
        _script().stamp_site(site)


def test_the_committed_page_is_unstamped() -> None:
    # The stamp is written at deploy time only; a committed stamp would go stale.
    html = (SITE / "index.html").read_text(encoding="utf-8")
    assert "?v=" not in html
    for name in ASSETS:
        assert f'"{name}"' in html


def test_the_pages_workflow_stamps_before_it_uploads() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    triggers, steps = workflow.split("steps:", 1)
    assert "- scripts/stamp_assets.py" in triggers
    stamp = steps.index("scripts/stamp_assets.py")
    assert stamp < steps.index("upload-pages-artifact")
    assert steps.index("export_price_map.py") < stamp


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match, selector
    return match.group(1)


def test_map_controls_can_shrink_on_a_narrow_screen() -> None:
    # At 390px the 22rem flex basis pushed Tab 2 to 415px wide (OMNI-333).
    css = (SITE / "style.css").read_text(encoding="utf-8")
    controls = _rule(css, ".map-controls")
    assert "min-width: 0" in controls and "flex-wrap: wrap" in controls
    assert "min-width: 0" in _rule(css, ".map-controls input")
