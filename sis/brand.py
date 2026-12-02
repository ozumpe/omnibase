"""sis.brand — the "Twin, teal" brand for the operator console and its marks (OMNI-217).

The mark is two overlapping circles: a solid deep-teal circle (the model) and
an outlined light-teal one (the world). omnibase leads with the model,
omnitrack with the world. The outline gets thicker as the mark gets smaller,
so it still reads at 16-24 px.

Everything here is a pure value or a pure function of its arguments: colours,
fonts, the console's CSS and the SVG marks. :mod:`sis.frontend` and
:mod:`sis.viewer` apply it, and ``scripts/brand_assets.py`` writes the files
under ``docs/brand/`` from it, so the committed marks and the console agree.
"""

from __future__ import annotations

from dataclasses import dataclass

DEEP_TEAL = "#0F6B64"      # primary
LIGHT_TEAL = "#3CB8A8"     # omnitrack, accents
LIFTED_TEAL = "#7FD6CA"    # light teal on a deep-teal ground
INK = "#142224"
GREY = "#56676A"
WHITE = "#FFFFFF"
TINT = "#EEF5F4"           # surfaces
PAGE = "#F6FAF9"
BORDER = "#D5E0DE"
DISABLED = "#E4EAE9"       # a disabled forbidden_ input
AMBER_BG = "#FBF3E2"
AMBER_BORDER = "#E8D3A6"
AMBER_TEXT = "#6B4600"

HEADING_FONT = "Newsreader"
BODY_FONT = "Instrument Sans"
MONO_FONT = "IBM Plex Mono"
FONT_URL = ("https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,400;"
            "6..72,600&family=Instrument+Sans:wght@400;600&family=IBM+Plex+Mono:wght@400;"
            "500&display=swap")

# The smallest control a pointer or a finger should have to hit (WCAG 2.5.5).
MIN_TARGET_PX = 44


@dataclass(frozen=True)
class Mark:
    """One rendering of the two-circle mark."""

    solid: str          # the filled circle's colour
    outline: str        # the outlined circle's colour
    world_first: bool   # omnitrack: the world leads


OMNIBASE = Mark(solid=DEEP_TEAL, outline=LIGHT_TEAL, world_first=False)
OMNITRACK = Mark(solid=DEEP_TEAL, outline=LIGHT_TEAL, world_first=True)
# On a deep-teal ground: white model, lifted-teal world.
ON_TEAL = Mark(solid=WHITE, outline=LIFTED_TEAL, world_first=False)


def stroke_width(size_px: int) -> float:
    """The outline's width, in a 64-unit viewBox, for a mark drawn *size_px* wide. Pure.

    About 3 units at 64 px and up, rising to 7 at 16 px and below, so the ring
    stays about a pixel and a half wide on screen however small the mark is.
    """
    if size_px <= 16:
        return 7.0
    if size_px >= 64:
        return 3.0
    return round(7.0 - 4.0 * (size_px - 16) / 48, 2)


def mark_svg(mark: Mark = OMNIBASE, *, size_px: int = 64, tile: str | None = None,
             radius: int = 14) -> str:
    """The mark as an SVG document, *size_px* wide. Pure.

    *tile* puts it on a rounded square of that colour (the favicon and avatar).
    """
    stroke = stroke_width(size_px)
    # Two circles of radius 16 whose centres are 16 apart, on a 64 grid.
    lead_x, follow_x, cy, r = 24.0, 40.0, 32.0, 16.0
    solid_x, ring_x = (follow_x, lead_x) if mark.world_first else (lead_x, follow_x)
    ring = (f'<circle cx="{ring_x:g}" cy="{cy:g}" r="{r - stroke / 2:g}" fill="none" '
            f'stroke="{mark.outline}" stroke-width="{stroke:g}"/>')
    solid = f'<circle cx="{solid_x:g}" cy="{cy:g}" r="{r:g}" fill="{mark.solid}"/>'
    # The leading circle is drawn last, so it sits on top where they overlap.
    body = solid + ring if mark.world_first else ring + solid
    back = (f'<rect width="64" height="64" rx="{radius}" fill="{tile}"/>' if tile else "")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size_px}" height="{size_px}" '
            f'viewBox="0 0 64 64" role="img" aria-label="omnibase">{back}{body}</svg>')


def favicon_svg(size_px: int = 32) -> str:
    """The avatar tile: the white and lifted-teal mark on a rounded deep-teal square. Pure."""
    return mark_svg(ON_TEAL, size_px=size_px, tile=DEEP_TEAL)


def social_preview_svg(width: int = 1280, height: int = 640) -> str:
    """The GitHub social preview (1280x640): mark, wordmark and one line. Pure."""
    mark = mark_svg(ON_TEAL, size_px=220).replace(
        '<svg xmlns="http://www.w3.org/2000/svg" width="220" height="220"',
        '<svg x="120" y="210" width="220" height="220"')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">'
        f'<rect width="{width}" height="{height}" fill="{DEEP_TEAL}"/>{mark}'
        f'<text x="400" y="320" fill="{WHITE}" font-family="{HEADING_FONT}, Georgia, serif" '
        'font-size="112" font-weight="600">omnibase</text>'
        f'<text x="404" y="392" fill="{LIFTED_TEAL}" '
        f'font-family="{BODY_FONT}, Helvetica, Arial, sans-serif" font-size="36">'
        "A server that models the world and improves itself.</text></svg>")


# Tier badges: what the operator may do with a key, in words, not only colour.
BADGES = {
    "forbidden": ("sis-badge sis-forbidden", "forbidden_ · locked here"),
    "strict": ("sis-badge sis-strict", "strict_ · needs a reason"),
    "soft": ("sis-badge sis-soft", "soft_ · free"),
}


def badge_html(tier: str) -> str:
    """The badge for a config tier (``forbidden``, ``strict`` or ``soft``). Pure."""
    css, text = BADGES[tier]
    return f'<span class="{css}">{text}</span>'


# Page-level CSS: fonts, the page ground and the header. Goes into the template.
PAGE_CSS = f"""
@import url('{FONT_URL}');
body, .main {{ background: {PAGE} !important; color: {INK};
  font-family: '{BODY_FONT}', system-ui, sans-serif; }}
#header .title, .title {{ font-family: '{HEADING_FONT}', Georgia, serif !important;
  font-weight: 600; }}
.sis-header-note {{ color: {WHITE}; font-size: 14px; margin-left: auto; }}
fast-card.pn-wrapper {{ background: transparent; box-shadow: none; border: none;
  padding: 0; }}
"""

# Component CSS: Panel renders each component in its own shadow root, so this
# goes to each pane and widget that needs it (``stylesheets=``).
COMPONENT_CSS = f"""
@import url('{FONT_URL}');
:host {{ font-family: '{BODY_FONT}', system-ui, sans-serif; color: {INK}; }}
h1, h2, h3 {{ font-family: '{HEADING_FONT}', Georgia, serif; font-weight: 600;
  color: {INK}; margin-top: 0; }}
code {{ font-family: '{MONO_FONT}', ui-monospace, monospace; font-size: 0.92em;
  background: {TINT}; color: {INK}; border-radius: 4px; padding: 1px 6px; }}
p, li, td, th {{ color: {INK}; }}
.sis-muted, small {{ color: {GREY}; }}
table {{ border-collapse: collapse; }}
th, td {{ border-bottom: 1px solid {BORDER}; padding: 6px 12px 6px 0; text-align: left; }}
.sis-badge {{ display: inline-block; font-family: '{MONO_FONT}', ui-monospace, monospace;
  font-size: 12px; line-height: 18px; padding: 1px 8px; border-radius: 999px;
  border: 1px solid transparent; }}
.sis-forbidden {{ background: {INK}; color: {WHITE}; }}
.sis-strict {{ background: {WHITE}; color: {DEEP_TEAL}; border-color: {DEEP_TEAL}; }}
.sis-soft {{ background: {TINT}; color: {DEEP_TEAL}; border-color: {BORDER}; }}
:host(.alert-warning) {{ background: {AMBER_BG}; border: 1px solid {AMBER_BORDER};
  color: {AMBER_TEXT}; }}
:host(.alert-warning) p, :host(.alert-warning) li {{ color: {AMBER_TEXT}; }}
"""

# Widgets: 44 px targets, a deep-teal primary button, grey disabled inputs.
WIDGET_CSS = f"""
:host {{ font-family: '{BODY_FONT}', system-ui, sans-serif; color: {INK}; }}
label {{ color: {INK}; font-family: '{MONO_FONT}', ui-monospace, monospace; }}
input, select, textarea, .bk-input {{ min-height: {MIN_TARGET_PX}px; color: {INK};
  border: 1px solid {BORDER}; border-radius: 6px; }}
input:disabled, select:disabled, textarea:disabled, .bk-input:disabled {{
  background: {DISABLED}; color: {GREY}; }}
input[type="checkbox"] {{ min-height: 0; width: 20px; height: 20px;
  accent-color: {DEEP_TEAL}; }}
.bk-btn {{ min-height: {MIN_TARGET_PX}px; }}
.bk-btn-primary {{ background: {DEEP_TEAL}; border-color: {DEEP_TEAL}; color: {WHITE};
  font-weight: 600; }}
.bk-btn-primary:hover {{ background: #0B5650; border-color: #0B5650; }}
"""

CARD_STYLES = {"background": WHITE, "border": f"1px solid {BORDER}", "border-radius": "10px",
               "padding": "16px 20px", "margin": "0 0 16px 0", "width": "100%",
               "box-sizing": "border-box"}
CONFIRM_STYLES = {"background": TINT, "border": f"1px solid {BORDER}",
                  "border-radius": "8px", "padding": "8px 12px", "margin": "8px 0"}
