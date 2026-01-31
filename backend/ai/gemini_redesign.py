"""Gemini AI service for slide redesign — 2-call pipeline.

Flow:
  1. PDF is parsed → screenshot (pixel-perfect original) + raw text data
  2. Call 1 (Image Gen): Gemini generates a beautiful redesigned slide image
  3. Call 2 (JSON Extract): Gemini converts the image into FULLY editable JSON
     - Every element (text, shapes, cards, backgrounds, decorations) is explicit
     - Uses the original slide's text styles (fonts, colors)
     - No screenshot backgrounds — everything is editable
  4. Feedback Loop: Render JSON → compare → adjust
"""

import io
import json
import os
import tempfile
from pathlib import Path
from PIL import Image

from google import genai
from google.genai import types


def _pil_to_part(img: Image.Image, mime_type: str = "image/png") -> types.Part:
    """Convert a PIL Image to a GenAI Part for API calls."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return types.Part.from_bytes(data=buf.getvalue(), mime_type=mime_type)


def _repair_json(raw: str) -> dict | None:
    """Try to repair broken JSON from LLM output."""
    import re

    # Strip markdown code fences if present
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)

    # First try direct parse
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Try fixing trailing commas: ,} or ,]
    fixed = re.sub(r',\s*([}\]])', r'\1', raw)
    try:
        return json.loads(fixed)
    except json.JSONDecodeError:
        pass

    # Handle truncated JSON — find the last complete JSON object in the elements array
    # Strategy: find the last complete "}" that closes an element, truncate there,
    # then close the elements array and root object

    # Find the elements array start
    elements_match = re.search(r'"elements"\s*:\s*\[', raw)
    if elements_match:
        arr_start = elements_match.end()
        # Find all complete element objects (matching braces)
        last_complete_element_end = arr_start
        depth = 0
        in_string = False
        escape_next = False
        for i in range(arr_start, len(raw)):
            c = raw[i]
            if escape_next:
                escape_next = False
                continue
            if c == '\\' and in_string:
                escape_next = True
                continue
            if c == '"' and not escape_next:
                in_string = not in_string
                continue
            if in_string:
                continue
            if c == '{':
                depth += 1
            elif c == '}':
                depth -= 1
                if depth == 0:
                    last_complete_element_end = i + 1

        if last_complete_element_end > arr_start:
            # Take everything up to the elements array, plus complete elements
            header = raw[:arr_start]
            elements_str = raw[arr_start:last_complete_element_end]
            # Remove trailing comma if present
            elements_str = elements_str.rstrip().rstrip(',')
            repaired = header + elements_str + "]}"
            repaired = re.sub(r',\s*([}\]])', r'\1', repaired)
            try:
                return json.loads(repaired)
            except json.JSONDecodeError:
                pass

    # Fallback: brute force — find last valid } and close everything
    depth_curly = 0
    depth_square = 0
    last_valid = 0
    in_string = False
    escape_next = False
    for i, c in enumerate(raw):
        if escape_next:
            escape_next = False
            continue
        if c == '\\' and in_string:
            escape_next = True
            continue
        if c == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if c == '{':
            depth_curly += 1
        elif c == '}':
            depth_curly -= 1
            if depth_curly >= 0:
                last_valid = i
        elif c == '[':
            depth_square += 1
        elif c == ']':
            depth_square -= 1
            if depth_square >= 0:
                last_valid = i

    if last_valid > 0:
        truncated = raw[:last_valid + 1]
        truncated += ']' * max(0, depth_square) + '}' * max(0, depth_curly)
        truncated = re.sub(r',\s*([}\]])', r'\1', truncated)
        try:
            return json.loads(truncated)
        except json.JSONDecodeError:
            pass

    return None

import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from backend.schema import Slide, ElementType, Presentation, SlideElement


DESIGN_SYSTEM_PATH = Path(__file__).parent / "design_system.json"

# ── Call 1: Image Generation Prompt ───────────────────────────────────────────

IMAGE_GEN_PROMPT = """\
You are a world-class presentation designer.

You must REARRANGE the exact same visual building blocks from the reference slide into a COMPLETELY DIFFERENT layout.

Instruction: {instruction}

═══ EXACT STYLE (use these precise values) ═══

{style_description}

═══ BUILDING BLOCKS (use ALL of these — same shapes, same text, same images) ═══

{element_blocks}

═══ NEW LAYOUT (MUST differ from reference) ═══

- Rearrange the building blocks above into a BRAND NEW spatial layout
- Try: multi-column, card grid, sidebar, split-screen, asymmetric composition
- Keep every shape with its exact color/size proportions
- Keep every text block with exact content, font, color
- Keep every image — reposition but do not remove
- Professional spacing — no overlapping text

═══ STRICT RULES ═══

- Slide: 1920×1080 px (16:9)
- Use ONLY the exact hex colors listed — do NOT invent new colors
- Use ONLY the exact fonts listed — do NOT substitute fonts
- Keep the SAME background
- ALL text must appear in the output, word for word
- ALL shapes must appear — circles/ellipses MUST stay as circles/ellipses (NOT rectangles), rectangles stay as rectangles
- ALL images must appear
- Do NOT add arrows, lines, or connectors between elements
- Do NOT add small connector squares or dots between shapes
- Preserve the EXACT shape of each element: if the original has a circle, draw a circle — not a rounded rectangle

Generate the redesigned slide image now.
"""

# ── Call 2: Full JSON Extraction ─────────────────────────────────────────────

JSON_EXTRACT_SYSTEM = """\
You are a precise slide layout engine. You receive:
1. A REFERENCE IMAGE showing the desired NEW LAYOUT
2. The ORIGINAL ELEMENTS with their exact styles (fonts, colors, sizes)

Your job: REARRANGE the original elements to match the layout in the reference image.

OUTPUT FORMAT — complete Slide JSON:
{
  "index": 0,
  "width": 1920,
  "height": 1080,
  "background": { "type": "solid"|"gradient", "color": "#hex", "gradient": "..." | null },
  "elements": [ ...all elements with updated positions... ]
}

ELEMENT RULES:
1. Include EVERY original text and image element — do not drop any
2. Use the STYLE DICTIONARY for all font_family, font_size, font_weight, color values — do NOT guess from the image
3. Only change: x, y, width, height, z_index to match the reference layout
4. You MAY add NEW shape elements (type="shape") for cards/bars/dividers — use colors from the STYLE DICTIONARY
5. For images: keep original id, type, role, image_src — only change position/size
6. Background: copy EXACTLY from original (provided below)
6b. For shapes: keep original id, shape_type, shape_style from originals. Circles stay as "ellipse", rects stay as "rect"
7. NEVER create LINE elements — no arrows, no connectors, no lines of any kind
8. NEVER create small empty rectangles as connectors

SHAPE TYPE RULES:
- Circular/round shapes → shape_type: "ellipse"
- Rectangular shapes → shape_type: "rect"
- shape_type="ellipse" renders as a circle/oval
- shape_type="rect" renders as a rectangle
- For NEW shapes, always include shape_style with fill, opacity

POSITIONING RULES (critical for clean layout):
7. z_index layers: bg shapes 0-9, cards 10-49, images 50-69, text 70-99, foreground 100+
8. Canvas: 1920×1080 px — ALL elements must be fully inside
9. NO text overlap: every text element needs its own clear bounding box
10. Text container sizing: width and height must fit the text content at the given font_size
    - Estimate: width ≈ char_count × font_size × 0.55, height ≈ line_count × font_size × 1.3
    - For multi-line text, ensure height accommodates all lines
11. Minimum padding between text elements: 16px vertical, 20px horizontal
12. Text on colored shapes: position text INSIDE the shape bounds with 12px padding
13. Images: maintain approximate aspect ratio from original
14. Use SHORT IDs for new shapes: "s_1", "s_2", etc.
"""

JSON_EXTRACT_USER = """\
REFERENCE IMAGE (shows the desired new layout):
[attached as image]

{style_dictionary}

ORIGINAL BACKGROUND (use this exactly):
{background_json}

ORIGINAL ELEMENTS (keep all styles, only rearrange positions):
{elements_json}

ORIGINAL IMAGES (keep these with their IDs, just reposition):
{images_summary}

CRITICAL INSTRUCTIONS:
1. Look at the reference image for POSITIONS ONLY (where things are placed)
2. Use the STYLE DICTIONARY above for ALL style values (fonts, colors, sizes)
3. Do NOT guess font sizes from the image — use the exact px values from the dictionary
4. Do NOT guess colors from the image — use the exact hex values from the dictionary
5. Do NOT add any LINE or ARROW elements — no connectors between shapes
6. Do NOT add small white/empty connector rectangles
7. For circular shapes: shape_type="ellipse", for rectangular: shape_type="rect"
8. Match the reference image layout as closely as possible for x, y, width, height
9. Keep ALL text content word-for-word from the original elements
10. Size shapes GENEROUSLY — text inside shapes needs padding (at least 16px on each side)

Return ONLY valid JSON. No explanation.
"""

# ── Refinement Prompt ─────────────────────────────────────────────────────────

REFINEMENT_PROMPT = """\
REFERENCE IMAGE (what it should look like) is the first image.
CURRENT RENDER (what the JSON currently produces) is the second image.

Current JSON:
```json
{schema}
```

Compare the two images. Fix any differences:
1. Missing or mispositioned elements — adjust x, y, width, height
2. Wrong sizes — shapes and text containers should be GENEROUS, not cramped
3. Text that overflows or is cut off — increase container width/height
4. Missing background shapes or decorations
5. Wrong colors or spacing — use the exact hex colors from the JSON
6. OVERLAPPING TEXT — if any text overlaps other text, move them apart
7. Text outside canvas bounds — move inside 1920x1080
8. Text on top of images or images covering text — fix z_index or reposition
9. Circular shapes in reference must have shape_type="ellipse" (NOT "rect")
10. Images/logos must be preserved — do not remove image elements
11. REMOVE any LINE elements — no arrows or connectors
12. REMOVE any small (< 40px) empty/white rectangles — no connector shapes
13. Do NOT change font_size, font_weight, font_family, or color values — keep from original

Return the corrected JSON only. No explanation.
"""


def _load_design_system() -> dict:
    return json.loads(DESIGN_SYSTEM_PATH.read_text())


def _get_client() -> genai.Client:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY environment variable not set. "
            "Set it with: export GEMINI_API_KEY='your-key-here'"
        )
    return genai.Client(api_key=api_key)


def _extract_style_summary(slide: Slide) -> str:
    """Extract a precise, prescriptive style spec with exact hex values from the original slide."""
    lines = []

    # ── Background ──
    bg = slide.background
    if bg.gradient:
        lines.append(f"BACKGROUND: Use this exact CSS gradient → {bg.gradient}")
    elif bg.color:
        lines.append(f"BACKGROUND COLOR: {bg.color}  (use this exact hex)")
    else:
        lines.append("BACKGROUND COLOR: #FFFFFF")

    # ── Collect ALL unique colors used ──
    all_colors = set()
    if bg.color:
        all_colors.add(bg.color)

    shape_colors = set()
    for el in slide.elements:
        if el.shape_style and el.shape_style.fill:
            fill = el.shape_style.fill
            if not fill.startswith("linear") and not fill.startswith("radial"):
                shape_colors.add(fill)
                all_colors.add(fill)
        if el.shape_style and el.shape_style.stroke:
            all_colors.add(el.shape_style.stroke)
        if el.text_runs:
            for run in el.text_runs:
                all_colors.add(run.style.color)

    lines.append(f"\nCOLOR PALETTE (use ONLY these colors):")
    for c in sorted(all_colors):
        lines.append(f"  {c}")

    if shape_colors:
        lines.append(f"\nACCENT/SHAPE COLORS: {', '.join(sorted(shape_colors))}")

    # ── Collect text styles by role ──
    text_styles = {}
    for el in slide.elements:
        if el.text_runs:
            for run in el.text_runs:
                if not run.text.strip():
                    continue
                s = run.style
                role = el.role.value if el.role else "unknown"
                key = f"{role}_{s.font_family}_{s.font_size}_{s.font_weight}_{s.color}"
                if key not in text_styles:
                    text_styles[key] = {
                        "role": role,
                        "font": s.font_family,
                        "size": s.font_size,
                        "weight": s.font_weight,
                        "color": s.color,
                        "italic": s.italic,
                    }

    if text_styles:
        lines.append(f"\nTEXT STYLES (use these exact values):")
        for st in text_styles.values():
            italic_str = " italic" if st["italic"] else ""
            lines.append(
                f"  {st['role'].upper()}: font=\"{st['font']}\" "
                f"size={st['size']}px weight={st['weight']} "
                f"color={st['color']}{italic_str}"
            )

    return "\n".join(lines)


def _extract_text_content(slide: Slide) -> str:
    """Extract all text content from a slide, grouped by role."""
    content_parts = []
    for el in slide.elements:
        if el.text_runs:
            text = "".join(r.text for r in el.text_runs).strip()
            if text:
                role = el.role.value if el.role else "unknown"
                content_parts.append(f"[{role}] {text}")
    return "\n".join(content_parts)


def _extract_element_blocks(slide: Slide) -> str:
    """Describe original elements as building blocks for Gemini image generation.

    Lists every shape, text block, and image so Gemini knows exactly which
    visual components to include in the redesigned layout.
    """
    blocks = []
    bg = slide.background

    # Background
    if bg.gradient:
        blocks.append(f"BACKGROUND: gradient → {bg.gradient}")
    elif bg.color:
        blocks.append(f"BACKGROUND: solid color {bg.color}")

    shape_count = 0
    text_count = 0
    image_count = 0

    for el in slide.elements:
        role = el.role.value if el.role else "unknown"

        if el.type == ElementType.SHAPE and el.shape_style:
            shape_count += 1
            ss = el.shape_style
            fill_desc = ss.fill or "transparent"
            size_desc = f"{int(el.width)}×{int(el.height)}px"
            shape_desc = el.shape_type or "rect"
            # Make shape type visually clear
            if shape_desc == "ellipse":
                type_label = "CIRCLE/ELLIPSE"
            elif shape_desc == "polygon":
                type_label = "POLYGON"
            else:
                type_label = "RECTANGLE"
            extra = ""
            if ss.corner_radius:
                extra += f", corner_radius={ss.corner_radius}px"
            if ss.opacity < 1.0:
                extra += f", opacity={ss.opacity}"
            if ss.stroke:
                extra += f", stroke={ss.stroke}"
            blocks.append(
                f"SHAPE ({type_label}): id={el.id}, {shape_desc} {size_desc}, fill={fill_desc}{extra}, role={role}"
            )

        elif el.type == ElementType.TEXT and el.text_runs:
            text_count += 1
            text = "".join(r.text for r in el.text_runs).strip()
            if not text:
                continue
            # Get first run's style
            s = el.text_runs[0].style
            blocks.append(
                f"TEXT [{role}]: \"{text}\" — "
                f"font=\"{s.font_family}\" {s.font_weight} {s.font_size}px color={s.color}"
            )

        elif el.type == ElementType.IMAGE:
            image_count += 1
            alt = el.image_alt or "image"
            size_desc = f"{int(el.width)}×{int(el.height)}px"
            label = "LOGO IMAGE" if role == "logo" else "IMAGE"
            blocks.append(
                f"{label}: id={el.id}, {alt} ({size_desc}), role={role} — include this image from the reference"
            )

        elif el.type == ElementType.LINE:
            line_count = line_count if 'line_count_var' in dir() else 0
            color = el.line_color or "#000000"
            width = el.line_width or 1
            from_pos = f"({int(el.x)},{int(el.y)})"
            to_pos = f"({int(el.x2 or el.x + el.width)},{int(el.y2 or el.y + el.height)})"
            blocks.append(
                f"LINE/ARROW: id={el.id}, from={from_pos} to={to_pos}, "
                f"color={color}, width={width}px, role={role} — connector/arrow between elements"
            )

    # Count lines
    line_el_count = sum(1 for el in slide.elements if el.type == ElementType.LINE)
    total = f"\nTOTAL: {shape_count} shapes, {text_count} text blocks, {image_count} images"
    if line_el_count:
        total += f", {line_el_count} lines/arrows"
    blocks.append(total)
    return "\n".join(blocks)


def _slide_to_schema_json(slide: Slide) -> str:
    """Convert slide to JSON string, excluding heavy base64 image data."""
    data = slide.model_dump()
    for el in data.get("elements", []):
        if el.get("image_src") and el["image_src"].startswith("data:"):
            el["image_src"] = "[IMAGE]"
    bg = data.get("background", {})
    if bg.get("image_src", ""):
        bg["image_src"] = "[SCREENSHOT]"
    return json.dumps(data, indent=2)


def _call_1_generate_image(
    client: genai.Client,
    screenshot: Image.Image,
    instruction: str,
    slide: "Slide | None" = None,
) -> Image.Image | None:
    """Call 1: Generate a beautiful reference image of the redesigned slide."""
    style_desc = _extract_style_summary(slide) if slide else "Use a modern, professional style"
    element_blocks = _extract_element_blocks(slide) if slide else ""

    prompt = IMAGE_GEN_PROMPT.format(
        instruction=instruction,
        style_description=style_desc,
        element_blocks=element_blocks,
    )

    print("[Gemini Call 1] Generating reference image...")

    response = client.models.generate_content(
        model="gemini-3-pro-image-preview",
        contents=[_pil_to_part(screenshot), prompt],
        config=types.GenerateContentConfig(
            response_modalities=["TEXT", "IMAGE"],
            temperature=1.0,
        ),
    )

    for part in response.parts:
        if part.inline_data is not None:
            img_bytes = part.inline_data.data
            img = Image.open(io.BytesIO(img_bytes))
            print(f"[Gemini Call 1] Got reference image: {img.size}")
            return img
        elif part.text is not None:
            print(f"[Gemini Call 1] Text response: {part.text[:200]}")

    print("[Gemini Call 1] No image generated, falling back to JSON-only flow")
    return None


def _elements_to_compact_json(slide: Slide) -> str:
    """Serialize slide elements compactly for the prompt, stripping base64 image data."""
    elements = []
    for el in slide.elements:
        d = el.model_dump(exclude_none=True)
        # Strip base64 but keep the id so Gemini can reference it
        if d.get("image_src") and d["image_src"].startswith("data:"):
            d["image_src"] = f"[ORIGINAL_IMAGE:{el.id}]"
        elements.append(d)
    return json.dumps(elements, indent=1)


def _build_style_dictionary(slide: Slide) -> str:
    """Build a structured, human-readable style reference for Call 2.

    This gives Gemini an unambiguous lookup table so it doesn't need to
    guess font sizes, colors, or shape fills from the reference image.
    """
    lines = []

    # ── Background ──
    bg = slide.background
    lines.append("═══ STYLE DICTIONARY (use these EXACT values) ═══\n")
    if bg.gradient:
        lines.append(f"BACKGROUND: gradient → {bg.gradient}")
    elif bg.color:
        lines.append(f"BACKGROUND: {bg.color}")

    # ── Color palette ──
    all_colors = set()
    if bg.color:
        all_colors.add(bg.color)
    for el in slide.elements:
        if el.shape_style and el.shape_style.fill:
            f = el.shape_style.fill
            if not f.startswith("linear") and not f.startswith("radial"):
                all_colors.add(f)
        if el.text_runs:
            for run in el.text_runs:
                all_colors.add(run.style.color)
    lines.append(f"\nCOLOR PALETTE (use ONLY these): {', '.join(sorted(all_colors))}")

    # ── Per-element style table ──
    lines.append("\n── ELEMENT STYLES (id → exact style) ──")

    for el in slide.elements:
        if el.type == ElementType.TEXT and el.text_runs:
            text = "".join(r.text for r in el.text_runs).strip()
            if not text:
                continue
            s = el.text_runs[0].style
            preview = text[:60] + ("..." if len(text) > 60 else "")
            lines.append(
                f"  {el.id}: TEXT \"{preview}\"\n"
                f"    font_family=\"{s.font_family}\", font_size={s.font_size}px, "
                f"font_weight={s.font_weight}, color={s.color}"
            )

        elif el.type == ElementType.SHAPE and el.shape_style:
            ss = el.shape_style
            lines.append(
                f"  {el.id}: SHAPE type={el.shape_type or 'rect'}, "
                f"fill={ss.fill or 'none'}, opacity={ss.opacity}, "
                f"corner_radius={ss.corner_radius}"
            )

        elif el.type == ElementType.IMAGE:
            lines.append(
                f"  {el.id}: IMAGE size={int(el.width)}x{int(el.height)}, "
                f"role={el.role.value if el.role else 'unknown'}"
            )

    # ── Font size rules (explicit) ──
    # Collect unique font sizes used
    font_sizes = {}
    for el in slide.elements:
        if el.text_runs:
            role = el.role.value if el.role else "body"
            for run in el.text_runs:
                if run.text.strip():
                    key = f"{role}_{run.style.font_size}_{run.style.font_weight}"
                    if key not in font_sizes:
                        font_sizes[key] = {
                            "role": role,
                            "size": run.style.font_size,
                            "weight": run.style.font_weight,
                            "font": run.style.font_family,
                        }

    if font_sizes:
        lines.append("\n── FONT SIZE RULES (MUST use these exact sizes) ──")
        for fs in font_sizes.values():
            lines.append(
                f"  {fs['role'].upper()}: {fs['size']}px, weight={fs['weight']}, "
                f"font=\"{fs['font']}\""
            )

    return "\n".join(lines)


def _images_summary(slide: Slide) -> str:
    """Create a summary of image elements for the prompt."""
    parts = []
    for el in slide.elements:
        if el.type == ElementType.IMAGE and el.image_src:
            role = el.role.value if el.role else "unknown"
            parts.append(
                f"- id=\"{el.id}\", role={role}, "
                f"original_pos=({el.x},{el.y}), size={el.width}x{el.height}"
            )
    if not parts:
        return "No images in original slide."
    return "\n".join(parts)


def _call_2_extract_json(
    client: genai.Client,
    reference_image: Image.Image,
    slide: Slide,
) -> dict | None:
    """Call 2: Rearrange original elements to match reference image layout."""
    # Normalize reference image to 1920x1080 so coordinates match the target canvas
    target_w, target_h = int(slide.width), int(slide.height)
    if reference_image.size != (target_w, target_h):
        print(f"[Gemini Call 2] Resizing reference from {reference_image.size} to ({target_w}, {target_h})")
        reference_image = reference_image.resize((target_w, target_h), Image.LANCZOS)

    # Serialize background
    bg_data = slide.background.model_dump(exclude_none=True)
    if bg_data.get("image_src"):
        bg_data.pop("image_src")  # Don't send screenshot
    background_json = json.dumps(bg_data, indent=1)

    # Serialize elements (compact, no base64)
    elements_json = _elements_to_compact_json(slide)
    images_sum = _images_summary(slide)
    style_dict = _build_style_dictionary(slide)

    user_prompt = JSON_EXTRACT_USER.format(
        style_dictionary=style_dict,
        background_json=background_json,
        elements_json=elements_json,
        images_summary=images_sum,
    )

    print("[Gemini Call 2] Rearranging elements to match reference layout...")

    response = client.models.generate_content(
        model="gemini-3-pro-preview",
        contents=[_pil_to_part(reference_image), user_prompt],
        config=types.GenerateContentConfig(
            system_instruction=JSON_EXTRACT_SYSTEM,
            response_mime_type="application/json",
            temperature=0.3,
            max_output_tokens=65536,
        ),
    )

    try:
        data = json.loads(response.text)
        print(f"[Gemini Call 2] JSON extracted: {len(data.get('elements', []))} elements")
        return data
    except json.JSONDecodeError as e:
        print(f"[Gemini Call 2] JSON parse error: {e}")
        print(f"[Gemini Call 2] Raw: {response.text[:500]}")
        data = _repair_json(response.text)
        if data:
            print(f"[Gemini Call 2] JSON repaired: {len(data.get('elements', []))} elements")
            return data
        return None


def _refinement_pass(
    client: genai.Client,
    reference_image: Image.Image,
    rendered_image: Image.Image,
    current_slide: Slide,
) -> dict | None:
    """Refinement: compare rendered JSON result with reference image and adjust."""
    # Ensure both images are at the target canvas size
    target_w, target_h = int(current_slide.width), int(current_slide.height)
    if reference_image.size != (target_w, target_h):
        reference_image = reference_image.resize((target_w, target_h), Image.LANCZOS)
    if rendered_image.size != (target_w, target_h):
        rendered_image = rendered_image.resize((target_w, target_h), Image.LANCZOS)

    schema_json = _slide_to_schema_json(current_slide)

    prompt = REFINEMENT_PROMPT.format(schema=schema_json)

    print("[Gemini Refine] Comparing rendered vs reference...")

    response = client.models.generate_content(
        model="gemini-3-pro-preview",
        contents=[_pil_to_part(reference_image), _pil_to_part(rendered_image), prompt],
        config=types.GenerateContentConfig(
            system_instruction=JSON_EXTRACT_SYSTEM,
            response_mime_type="application/json",
            temperature=0.3,
            max_output_tokens=65536,
        ),
    )

    try:
        data = json.loads(response.text)
        print("[Gemini Refine] Refinement JSON received")
        return data
    except json.JSONDecodeError as e:
        print(f"[Gemini Refine] JSON parse error: {e}")
        data = _repair_json(response.text)
        if data:
            print("[Gemini Refine] JSON repaired")
            return data
        return None


def _post_process_slide(
    new_slide: Slide,
    original_slide: Slide,
    logo_element: SlideElement | None = None,
) -> Slide:
    """Post-process the redesigned slide:
    1. Force background from original
    2. Restore image_src from original elements + enforce min image sizes
    2b. Restore dropped shapes + force shape_style/shape_type from originals
    3. Force original visual identity (font, weight, color) — NOT size (layout-dependent)
    4. Add logo if missing
    5. Clamp all elements to canvas bounds
    6. Resolve text-on-text overlaps by shifting elements apart
    """
    W, H = int(new_slide.width), int(new_slide.height)

    # ── 1. Force background from original ─────────────────────────────────
    orig_bg = original_slide.background
    new_slide.background.type = orig_bg.type
    new_slide.background.color = orig_bg.color
    new_slide.background.gradient = orig_bg.gradient
    # Don't copy image_src (screenshot) — keep bg as solid/gradient
    print(f"[PostProcess] Forced background: type={orig_bg.type}, color={orig_bg.color}")

    # ── 2. Restore image_src and enforce minimum sizes from originals ────
    # Build maps: original element id -> image_src, and id -> (width, height)
    original_image_map = {}
    original_image_sizes = {}
    for el in original_slide.elements:
        if el.type == ElementType.IMAGE and el.image_src:
            original_image_map[el.id] = el.image_src
            original_image_sizes[el.id] = (el.width, el.height)

    # For each image element in the new slide, restore image_src from original
    images_restored = 0
    used_original_ids = set()
    for el in new_slide.elements:
        if el.type == ElementType.IMAGE:
            restored = False
            orig_id = None

            # 1. Check for [ORIGINAL_IMAGE:id] placeholder
            if el.image_src and "[ORIGINAL_IMAGE:" in el.image_src:
                orig_id = el.image_src.split("[ORIGINAL_IMAGE:")[-1].rstrip("]").strip()
                if orig_id in original_image_map:
                    el.image_src = original_image_map[orig_id]
                    used_original_ids.add(orig_id)
                    restored = True

            # 2. Match by element ID
            if not restored and el.id in original_image_map:
                el.image_src = original_image_map[el.id]
                orig_id = el.id
                used_original_ids.add(el.id)
                restored = True

            # 3. If image_src is empty/placeholder, try to match by role or position
            if not restored and (not el.image_src or not el.image_src.startswith("data:")):
                # Find an unmatched original image
                for oid, osrc in original_image_map.items():
                    if oid not in used_original_ids:
                        el.image_src = osrc
                        orig_id = oid
                        used_original_ids.add(oid)
                        restored = True
                        break

            if restored:
                images_restored += 1

            # Enforce minimum image size: at least 50% of original dimensions
            match_id = orig_id or el.id
            if match_id in original_image_sizes:
                orig_w, orig_h = original_image_sizes[match_id]
                min_w = orig_w * 0.5
                min_h = orig_h * 0.5
                if el.width < min_w:
                    el.width = min_w
                if el.height < min_h:
                    el.height = min_h

    # If Gemini dropped images entirely, add them back from original
    new_image_ids = {el.id for el in new_slide.elements if el.type == ElementType.IMAGE}
    for orig_el in original_slide.elements:
        if orig_el.type == ElementType.IMAGE and orig_el.image_src and orig_el.id not in new_image_ids:
            img_copy = orig_el.model_copy(deep=True)
            new_slide.elements.append(img_copy)
            images_restored += 1
            print(f"[PostProcess] Added missing image: id={orig_el.id}, role={orig_el.role}")

    print(f"[PostProcess] Restored {images_restored} images from original")

    # ── 2b. Restore shapes: force shape_style/shape_type + add dropped shapes ──
    # Build map: original shape id -> original element
    original_shapes = [
        el for el in original_slide.elements
        if el.type == ElementType.SHAPE and el.shape_style
    ]
    original_shape_by_id: dict[str, SlideElement] = {el.id: el for el in original_shapes}

    def _match_shape_to_original(el: SlideElement) -> SlideElement | None:
        """Match a new shape to an original by ID first, then by fill color."""
        # 1. Exact ID match
        if el.id in original_shape_by_id:
            return original_shape_by_id[el.id]
        # 2. Fuzzy match by fill color (same fill = same original shape)
        el_fill = el.shape_style.fill if el.shape_style else None
        if el_fill:
            for orig in original_shapes:
                if orig.shape_style and orig.shape_style.fill == el_fill:
                    return orig
        return None

    def _force_shape_from_original(el: SlideElement, orig: SlideElement):
        """Force shape_type and shape_style from original onto new element."""
        if orig.shape_type:
            el.shape_type = orig.shape_type
        if orig.shape_style:
            if not el.shape_style:
                el.shape_style = orig.shape_style.model_copy(deep=True)
            else:
                if orig.shape_style.fill:
                    el.shape_style.fill = orig.shape_style.fill
                if orig.shape_style.stroke:
                    el.shape_style.stroke = orig.shape_style.stroke
                    el.shape_style.stroke_width = orig.shape_style.stroke_width
                el.shape_style.opacity = orig.shape_style.opacity
                if orig.shape_style.corner_radius:
                    el.shape_style.corner_radius = orig.shape_style.corner_radius

    shapes_fixed = 0
    for el in new_slide.elements:
        if el.type == ElementType.SHAPE:
            orig = _match_shape_to_original(el)
            if orig:
                _force_shape_from_original(el, orig)
                shapes_fixed += 1

    # Restore dropped shapes from original (same pattern as images)
    new_shape_ids = {el.id for el in new_slide.elements if el.type == ElementType.SHAPE}
    # Also check by fill color — if any original fill color is missing, the shape was dropped
    new_shape_fills = {
        el.shape_style.fill for el in new_slide.elements
        if el.type == ElementType.SHAPE and el.shape_style and el.shape_style.fill
    }
    shapes_added = 0
    for orig_el in original_shapes:
        if orig_el.id not in new_shape_ids:
            # Check if a shape with same fill already exists (was re-IDed by Gemini)
            if orig_el.shape_style and orig_el.shape_style.fill and orig_el.shape_style.fill in new_shape_fills:
                continue  # Already matched by fill in the loop above
            shape_copy = orig_el.model_copy(deep=True)
            new_slide.elements.append(shape_copy)
            shapes_added += 1
            print(f"[PostProcess] Added missing shape: id={orig_el.id}, type={orig_el.shape_type}, fill={orig_el.shape_style.fill if orig_el.shape_style else 'none'}")

    print(f"[PostProcess] Forced styles on {shapes_fixed} shapes, added {shapes_added} missing shapes")

    # ── 2b-ii. Auto-detect circular shapes created by Gemini ─────────────
    # Gemini often creates circles but sets shape_type="rect". Detect by:
    # 1. width ≈ height (aspect ratio close to 1:1) AND
    # 2. Has high corner_radius OR corner_radius >= min(w,h)/2
    # Convert these to shape_type="ellipse" so they render as circles.
    circles_fixed = 0
    for el in new_slide.elements:
        if el.type == ElementType.SHAPE and el.shape_type != "ellipse":
            w, h = el.width, el.height
            if w > 5 and h > 5:
                ratio = min(w, h) / max(w, h)
                # Near-square shape: check corner_radius or just very close to 1:1
                if ratio > 0.85:
                    cr = el.shape_style.corner_radius if el.shape_style else 0
                    half_min = min(w, h) / 2
                    # If corner_radius >= half the smaller dimension, it's meant to be a circle
                    if cr >= half_min * 0.8:
                        el.shape_type = "ellipse"
                        circles_fixed += 1
                    # If very close to square (ratio > 0.95) and small (likely icon/bullet circle)
                    elif ratio > 0.95 and max(w, h) < 200:
                        el.shape_type = "ellipse"
                        circles_fixed += 1
    if circles_fixed:
        print(f"[PostProcess] Auto-detected {circles_fixed} circular shapes (rect → ellipse)")

    # ── 2c. Remove ALL line/arrow elements (hallucinated by Gemini) ─────
    original_line_ids = {el.id for el in original_slide.elements if el.type == ElementType.LINE}
    lines_before = len(new_slide.elements)
    new_slide.elements = [
        el for el in new_slide.elements
        if not (el.type == ElementType.LINE and el.id not in original_line_ids)
    ]
    lines_removed = lines_before - len(new_slide.elements)
    if lines_removed:
        print(f"[PostProcess] Removed {lines_removed} hallucinated line/arrow elements")

    # ── 2d. Remove small empty connector rectangles (hallucinated) ────────
    # These are small white/transparent shapes Gemini adds as connectors
    rects_before = len(new_slide.elements)
    new_slide.elements = [
        el for el in new_slide.elements
        if not (
            el.type == ElementType.SHAPE
            and el.shape_style
            and max(el.width, el.height) < 40  # Very small
            and (
                not el.shape_style.fill  # No fill (transparent)
                or el.shape_style.fill in ("#FFFFFF", "#ffffff", "white", "#fff")  # White fill
                or el.shape_style.fill == "transparent"
            )
        )
    ]
    rects_removed = rects_before - len(new_slide.elements)
    if rects_removed:
        print(f"[PostProcess] Removed {rects_removed} small empty connector shapes")

    # ── 3. Force ALL original text styles (not just fonts) ──────────────
    # Strategy: match new text elements to originals by text content,
    # then force ALL style properties from the original.

    # Build map: normalized text → list of (element, run_index, TextStyle) from original
    def _normalize(t: str) -> str:
        return " ".join(t.lower().split())

    original_text_styles: dict[str, list[tuple["SlideElement", int, "TextStyle"]]] = {}
    original_role_styles: dict[str, "TextStyle"] = {}
    font_counts: dict[str, int] = {}

    for el in original_slide.elements:
        if el.text_runs:
            role = el.role.value if el.role else "unknown"
            for ri, run in enumerate(el.text_runs):
                if not run.text.strip():
                    continue
                norm = _normalize(run.text)
                if norm not in original_text_styles:
                    original_text_styles[norm] = []
                original_text_styles[norm].append((el, ri, run.style))
                # First style per role wins
                if role not in original_role_styles:
                    original_role_styles[role] = run.style
                f = run.style.font_family
                if f:
                    font_counts[f] = font_counts.get(f, 0) + len(run.text)

    default_font = max(font_counts, key=font_counts.get) if font_counts else "Inter"
    # Also compute default style from most common role (body or title)
    default_style = original_role_styles.get("body") or original_role_styles.get("title")

    def _apply_original_style(run_style, orig_style):
        """Force ALL visual properties from original onto the new run style.

        We force: font_family, font_size, font_weight, color, italic.
        font_size is forced because Gemini systematically shrinks text.
        The style dictionary already tells Gemini the right sizes, but
        we enforce it here as a safety net.
        """
        run_style.font_family = orig_style.font_family or default_font
        run_style.font_size = orig_style.font_size
        run_style.font_weight = orig_style.font_weight
        run_style.color = orig_style.color
        run_style.italic = orig_style.italic
        if orig_style.text_decoration:
            run_style.text_decoration = orig_style.text_decoration

    styles_matched = 0
    for el in new_slide.elements:
        if not el.text_runs:
            continue
        role = el.role.value if el.role else "unknown"
        for run in el.text_runs:
            if not run.text.strip():
                continue
            norm = _normalize(run.text)

            # 1. Exact text content match
            if norm in original_text_styles:
                orig_style = original_text_styles[norm][0][2]
                _apply_original_style(run.style, orig_style)
                styles_matched += 1
                continue

            # 2. Substring match — if original text contains or is contained by new text
            matched = False
            for orig_norm, orig_entries in original_text_styles.items():
                if orig_norm in norm or norm in orig_norm:
                    _apply_original_style(run.style, orig_entries[0][2])
                    styles_matched += 1
                    matched = True
                    break

            if matched:
                continue

            # 3. Role-based fallback
            if role in original_role_styles:
                _apply_original_style(run.style, original_role_styles[role])
                styles_matched += 1
                continue

            # 4. Default font fallback
            run.style.font_family = default_font
            if default_style:
                _apply_original_style(run.style, default_style)

    print(f"[PostProcess] Matched and forced styles on {styles_matched} text runs")

    # ── 4. Add logo if missing ────────────────────────────────────────────
    if logo_element:
        has_logo = any(
            el.role and el.role.value == "logo"
            for el in new_slide.elements
        )
        if not has_logo:
            logo_copy = logo_element.model_copy(deep=True)
            logo_copy.id = "logo_carry"
            logo_copy.z_index = max((el.z_index for el in new_slide.elements), default=0) + 1
            new_slide.elements.append(logo_copy)
            print(f"[PostProcess] Added logo from slide 0")

    # ── 5. Clamp all elements to canvas bounds ────────────────────────────
    for el in new_slide.elements:
        el.x = max(0, min(el.x, W - 10))
        el.y = max(0, min(el.y, H - 10))
        if el.x + el.width > W:
            el.width = max(50, W - el.x)
        if el.y + el.height > H:
            el.height = max(20, H - el.y)

    # ── 6. Resolve text-on-text overlaps ──────────────────────────────────
    text_els = [el for el in new_slide.elements if el.type == ElementType.TEXT and el.text_runs]
    # Sort by z_index so higher-z elements are pushed down when overlapping
    text_els.sort(key=lambda e: e.z_index)
    overlaps_fixed = 0
    for i in range(len(text_els)):
        for j in range(i + 1, len(text_els)):
            a, b = text_els[i], text_els[j]
            # Check bounding box overlap
            if (a.x < b.x + b.width and a.x + a.width > b.x and
                    a.y < b.y + b.height and a.y + a.height > b.y):
                # Push b below a
                gap = 8
                new_y = a.y + a.height + gap
                if new_y + b.height <= H:
                    b.y = new_y
                    overlaps_fixed += 1

    if overlaps_fixed:
        print(f"[PostProcess] Fixed {overlaps_fixed} text overlaps")

    return new_slide


def redesign_slide(
    slide: Slide,
    screenshot_path: str | None = None,
    instruction: str = "Rearrange elements into a completely new layout. Use cards, columns, or a sidebar. Keep the same colors and fonts but make the spatial arrangement totally different.",
    palette: str = "modern-dark",
    max_iterations: int = 2,
    mode: str = "restyle",
    presentation: Presentation | None = None,
) -> tuple[Slide, str | None]:
    """
    2-call pipeline to redesign a slide.

    Returns:
        Tuple of (new Slide with ALL elements editable, path to reference image or None)
    """
    client = _get_client()
    reference_image_path = None

    # ── Load screenshot ──────────────────────────────────────────────────
    screenshot = None
    if screenshot_path and Path(screenshot_path).exists():
        screenshot = Image.open(screenshot_path)

    if mode == "restructure":
        full_instruction = (
            f"{instruction}\n\n"
            "RESTRUCTURE the layout completely: "
            "create columns, grids, cards, new text blocks. "
            "Keep the same colors, fonts, and style — but rearrange everything "
            "into a completely different spatial layout."
        )
    else:
        full_instruction = instruction

    # ── Call 1: Generate reference image ──────────────────────────────────
    reference_image = None
    if screenshot:
        reference_image = _call_1_generate_image(client, screenshot, full_instruction, slide)

    if reference_image:
        ref_dir = Path(screenshot_path).parent if screenshot_path else Path(tempfile.mkdtemp())
        slide_idx = slide.index
        reference_image_path = str(ref_dir / f"slide_{slide_idx}_reference.png")
        reference_image.save(reference_image_path)
        print(f"[Pipeline] Reference image saved to {reference_image_path}")

    # ── Call 2: Extract FULL editable JSON ────────────────────────────────
    new_data = None
    if reference_image:
        new_data = _call_2_extract_json(client, reference_image, slide)

    if not new_data:
        print("[Pipeline] Falling back to direct JSON redesign...")
        new_data = _fallback_json_redesign(client, slide, full_instruction, palette, mode)

    if not new_data:
        print("[Pipeline] All methods failed, returning original slide")
        return slide, reference_image_path

    # Ensure background is NOT an image (must be editable color/gradient)
    bg = new_data.get("background", {})
    if bg.get("type") == "image" or bg.get("image_src"):
        bg["type"] = "solid"
        bg["image_src"] = None

    try:
        new_slide = Slide.model_validate(new_data)
    except Exception as e:
        print(f"[Pipeline] Schema validation failed: {e}")
        print(f"[Pipeline] Data keys: {list(new_data.keys())}")
        return slide, reference_image_path

    # ── Post-process: carry images, fix fonts, clamp positions ────────────
    # Find logo from slide 0 of the presentation
    logo_element = None
    if presentation and presentation.slides:
        # 1. Look for explicit logo role
        for el in presentation.slides[0].elements:
            if el.role and el.role.value == "logo" and el.image_src:
                logo_element = el
                break
        # 2. Fallback: first small image on slide 0 (likely a logo)
        if not logo_element:
            for el in presentation.slides[0].elements:
                if el.type == ElementType.IMAGE and el.image_src and el.width < 500 and el.height < 300:
                    logo_element = el
                    break
        # 3. Search all slides for explicit logo role
        if not logo_element:
            for s in presentation.slides:
                for el in s.elements:
                    if el.role and el.role.value == "logo" and el.image_src:
                        logo_element = el
                        break
                if logo_element:
                    break

    new_slide = _post_process_slide(new_slide, slide, logo_element)

    # ── Feedback Loop: render → compare → refine ─────────────────────────
    if reference_image and max_iterations > 1:
        from backend.renderer.html_renderer import render_slide_to_png

        for iteration in range(1, max_iterations):
            tmp_path = tempfile.mktemp(suffix=f"_iter{iteration}.png")
            try:
                render_slide_to_png(new_slide, tmp_path)
                rendered_img = Image.open(tmp_path)
            except Exception as e:
                print(f"[Pipeline] Render failed at iteration {iteration}: {e}")
                break

            refined_data = _refinement_pass(
                client, reference_image, rendered_img, new_slide
            )

            if refined_data:
                rbg = refined_data.get("background", {})
                if rbg.get("type") == "image" or rbg.get("image_src"):
                    rbg["type"] = "solid"
                    rbg["image_src"] = None
                try:
                    new_slide = Slide.model_validate(refined_data)
                    # Re-apply post-processing after refinement to keep styles correct
                    new_slide = _post_process_slide(new_slide, slide, logo_element)
                except Exception as e:
                    print(f"[Pipeline] Refinement validation failed: {e}")
                    break

            Path(tmp_path).unlink(missing_ok=True)

    return new_slide, reference_image_path


def _fallback_json_redesign(
    client: genai.Client,
    slide: Slide,
    instruction: str,
    palette: str,
    mode: str,
) -> dict | None:
    """Fallback: direct JSON-only redesign if image gen fails."""
    design_system = _load_design_system()
    style_summary = _extract_style_summary(slide)
    text_content = _extract_text_content(slide)

    system_prompt = (
        "You are a world-class presentation designer. "
        "Create a complete editable slide JSON from the content provided. "
        "Return ONLY valid JSON. "
        "Use the schema structure from the system prompt."
    )

    user_prompt = (
        f"Create a beautiful slide with this content:\n\n"
        f"{text_content}\n\n"
        f"Style guide:\n{style_summary}\n\n"
        f"Design system:\n```json\n{json.dumps(design_system, indent=2)}\n```\n\n"
        f"{instruction}\n\n"
        f'Use the "{palette}" palette. Return ONLY the complete slide JSON.'
    )

    print("[Fallback] Direct JSON redesign...")

    response = client.models.generate_content(
        model="gemini-3-pro-preview",
        contents=[user_prompt],
        config=types.GenerateContentConfig(
            system_instruction=JSON_EXTRACT_SYSTEM,
            response_mime_type="application/json",
            temperature=0.7,
            max_output_tokens=65536,
        ),
    )

    try:
        return json.loads(response.text)
    except json.JSONDecodeError as e:
        print(f"[Fallback] JSON parse error: {e}")
        return _repair_json(response.text)
