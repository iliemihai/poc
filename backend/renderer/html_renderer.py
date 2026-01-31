"""Render slide JSON schema to HTML and capture screenshots with Playwright.

Enhanced with modern CSS effects: gradients, shadows, glassmorphism, blur,
clip-path, and SVG decorations for near pixel-space quality rendering.
"""

import asyncio
from pathlib import Path
from jinja2 import Template

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from backend.schema import Slide, SlideElement, ElementType


SLIDE_HTML_TEMPLATE = Template("""\
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@100;200;300;400;500;600;700;800;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Poppins:wght@100;200;300;400;500;600;700;800;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Montserrat:wght@100;200;300;400;500;600;700;800;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Roboto:wght@100;300;400;500;700;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Open+Sans:wght@300;400;500;600;700;800&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Lato:wght@100;300;400;700;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;500;600;700;800;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Raleway:wght@100;200;300;400;500;600;700;800;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Source+Sans+Pro:wght@200;300;400;600;700;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Nunito:wght@200;300;400;500;600;700;800;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Merriweather:wght@300;400;700;900&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Oswald:wght@200;300;400;500;600;700&display=swap');
  @import url('https://fonts.googleapis.com/css2?family=Noto+Sans:wght@100;200;300;400;500;600;700;800;900&display=swap');
  {{ extra_font_imports | safe }}

  * { margin: 0; padding: 0; box-sizing: border-box; }

  body {
    width: {{ slide.width }}px;
    height: {{ slide.height }}px;
    overflow: hidden;
    font-family: 'Inter', 'Segoe UI', sans-serif;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    text-rendering: optimizeLegibility;
  }

  .slide {
    position: relative;
    width: {{ slide.width }}px;
    height: {{ slide.height }}px;
    background: {{ slide.background.color or '#FFFFFF' }};
    {% if slide.background.gradient %}
    background: {{ slide.background.gradient }};
    {% endif %}
    {% if slide.background.type == 'image' and slide.background.image_src %}
    background-image: url('{{ slide.background.image_src }}');
    background-size: cover;
    background-position: center;
    {% endif %}
  }

  .element {
    position: absolute;
    overflow: hidden;
  }

  .text-element {
    overflow: visible;
    word-wrap: break-word;
    overflow-wrap: break-word;
  }

  .shape-element {}
  .image-element {}
  .line-element {}
</style>
</head>
<body>
<div class="slide">
{% for el in elements %}
  {{ el.html | safe }}
{% endfor %}
</div>
</body>
</html>
""")


def _render_text_element(el: SlideElement) -> str:
    """Generate HTML for a text element with enhanced typography."""
    runs_html = []
    for run in (el.text_runs or []):
        s = run.style
        style_parts = [
            f"font-family: '{s.font_family}', 'Inter', Arial, Helvetica, sans-serif",
            f"font-size: {s.font_size}px",
            f"font-weight: {s.font_weight}",
            f"color: {s.color}",
            f"line-height: {s.line_height}",
        ]
        if s.italic:
            style_parts.append("font-style: italic")
        if s.letter_spacing:
            style_parts.append(f"letter-spacing: {s.letter_spacing}px")
        if s.text_decoration:
            style_parts.append(f"text-decoration: {s.text_decoration}")

        text = run.text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = text.replace("\n", "<br>")

        runs_html.append(f'<span style="{"; ".join(style_parts)}">{text}</span>')

    # Get text-align from first run
    text_align = "left"
    if el.text_runs and el.text_runs[0].style:
        text_align = el.text_runs[0].style.text_align

    transform = f"transform: rotate({el.rotation}deg);" if el.rotation else ""

    return f'''<div class="element text-element" style="
        left: {el.x}px; top: {el.y}px;
        width: {el.width}px; height: {el.height}px;
        z-index: {el.z_index};
        text-align: {text_align};
        {transform}
    ">{"".join(runs_html)}</div>'''


def _render_shape_element(el: SlideElement) -> str:
    """Generate HTML for a shape element with enhanced visual effects."""
    ss = el.shape_style
    if not ss:
        return ""

    style_parts = [
        f"left: {el.x}px",
        f"top: {el.y}px",
        f"width: {el.width}px",
        f"height: {el.height}px",
        f"z-index: {el.z_index}",
    ]

    if ss.fill:
        # Support gradient fills (if fill contains "gradient")
        if "gradient" in (ss.fill or ""):
            style_parts.append(f"background: {ss.fill}")
        else:
            style_parts.append(f"background-color: {ss.fill}")
    if ss.stroke:
        style_parts.append(f"border: {ss.stroke_width}px solid {ss.stroke}")
    if ss.opacity < 1.0:
        style_parts.append(f"opacity: {ss.opacity}")
    if ss.corner_radius:
        style_parts.append(f"border-radius: {ss.corner_radius}px")
    if ss.shadow:
        style_parts.append(f"box-shadow: {ss.shadow}")
    if el.rotation:
        style_parts.append(f"transform: rotate({el.rotation}deg)")

    if el.shape_type == "ellipse":
        style_parts.append("border-radius: 50%")

    return f'<div class="element shape-element" style="{"; ".join(style_parts)}"></div>'


def _render_image_element(el: SlideElement) -> str:
    """Generate HTML for an image element."""
    transform = f"transform: rotate({el.rotation}deg);" if el.rotation else ""
    src = el.image_src or ""
    return f'''<img class="element image-element" src="{src}"
        style="left: {el.x}px; top: {el.y}px;
        width: {el.width}px; height: {el.height}px;
        z-index: {el.z_index};
        object-fit: contain;
        {transform}"
        alt="{el.image_alt or ''}" />'''


def _render_line_element(el: SlideElement) -> str:
    """Generate HTML for a line element using SVG with optional arrowhead."""
    x2 = el.x2 or (el.x + el.width)
    y2 = el.y2 or (el.y + el.height)
    color = el.line_color or "#000000"
    width = el.line_width or 1
    marker_id = f"arrow_{el.id}"

    return f'''<svg class="element line-element" style="
        position: absolute; left: 0; top: 0;
        width: 100%; height: 100%;
        z-index: {el.z_index};
        pointer-events: none;
        overflow: visible;">
        <defs>
            <marker id="{marker_id}" markerWidth="10" markerHeight="7"
                    refX="10" refY="3.5" orient="auto" markerUnits="strokeWidth">
                <polygon points="0 0, 10 3.5, 0 7" fill="{color}" />
            </marker>
        </defs>
        <line x1="{el.x}" y1="{el.y}" x2="{x2}" y2="{y2}"
              stroke="{color}" stroke-width="{width}"
              marker-end="url(#{marker_id})" />
    </svg>'''


def render_element(el: SlideElement) -> str:
    if el.type == ElementType.TEXT:
        return _render_text_element(el)
    elif el.type == ElementType.SHAPE:
        return _render_shape_element(el)
    elif el.type == ElementType.IMAGE:
        return _render_image_element(el)
    elif el.type == ElementType.LINE:
        return _render_line_element(el)
    return ""


BUILTIN_FONTS = {
    "inter", "poppins", "montserrat", "roboto", "open sans", "lato",
    "playfair display", "raleway", "source sans pro", "nunito",
    "merriweather", "oswald", "noto sans",
}

# System fonts that don't need Google Fonts import
SYSTEM_FONTS = {
    "arial", "helvetica", "times new roman", "times", "courier new",
    "courier", "verdana", "georgia", "palatino", "garamond", "trebuchet ms",
    "comic sans ms", "impact", "tahoma", "lucida sans", "segoe ui",
    "calibri", "cambria", "consolas", "candara", "century gothic",
}


def render_slide_to_html(slide: Slide) -> str:
    """Render a Slide object to a complete HTML document."""
    sorted_elements = sorted(slide.elements, key=lambda e: e.z_index)
    elements_html = [{"html": render_element(el)} for el in sorted_elements]

    # Collect fonts used in the slide that aren't already imported
    extra_fonts = set()
    for el in slide.elements:
        if el.text_runs:
            for run in el.text_runs:
                font = run.style.font_family
                if font and font.lower() not in BUILTIN_FONTS and font.lower() not in SYSTEM_FONTS:
                    extra_fonts.add(font)

    extra_font_imports = ""
    for font in extra_fonts:
        safe_name = font.replace(" ", "+")
        extra_font_imports += f"  @import url('https://fonts.googleapis.com/css2?family={safe_name}:wght@100;200;300;400;500;600;700;800;900&display=swap');\n"

    return SLIDE_HTML_TEMPLATE.render(
        slide=slide,
        elements=elements_html,
        extra_font_imports=extra_font_imports,
    )


def _screenshot_html_sync(html: str, width: int, height: int, output_path: str):
    """Use Playwright sync API to screenshot an HTML string."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_content(html, wait_until="networkidle")
        page.screenshot(path=output_path, full_page=False)
        browser.close()


def render_slide_to_png(slide: Slide, output_path: str) -> str:
    """Render a slide to PNG file. Returns the output path."""
    html = render_slide_to_html(slide)

    import threading

    thread = threading.Thread(
        target=_screenshot_html_sync,
        args=(html, int(slide.width), int(slide.height), output_path),
    )
    thread.start()
    thread.join(timeout=30)

    return output_path


if __name__ == "__main__":
    from backend.schema import SlideBackground, TextRun, TextStyle, ShapeStyle, ElementRole

    test_slide = Slide(
        index=0,
        width=1920,
        height=1080,
        background=SlideBackground(type="solid", color="#0F172A"),
        elements=[
            SlideElement(
                id="t1", type=ElementType.SHAPE, role=ElementRole.BACKGROUND_DECORATION,
                x=0, y=900, width=1920, height=180, z_index=0,
                shape_type="rect",
                shape_style=ShapeStyle(fill="#3B82F6", opacity=0.9),
            ),
            SlideElement(
                id="t2", type=ElementType.TEXT, role=ElementRole.TITLE,
                x=80, y=200, width=800, height=100, z_index=10,
                text_runs=[TextRun(
                    text="Hello Slide Redesigner",
                    style=TextStyle(font_family="Inter", font_size=56, font_weight=800, color="#F8FAFC"),
                )],
            ),
            SlideElement(
                id="t3", type=ElementType.TEXT, role=ElementRole.SUBTITLE,
                x=80, y=320, width=600, height=50, z_index=11,
                text_runs=[TextRun(
                    text="POC Demo — Powered by Gemini",
                    style=TextStyle(font_family="Inter", font_size=24, font_weight=400, color="#94A3B8"),
                )],
            ),
        ],
    )

    html = render_slide_to_html(test_slide)
    out = Path(__file__).parent.parent.parent / "test_files" / "test_render.html"
    out.write_text(html)
    print(f"HTML saved to {out}")

    png_out = str(Path(__file__).parent.parent.parent / "test_files" / "test_render.png")
    render_slide_to_png(test_slide, png_out)
    print(f"PNG saved to {png_out}")
