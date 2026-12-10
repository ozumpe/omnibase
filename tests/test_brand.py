"""OMNI-217: the "Twin, teal" brand, as the operator console and docs/brand/ use it."""

from __future__ import annotations

import importlib.util
import xml.etree.ElementTree as ET

import pytest

from sis import brand
from sis.config import ConfigTier
from sis.paths import PROJECT_ROOT


def _luminance(hex_colour: str) -> float:
    def channel(c: int) -> float:
        v = c / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("text, ground", [
    (brand.INK, brand.WHITE), (brand.INK, brand.PAGE), (brand.INK, brand.TINT),
    (brand.GREY, brand.WHITE), (brand.WHITE, brand.DEEP_TEAL), (brand.WHITE, brand.INK),
    (brand.DEEP_TEAL, brand.WHITE), (brand.DEEP_TEAL, brand.TINT),
    (brand.AMBER_TEXT, brand.AMBER_BG), (brand.GREY, brand.DISABLED),
])
def test_every_text_colour_pair_meets_4_5_to_1(text: str, ground: str) -> None:
    assert _contrast(text, ground) >= 4.5


def test_the_outline_thickens_as_the_mark_shrinks() -> None:
    widths = [brand.stroke_width(px) for px in (8, 16, 24, 32, 48, 64, 512)]
    assert widths == sorted(widths, reverse=True)
    assert widths[0] == 7.0 and widths[-1] == 3.0


@pytest.mark.parametrize("mark", [brand.OMNIBASE, brand.OMNITRACK, brand.ON_TEAL])
def test_a_mark_is_two_circles_one_solid_one_outlined(mark: brand.Mark) -> None:
    svg = ET.fromstring(brand.mark_svg(mark, size_px=24))
    circles = svg.findall("{http://www.w3.org/2000/svg}circle")
    assert len(circles) == 2
    solid = next(c for c in circles if c.get("fill") == mark.solid)
    ring = next(c for c in circles if c.get("fill") == "none")
    assert ring.get("stroke") == mark.outline
    # The one that leads is on the left and drawn last, on top.
    lead = circles[-1]
    assert float(lead.get("cx", 0)) < float((ring if lead is solid else solid).get("cx", 0))
    assert (lead is ring) is mark.world_first


def test_the_favicon_is_the_mark_on_a_rounded_deep_teal_tile() -> None:
    svg = ET.fromstring(brand.favicon_svg())
    tile = svg.find("{http://www.w3.org/2000/svg}rect")
    assert tile is not None and tile.get("fill") == brand.DEEP_TEAL and tile.get("rx")


def test_the_social_preview_is_1280_by_640() -> None:
    svg = ET.fromstring(brand.social_preview_svg())
    assert (svg.get("width"), svg.get("height")) == ("1280", "640")


def test_every_config_tier_has_a_badge_in_words() -> None:
    assert set(brand.BADGES) == {tier.value for tier in ConfigTier}
    assert "locked here" in brand.badge_html("forbidden")
    assert "needs a reason" in brand.badge_html("strict")
    assert "free" in brand.badge_html("soft")


def test_controls_are_at_least_44_px_tall() -> None:
    assert f"min-height: {brand.MIN_TARGET_PX}px" in brand.WIDGET_CSS
    assert brand.MIN_TARGET_PX >= 44


# Reads the committed marks, which a docs-only PR may change (OMNI-268).
@pytest.mark.docs
def test_the_committed_marks_are_the_ones_sis_brand_draws() -> None:
    spec = importlib.util.spec_from_file_location(
        "brand_assets", PROJECT_ROOT / "scripts" / "brand_assets.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--check"]) == 0, "run scripts/brand_assets.py"
    assert (PROJECT_ROOT / "docs" / "brand" / "social-preview.png").is_file()


def test_the_console_and_the_viewer_use_the_theme() -> None:
    pytest.importorskip("panel")
    from sis import frontend

    page = frontend.themed("t", [], note=frontend.HEADER_NOTE)
    assert page.header_background == brand.DEEP_TEAL
    assert page.favicon.endswith("favicon.svg") and page.logo.endswith("mark-on-teal.svg")
    assert brand.PAGE_CSS in page.config.raw_css
