"""Parse PDF files into the unified slide schema using PyMuPDF.

Strategy: Element-by-element extraction for full editability.
- Detect background color by sampling page corners
- Extract ALL text blocks with fonts, sizes, colors, positions
- Extract ALL vector drawings (shapes, rectangles, filled paths, lines)
- Extract ALL embedded images (logos, charts, photos)
- Keep screenshot generation only for Gemini AI reference (not as background)
"""

import fitz  # pymupdf
import base64
import hashlib
import re
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from backend.schema import (
    Presentation, Slide, SlideElement, SlideBackground,
    TextRun, TextStyle, ShapeStyle,
    ElementType, ElementRole,
)


def _color_int_to_hex(color_int: int) -> str:
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    return f"#{r:02x}{g:02x}{b:02x}"


def _color_tuple_to_hex(rgb: tuple | list) -> str:
    """Convert (r, g, b) float tuple (0-1 range) to hex string."""
    if not rgb or len(rgb) < 3:
        return "#000000"
    r, g, b = rgb[:3]
    # Handle both 0-1 float and 0-255 int ranges
    if all(isinstance(v, float) and v <= 1.0 for v in (r, g, b)):
        r, g, b = int(r * 255), int(g * 255), int(b * 255)
    else:
        r, g, b = int(r), int(g), int(b)
    return f"#{r:02x}{g:02x}{b:02x}"


def _font_flags_to_weight(flags: int) -> int:
    if flags & (1 << 4):  # bold
        return 700
    return 400


def _font_flags_italic(flags: int) -> bool:
    return bool(flags & (1 << 1))


def _clean_font_name(raw_font: str) -> str:
    """Clean PyMuPDF font names like 'ABCDEF+Arial-Bold' → 'Arial'."""
    name = raw_font.split("+")[-1]  # Remove subset prefix
    # Remove style suffixes
    for suffix in ["-Bold", "-Italic", "-BoldItalic", "-Regular",
                   ",Bold", ",Italic", ",BoldItalic", ",Regular",
                   "-Light", "-Medium", "-Semibold", "-SemiBold",
                   "-Black", "-Thin", "-ExtraLight", "-ExtraBold"]:
        name = name.replace(suffix, "")
    return name or "sans-serif"


# ── Background Detection ──────────────────────────────────────────────────────

def _detect_background(page: fitz.Page) -> SlideBackground:
    """Detect slide background color by sampling multiple points on the page."""
    pix = page.get_pixmap(dpi=36)  # Low-res for fast sampling
    w, h = pix.width, pix.height

    # Sample corners and center
    points = [
        (2, 2), (w - 3, 2),           # top-left, top-right
        (2, h - 3), (w - 3, h - 3),   # bottom-left, bottom-right
        (w // 2, h // 2),              # center
        (w // 4, h // 4),              # quarter points
        (3 * w // 4, h // 4),
        (w // 4, 3 * h // 4),
        (3 * w // 4, 3 * h // 4),
    ]

    colors = {}
    for px, py in points:
        px = max(0, min(px, w - 1))
        py = max(0, min(py, h - 1))
        try:
            r, g, b = pix.pixel(px, py)[:3]
            c = f"#{r:02x}{g:02x}{b:02x}"
            colors[c] = colors.get(c, 0) + 1
        except Exception:
            pass

    bg_color = max(colors, key=colors.get) if colors else "#ffffff"
    return SlideBackground(type="solid", color=bg_color)


# ── Text Extraction ───────────────────────────────────────────────────────────

def _extract_text_elements(page: fitz.Page, scale: float) -> list[SlideElement]:
    """Extract all text blocks as editable elements with full styling."""
    elements = []
    text_dict = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
    page_h = page.rect.height

    for block_idx, block in enumerate(text_dict.get("blocks", [])):
        if block["type"] != 0:  # Only text blocks
            continue

        bbox = block["bbox"]
        x, y, x2, y2 = [c * scale for c in bbox]
        width = x2 - x
        height = y2 - y

        # Skip tiny fragments
        if width < 3 or height < 3:
            continue

        text_runs = []
        max_font_size = 0
        line_texts = []

        for line_idx, line in enumerate(block.get("lines", [])):
            line_text_parts = []

            for span in line.get("spans", []):
                span_text = span.get("text", "")
                if not span_text:
                    continue

                fs = span.get("size", 12) * scale
                max_font_size = max(max_font_size, fs)
                line_text_parts.append(span_text)

                text_runs.append(TextRun(
                    text=span_text,
                    style=TextStyle(
                        font_family=_clean_font_name(span.get("font", "sans-serif")),
                        font_size=round(fs, 1),
                        font_weight=_font_flags_to_weight(span.get("flags", 0)),
                        italic=_font_flags_italic(span.get("flags", 0)),
                        color=_color_int_to_hex(span.get("color", 0)),
                    )
                ))

            line_text = "".join(line_text_parts)
            line_texts.append(line_text)

            # Add newline between lines (but not after the last line)
            if line_idx < len(block.get("lines", [])) - 1:
                text_runs.append(TextRun(
                    text="\n",
                    style=TextStyle(
                        font_family="sans-serif",
                        font_size=round(max_font_size or 12, 1),
                        color="#000000",
                    ),
                ))

        # Skip empty text blocks
        if not text_runs or not any(r.text.strip() for r in text_runs):
            continue

        plain = "\n".join(line_texts)

        # ── Role Detection ─────────────────
        rel_y = bbox[1] / page_h if page_h else 0
        role = ElementRole.BODY

        if re.search(r'\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}', plain):
            role = ElementRole.DATE
        elif re.match(r'^\d{1,3}$', plain.strip()) and rel_y > 0.9:
            role = ElementRole.PAGE_NUMBER
        elif max_font_size >= 28 and rel_y < 0.4:
            role = ElementRole.TITLE
        elif max_font_size >= 18 and rel_y < 0.5 and block_idx <= 2:
            role = ElementRole.SUBTITLE
        elif rel_y > 0.85 and max_font_size < 12:
            role = ElementRole.BODY

        el_id = f"txt_{block_idx}_{hashlib.md5(plain[:20].encode()).hexdigest()[:6]}"
        elements.append(SlideElement(
            id=el_id,
            type=ElementType.TEXT,
            role=role,
            x=round(x, 1),
            y=round(y, 1),
            width=round(width, 1),
            height=round(height, 1),
            text_runs=text_runs,
            z_index=200 + block_idx,
        ))

    return elements


# ── Vector Drawing Extraction ─────────────────────────────────────────────────

def _extract_drawings(page: fitz.Page, scale: float, bg_color: str) -> list[SlideElement]:
    """Extract vector drawings (rectangles, filled paths, lines) as shape/line elements."""
    elements = []
    page_w = page.rect.width
    page_h = page.rect.height
    page_area = page_w * page_h

    try:
        drawings = page.get_drawings()
    except Exception:
        return elements

    for draw_idx, path in enumerate(drawings):
        rect = path.get("rect")
        if not rect:
            continue

        x0, y0, x1, y1 = rect
        w = (x1 - x0)
        h = (y1 - y0)

        # Skip very tiny drawings (debris, artifacts)
        if w < 2 or h < 2:
            continue

        # Skip page-size fills (likely full-page background — already detected)
        draw_area = w * h
        if draw_area > page_area * 0.9:
            continue

        # Scale to target coordinates
        sx = x0 * scale
        sy = y0 * scale
        sw = w * scale
        sh = h * scale

        # Determine fill and stroke
        fill_color = None
        stroke_color = None
        stroke_width = 0

        if path.get("fill"):
            fill_color = _color_tuple_to_hex(path["fill"])
            # Skip drawings that are the same color as the background (likely bg fill regions)
            if fill_color == bg_color and draw_area > page_area * 0.5:
                continue

        if path.get("color"):
            stroke_color = _color_tuple_to_hex(path["color"])
            stroke_width = path.get("width", 1) * scale

        # Skip invisible drawings (no fill, no stroke)
        if not fill_color and not stroke_color:
            continue

        opacity = 1.0
        if path.get("fill_opacity") is not None:
            opacity = path["fill_opacity"]
        elif path.get("stroke_opacity") is not None:
            opacity = path["stroke_opacity"]

        # Determine if it's a line or a shape
        items = path.get("items", [])
        is_line = (len(items) == 1 and items[0][0] == "l")

        if is_line:
            # Line element
            p1 = items[0][1]
            p2 = items[0][2]
            elements.append(SlideElement(
                id=f"line_{draw_idx}",
                type=ElementType.LINE,
                role=ElementRole.FOREGROUND_DECORATION,
                x=round(p1.x * scale, 1),
                y=round(p1.y * scale, 1),
                width=round(abs(p2.x - p1.x) * scale, 1) or 1,
                height=round(abs(p2.y - p1.y) * scale, 1) or 1,
                x2=round(p2.x * scale, 1),
                y2=round(p2.y * scale, 1),
                line_color=stroke_color or fill_color or "#000000",
                line_width=round(stroke_width, 1) or 1,
                z_index=50 + draw_idx % 50,
            ))
        else:
            # Shape element — determine if it's a background or foreground decoration
            is_large = draw_area > page_area * 0.05
            role = ElementRole.BACKGROUND_DECORATION if is_large else ElementRole.FOREGROUND_DECORATION
            z = (10 + draw_idx % 40) if is_large else (50 + draw_idx % 50)

            # Detect shape type
            shape_type = "rect"
            is_closepath = any(it[0] == "c" for it in items) if items else False

            # Check for rounded corners or curves — still render as rect
            has_curves = any(it[0] in ("c", "qu") for it in items)

            elements.append(SlideElement(
                id=f"shape_{draw_idx}",
                type=ElementType.SHAPE,
                role=role,
                x=round(sx, 1),
                y=round(sy, 1),
                width=round(sw, 1),
                height=round(sh, 1),
                shape_type=shape_type,
                shape_style=ShapeStyle(
                    fill=fill_color,
                    stroke=stroke_color,
                    stroke_width=round(stroke_width, 1),
                    opacity=opacity,
                ),
                z_index=z,
            ))

    return elements


# ── Image Extraction ──────────────────────────────────────────────────────────

def _extract_images(page: fitz.Page, scale: float) -> list[SlideElement]:
    """Extract embedded images (logos, photos, charts, icons)."""
    elements = []
    image_list = page.get_images(full=True)

    for idx, img_info in enumerate(image_list):
        xref = img_info[0]
        try:
            img_rects = page.get_image_rects(xref)
        except Exception:
            continue

        for rect_idx, rect in enumerate(img_rects):
            x = rect.x0 * scale
            y = rect.y0 * scale
            x2 = rect.x1 * scale
            y2 = rect.y1 * scale
            width = x2 - x
            height = y2 - y

            # Skip tiny images
            if width < 5 or height < 5:
                continue

            # Extract image as base64
            try:
                pix = fitz.Pixmap(page.parent, xref)
                if pix.n > 4:
                    pix = fitz.Pixmap(fitz.csRGB, pix)
                img_bytes = pix.tobytes("png")
                b64 = base64.b64encode(img_bytes).decode()
                src = f"data:image/png;base64,{b64}"
                pix = None
            except Exception:
                src = ""

            # Determine role based on size
            page_w = page.rect.width * scale
            page_h = page.rect.height * scale
            img_area = width * height
            page_area = page_w * page_h
            is_large = img_area > page_area * 0.3
            role = ElementRole.BACKGROUND_DECORATION if is_large else ElementRole.FOREGROUND_DECORATION

            elements.append(SlideElement(
                id=f"img_{idx}_{rect_idx}",
                type=ElementType.IMAGE,
                role=role,
                x=round(x, 1),
                y=round(y, 1),
                width=round(width, 1),
                height=round(height, 1),
                image_src=src,
                z_index=100 + idx,
            ))

    return elements


# ── Screenshot (for Gemini AI reference, not for slide background) ────────────

def _render_page_screenshot(page: fitz.Page, target_width: float = 1920) -> str:
    """Render a PDF page as a high-quality PNG screenshot, return as base64 data URI.
    Used only for Gemini AI reference, NOT as slide background."""
    zoom = target_width / page.rect.width
    mat = fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    img_bytes = pix.tobytes("png")
    b64 = base64.b64encode(img_bytes).decode()
    return f"data:image/png;base64,{b64}"


def _render_page_screenshot_bytes(page: fitz.Page, target_width: float = 1920) -> bytes:
    """Render a PDF page as PNG bytes."""
    zoom = target_width / page.rect.width
    mat = fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    return pix.tobytes("png")


# ── Main Parser ───────────────────────────────────────────────────────────────

def parse_pdf(file_path: str, target_width: float = 1920, target_height: float = 1080) -> Presentation:
    """Parse a PDF file into the unified Presentation schema.

    Element-by-element extraction: every text block, shape, image, and line
    is an individual editable element. Background is a solid detected color.
    A screenshot is stored separately for the Gemini AI pipeline to reference.
    """
    doc = fitz.open(file_path)
    slides = []

    for page_idx in range(len(doc)):
        page = doc[page_idx]
        pw, ph = page.rect.width, page.rect.height

        # Scale factor to map PDF coords → target coords
        scale_x = target_width / pw
        scale_y = target_height / ph
        scale = min(scale_x, scale_y)

        # 1. Detect background color
        bg = _detect_background(page)
        bg_color = bg.color or "#ffffff"

        # 2. Also store a screenshot as a hidden background for Gemini reference
        #    (the AI pipeline reads this to send to Gemini, but we render with solid bg)
        screenshot_b64 = _render_page_screenshot(page, target_width)
        # Store screenshot in background's image_src but type remains "solid"
        # so the renderer uses the color, not the image.
        # The Gemini pipeline reads image_src directly.
        bg.image_src = screenshot_b64

        # 3. Extract all elements
        drawing_els = _extract_drawings(page, scale, bg_color)
        image_els = _extract_images(page, scale)
        text_els = _extract_text_elements(page, scale)

        # Combine: drawings first (background), then images, then text (foreground)
        all_elements = []
        all_elements.extend(drawing_els)
        all_elements.extend(image_els)
        all_elements.extend(text_els)

        slides.append(Slide(
            index=page_idx,
            width=target_width,
            height=target_height,
            background=bg,
            elements=all_elements,
        ))

    doc.close()

    return Presentation(
        source_file=str(file_path),
        slide_width=target_width,
        slide_height=target_height,
        slides=slides,
    )


def parse_pdf_screenshot_only(file_path: str, target_width: float = 1920) -> list[bytes]:
    """Just get screenshots of all pages as PNG bytes. Used for Gemini visual reference."""
    doc = fitz.open(file_path)
    screenshots = []
    for page_idx in range(len(doc)):
        page = doc[page_idx]
        screenshots.append(_render_page_screenshot_bytes(page, target_width))
    doc.close()
    return screenshots


if __name__ == "__main__":
    import sys
    import json
    if len(sys.argv) < 2:
        print("Usage: python pdf_parser.py <file.pdf>")
        sys.exit(1)
    pres = parse_pdf(sys.argv[1])
    # Don't dump base64 data to stdout
    data = pres.model_dump()
    for slide in data["slides"]:
        bg = slide.get("background", {})
        if bg.get("image_src", ""):
            bg["image_src"] = "[SCREENSHOT_BASE64]"
        for el in slide["elements"]:
            if el.get("image_src", ""):
                el["image_src"] = "[IMAGE_BASE64]"
    print(json.dumps(data, indent=2, default=str))
