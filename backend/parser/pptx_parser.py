"""Parse PPTX files into the unified slide schema using python-pptx."""

import base64
import hashlib
from io import BytesIO
from pathlib import Path

from pptx import Presentation as PptxPresentation
from pptx.util import Emu, Pt
from pptx.enum.shapes import MSO_SHAPE_TYPE, MSO_AUTO_SHAPE_TYPE
from pptx.dml.color import RGBColor

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from backend.schema import (
    Presentation, Slide, SlideElement, SlideBackground,
    TextRun, TextStyle, ShapeStyle,
    ElementType, ElementRole,
)


# Slide dimensions in EMU (default 10x7.5 inches)
DEFAULT_WIDTH_EMU = 12192000
DEFAULT_HEIGHT_EMU = 6858000


def _emu_to_px(emu: int, scale: float) -> float:
    """Convert EMU to pixel coordinates given a scale factor."""
    return round(emu * scale, 1)


def _rgb_to_hex(rgb: RGBColor | None) -> str:
    if rgb is None:
        return "#000000"
    return f"#{rgb.red:02x}{rgb.green:02x}{rgb.blue:02x}"


def _get_font_color(font) -> str:
    """Safely extract font color."""
    try:
        if font.color and font.color.type is not None:
            return _rgb_to_hex(font.color.rgb)
    except Exception:
        pass
    return "#000000"


def _get_shape_fill(shape) -> str | None:
    """Extract shape fill color."""
    try:
        fill = shape.fill
        if fill and fill.type is not None:
            if hasattr(fill, 'fore_color') and fill.fore_color and fill.fore_color.type is not None:
                return _rgb_to_hex(fill.fore_color.rgb)
    except Exception:
        pass
    return None


def _get_shape_line(shape) -> tuple[str | None, float]:
    """Extract shape outline color and width."""
    try:
        ln = shape.line
        if ln and ln.color and ln.color.type is not None:
            color = _rgb_to_hex(ln.color.rgb)
            width = ln.width
            if width:
                return color, round(Emu(width) / 914400 * 96, 1)  # EMU to px
            return color, 1.0
    except Exception:
        pass
    return None, 0


def _guess_role_pptx(shape, text: str, font_size: float, rel_y: float, shape_idx: int, slide_layout_name: str) -> ElementRole:
    """Heuristic role assignment for PPTX shapes."""
    import re
    name = (shape.name or "").lower()
    text_lower = text.strip().lower()
    layout_lower = slide_layout_name.lower()

    # Placeholder-based detection
    try:
        if shape.is_placeholder and shape.placeholder_format:
            ph_type = shape.placeholder_format.type
            # Title placeholders
            if ph_type in (1, 15):  # TITLE, CENTER_TITLE
                return ElementRole.TITLE
            if ph_type in (2, 3):  # BODY, SUBTITLE
                return ElementRole.SUBTITLE
            if ph_type == 12:  # DATE
                return ElementRole.DATE
            if ph_type == 13:  # SLIDE_NUMBER
                return ElementRole.PAGE_NUMBER
    except Exception:
        pass

    # Name-based
    if "title" in name:
        return ElementRole.TITLE
    if "subtitle" in name:
        return ElementRole.SUBTITLE
    if "date" in name:
        return ElementRole.DATE
    if "slide number" in name or "page" in name:
        return ElementRole.PAGE_NUMBER

    # Date pattern
    if re.search(r'\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}', text) or \
       re.search(r'(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\s+\d', text_lower):
        return ElementRole.DATE

    # Large font at top → title
    if font_size >= 28 and rel_y < 0.35:
        return ElementRole.TITLE

    # Medium font near top → subtitle
    if font_size >= 18 and rel_y < 0.45 and shape_idx <= 2:
        return ElementRole.SUBTITLE

    return ElementRole.BODY


def _parse_text_shape(shape, shape_idx: int, scale_x: float, scale_y: float, slide_h_emu: int, layout_name: str) -> SlideElement | None:
    """Parse a text-bearing shape."""
    if not shape.has_text_frame:
        return None

    tf = shape.text_frame
    text_runs = []
    max_font_size = 0

    for para in tf.paragraphs:
        for run in para.runs:
            font = run.font
            fs = font.size
            fs_px = round((Pt(fs / 12700).pt if fs else 12) * (scale_y * 0.75), 1)  # rough EMU→pt→px
            if fs:
                fs_px = round(fs / 12700 * scale_y * 0.75, 1)
            else:
                fs_px = 16.0

            max_font_size = max(max_font_size, fs_px)

            text_runs.append(TextRun(
                text=run.text,
                style=TextStyle(
                    font_family=font.name or "sans-serif",
                    font_size=fs_px,
                    font_weight=700 if font.bold else 400,
                    italic=bool(font.italic),
                    color=_get_font_color(font),
                )
            ))

    if not text_runs or not any(r.text.strip() for r in text_runs):
        return None

    plain = "".join(r.text for r in text_runs)
    rel_y = shape.top / slide_h_emu if slide_h_emu else 0

    role = _guess_role_pptx(shape, plain, max_font_size, rel_y, shape_idx, layout_name)
    el_id = f"txt_{shape_idx}_{hashlib.md5(plain[:20].encode()).hexdigest()[:6]}"

    return SlideElement(
        id=el_id,
        type=ElementType.TEXT,
        role=role,
        x=_emu_to_px(shape.left, scale_x),
        y=_emu_to_px(shape.top, scale_y),
        width=_emu_to_px(shape.width, scale_x),
        height=_emu_to_px(shape.height, scale_y),
        rotation=shape.rotation or 0,
        text_runs=text_runs,
    )


def _parse_shape_element(shape, shape_idx: int, scale_x: float, scale_y: float, page_area: float) -> SlideElement | None:
    """Parse a non-text shape (rectangle, ellipse, etc)."""
    x = _emu_to_px(shape.left, scale_x)
    y = _emu_to_px(shape.top, scale_y)
    w = _emu_to_px(shape.width, scale_x)
    h = _emu_to_px(shape.height, scale_y)

    if w < 2 or h < 2:
        return None

    fill_color = _get_shape_fill(shape)
    stroke_color, stroke_width = _get_shape_line(shape)
    is_large = (w * h) > (page_area * 0.15)

    shape_type_name = "rect"
    corner_radius = 0.0
    try:
        auto_shape_type = shape.auto_shape_type
        if auto_shape_type is not None:
            # Check by enum value first (most reliable)
            try:
                if auto_shape_type == MSO_AUTO_SHAPE_TYPE.OVAL:
                    shape_type_name = "ellipse"
                elif auto_shape_type == MSO_AUTO_SHAPE_TYPE.ROUNDED_RECTANGLE:
                    shape_type_name = "rect"
                    corner_radius = min(w, h) * 0.15  # approximate rounded corners
                elif auto_shape_type == MSO_AUTO_SHAPE_TYPE.FLOWCHART_CONNECTOR:
                    shape_type_name = "ellipse"
            except Exception:
                pass
            # Check for arrow shapes
            if shape_type_name == "rect":
                name_str = str(auto_shape_type).upper()
                if "ARROW" in name_str:
                    shape_type_name = "polygon"  # arrows are polygon-like shapes
            # Fallback: string-based detection
            if shape_type_name == "rect":
                name = str(auto_shape_type).lower()
                if "oval" in name or "ellipse" in name or "circle" in name:
                    shape_type_name = "ellipse"
                elif "triangle" in name:
                    shape_type_name = "polygon"
                elif "round" in name:
                    corner_radius = min(w, h) * 0.15
    except Exception:
        pass
    # Also check if width ≈ height and shape has rounded appearance (heuristic for circles)
    if shape_type_name == "rect" and w > 10 and h > 10:
        ratio = min(w, h) / max(w, h)
        if ratio > 0.85:
            # Nearly square — check if it has border-radius-like properties or name hints
            sname = (shape.name or "").lower()
            if "oval" in sname or "circle" in sname or "ellipse" in sname:
                shape_type_name = "ellipse"

    return SlideElement(
        id=f"shape_{shape_idx}",
        type=ElementType.SHAPE,
        role=ElementRole.BACKGROUND_DECORATION if is_large else ElementRole.FOREGROUND_DECORATION,
        x=x, y=y, width=w, height=h,
        rotation=shape.rotation or 0,
        shape_type=shape_type_name,
        shape_style=ShapeStyle(
            fill=fill_color,
            stroke=stroke_color,
            stroke_width=stroke_width,
            corner_radius=corner_radius,
        ),
    )


def _parse_connector_shape(shape, shape_idx: int, scale_x: float, scale_y: float) -> SlideElement | None:
    """Parse a connector/line shape (arrows between shapes)."""
    try:
        x = _emu_to_px(shape.left, scale_x)
        y = _emu_to_px(shape.top, scale_y)
        w = _emu_to_px(shape.width, scale_x)
        h = _emu_to_px(shape.height, scale_y)

        # Connectors have begin_x/begin_y/end_x/end_y in some cases
        # but we use the bounding box for positioning
        stroke_color, stroke_width = _get_shape_line(shape)
        if not stroke_color:
            stroke_color = "#000000"
        if stroke_width < 0.5:
            stroke_width = 1.0

        # Calculate line endpoints relative to the canvas
        x2 = x + w
        y2 = y + h

        return SlideElement(
            id=f"line_{shape_idx}",
            type=ElementType.LINE,
            role=ElementRole.FOREGROUND_DECORATION,
            x=x, y=y,
            width=max(w, 1), height=max(h, 1),
            x2=x2, y2=y2,
            line_color=stroke_color,
            line_width=stroke_width,
        )
    except Exception:
        return None


def _parse_image_shape(shape, shape_idx: int, scale_x: float, scale_y: float, page_area: float) -> SlideElement | None:
    """Parse an image/picture shape."""
    x = _emu_to_px(shape.left, scale_x)
    y = _emu_to_px(shape.top, scale_y)
    w = _emu_to_px(shape.width, scale_x)
    h = _emu_to_px(shape.height, scale_y)

    src = ""
    try:
        image = shape.image
        blob = image.blob
        content_type = image.content_type or "image/png"
        b64 = base64.b64encode(blob).decode()
        src = f"data:{content_type};base64,{b64}"
    except Exception:
        pass

    is_large = (w * h) > (page_area * 0.3)

    # Detect logo: relatively small image, typically in a corner area
    is_logo = False
    if not is_large and w < 500 and h < 300:
        # Small image in the top-left, top-right, or bottom area
        name_lower = (shape.name or "").lower()
        if "logo" in name_lower:
            is_logo = True
        elif w * h < page_area * 0.05:  # Less than 5% of slide area
            is_logo = True  # Small image, likely a logo

    role = ElementRole.BACKGROUND_DECORATION if is_large else (
        ElementRole.LOGO if is_logo else ElementRole.FOREGROUND_DECORATION
    )

    return SlideElement(
        id=f"img_{shape_idx}",
        type=ElementType.IMAGE,
        role=role,
        x=x, y=y, width=w, height=h,
        rotation=shape.rotation or 0,
        image_src=src,
    )


def parse_pptx(file_path: str, target_width: float = 1920, target_height: float = 1080) -> Presentation:
    """Parse a PPTX file into the unified Presentation schema."""
    prs = PptxPresentation(file_path)

    slide_w_emu = prs.slide_width or DEFAULT_WIDTH_EMU
    slide_h_emu = prs.slide_height or DEFAULT_HEIGHT_EMU

    scale_x = target_width / slide_w_emu
    scale_y = target_height / slide_h_emu
    page_area = target_width * target_height

    slides = []

    for slide_idx, slide in enumerate(prs.slides):
        layout_name = ""
        try:
            layout_name = slide.slide_layout.name or ""
        except Exception:
            pass

        # Background
        bg = SlideBackground(type="solid", color="#FFFFFF")
        try:
            bg_fill = slide.background.fill
            if bg_fill and bg_fill.type is not None:
                if hasattr(bg_fill, 'fore_color') and bg_fill.fore_color:
                    bg.color = _rgb_to_hex(bg_fill.fore_color.rgb)
        except Exception:
            pass

        elements = []
        for shape_idx, shape in enumerate(slide.shapes):
            try:
                el = None

                # Group shapes — iterate children
                if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                    for child_idx, child in enumerate(shape.shapes):
                        try:
                            cid = shape_idx * 100 + child_idx
                            if hasattr(child, 'image'):
                                cel = _parse_image_shape(child, cid, scale_x, scale_y, page_area)
                                if cel:
                                    elements.append(cel)
                            elif hasattr(child, 'has_text_frame') and child.has_text_frame:
                                cel = _parse_text_shape(child, cid, scale_x, scale_y, slide_h_emu, layout_name)
                                if cel:
                                    elements.append(cel)
                            else:
                                cel = _parse_shape_element(child, cid, scale_x, scale_y, page_area)
                                if cel:
                                    elements.append(cel)
                        except Exception:
                            pass
                    continue

                # Table — extract text from cells
                if shape.has_table:
                    try:
                        table = shape.table
                        cell_texts = []
                        for row in table.rows:
                            for cell in row.cells:
                                t = cell.text.strip()
                                if t:
                                    cell_texts.append(t)
                        if cell_texts:
                            text = "\n".join(cell_texts)
                            elements.append(SlideElement(
                                id=f"tbl_{shape_idx}",
                                type=ElementType.TEXT,
                                role=ElementRole.BODY,
                                x=_emu_to_px(shape.left, scale_x),
                                y=_emu_to_px(shape.top, scale_y),
                                width=_emu_to_px(shape.width, scale_x),
                                height=_emu_to_px(shape.height, scale_y),
                                text_runs=[TextRun(text=text, style=TextStyle(font_size=14))],
                            ))
                    except Exception:
                        pass
                    continue

                # Image/picture
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    el = _parse_image_shape(shape, shape_idx, scale_x, scale_y, page_area)
                    if el:
                        elements.append(el)
                    continue

                # Connector lines/arrows
                if shape.shape_type == MSO_SHAPE_TYPE.LINE:
                    el = _parse_connector_shape(shape, shape_idx, scale_x, scale_y)
                    if el:
                        elements.append(el)
                    continue

                # Freeform shapes (custom paths, complex arrows, etc.)
                if shape.shape_type == MSO_SHAPE_TYPE.FREEFORM:
                    # Freeforms can have text, fill, or be decorative
                    if hasattr(shape, 'has_text_frame') and shape.has_text_frame and shape.text.strip():
                        el = _parse_text_shape(shape, shape_idx, scale_x, scale_y, slide_h_emu, layout_name)
                        if el:
                            elements.append(el)
                    # Also parse as a shape (for the visual outline/fill)
                    el = _parse_shape_element(shape, shape_idx + 2000, scale_x, scale_y, page_area)
                    if el:
                        elements.append(el)
                    continue

                # Text-bearing shape
                if shape.has_text_frame:
                    el = _parse_text_shape(shape, shape_idx, scale_x, scale_y, slide_h_emu, layout_name)
                    if el:
                        elements.append(el)

                    # Also extract the shape itself if it has fill/stroke
                    fill = _get_shape_fill(shape)
                    stroke, _ = _get_shape_line(shape)
                    if fill or stroke:
                        shape_el = _parse_shape_element(shape, shape_idx + 1000, scale_x, scale_y, page_area)
                        if shape_el:
                            shape_el.z_index = shape_idx
                            elements.append(shape_el)
                    continue

                # Pure shape (no text)
                el = _parse_shape_element(shape, shape_idx, scale_x, scale_y, page_area)
                if el:
                    elements.append(el)

            except Exception as e:
                print(f"[PPTX Parser] Skipping shape {shape_idx} on slide {slide_idx}: {e}")
                continue

        # Assign z-indices
        for z, el in enumerate(elements):
            if el.z_index == 0:
                el.z_index = z

        slides.append(Slide(
            index=slide_idx,
            width=target_width,
            height=target_height,
            background=bg,
            elements=elements,
        ))

    return Presentation(
        source_file=str(file_path),
        slide_width=target_width,
        slide_height=target_height,
        slides=slides,
    )


if __name__ == "__main__":
    import sys
    import json
    if len(sys.argv) < 2:
        print("Usage: python pptx_parser.py <file.pptx>")
        sys.exit(1)
    pres = parse_pptx(sys.argv[1])
    print(json.dumps(pres.model_dump(), indent=2, default=str))
