"""FastAPI backend — orchestrates the full slide redesign pipeline."""

import json
import shutil
import tempfile
import uuid
from pathlib import Path

import base64

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.parser import parse_pdf, parse_pptx
from backend.renderer.html_renderer import render_slide_to_html, render_slide_to_png
from backend.ai.gemini_redesign import redesign_slide
from backend.schema import Slide, Presentation

app = FastAPI(title="Slide Redesigner", version="0.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory session store for POC
SESSIONS: dict[str, dict] = {}

# Serve frontend
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
if (FRONTEND_DIR / "index.html").exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# ── Upload & Parse ──────────────────────────────────────────────────────────

@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    """Upload a PDF or PPTX file, parse it, return the slide schemas."""
    if not file.filename:
        raise HTTPException(400, "No filename")

    ext = Path(file.filename).suffix.lower()
    if ext not in (".pdf", ".pptx"):
        raise HTTPException(400, f"Unsupported file type: {ext}. Use .pdf or .pptx")

    # Save to temp
    session_id = str(uuid.uuid4())
    session_dir = Path(tempfile.mkdtemp(prefix=f"slide_{session_id}_"))
    file_path = session_dir / file.filename

    with open(file_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    # Parse
    try:
        if ext == ".pdf":
            presentation = parse_pdf(str(file_path))
        else:
            presentation = parse_pptx(str(file_path))
    except Exception as e:
        raise HTTPException(500, f"Failed to parse file: {e}")

    # Store session
    SESSIONS[session_id] = {
        "dir": str(session_dir),
        "file_path": str(file_path),
        "presentation": presentation,
        "redesigned": {},  # slide_idx -> redesigned Slide
        "reference_images": {},  # slide_idx -> path to reference PNG
    }

    # Return presentation schema (without heavy base64 for initial response)
    data = presentation.model_dump()
    for slide in data["slides"]:
        # Strip background screenshot (used only for Gemini, not sent to frontend)
        bg = slide.get("background") or {}
        bg_src = bg.get("image_src") or ""
        if bg_src and len(bg_src) > 200:
            bg["image_src"] = ""
        for el in slide["elements"]:
            if el.get("image_src") and len(el["image_src"]) > 200:
                el["_has_image"] = True
                el["image_src"] = ""  # strip for initial payload

    return {
        "session_id": session_id,
        "slide_count": len(presentation.slides),
        "presentation": data,
    }


# ── Render ──────────────────────────────────────────────────────────────────

@app.get("/api/render/{session_id}/{slide_idx}")
async def render_slide(session_id: str, slide_idx: int, version: str = "original"):
    """Render a slide to PNG and return the image."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    pres: Presentation = session["presentation"]
    if slide_idx < 0 or slide_idx >= len(pres.slides):
        raise HTTPException(404, f"Slide {slide_idx} not found")

    if version == "redesigned" and slide_idx in session["redesigned"]:
        slide = session["redesigned"][slide_idx]
    else:
        slide = pres.slides[slide_idx]

    # Render to PNG via HTML renderer (all elements rendered as editable)
    png_path = Path(session["dir"]) / f"slide_{slide_idx}_{version}.png"

    if not png_path.exists():
        try:
            render_slide_to_png(slide, str(png_path))
        except Exception as e:
            raise HTTPException(500, f"Render failed: {e}")

    return FileResponse(str(png_path), media_type="image/png")


@app.get("/api/render/{session_id}/{slide_idx}/html")
async def render_slide_html(session_id: str, slide_idx: int, version: str = "original"):
    """Return the HTML render of a slide."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    pres: Presentation = session["presentation"]
    if slide_idx < 0 or slide_idx >= len(pres.slides):
        raise HTTPException(404, f"Slide {slide_idx} not found")

    if version == "redesigned" and slide_idx in session["redesigned"]:
        slide = session["redesigned"][slide_idx]
    else:
        slide = pres.slides[slide_idx]

    html = render_slide_to_html(slide)
    return JSONResponse({"html": html})


# ── Reference Image ─────────────────────────────────────────────────────────

@app.get("/api/reference/{session_id}/{slide_idx}")
async def get_reference_image(session_id: str, slide_idx: int):
    """Get the Gemini-generated reference image for a slide."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    ref_path = session.get("reference_images", {}).get(slide_idx)
    if not ref_path or not Path(ref_path).exists():
        raise HTTPException(404, "No reference image for this slide")

    return FileResponse(ref_path, media_type="image/png")


# ── AI Redesign ─────────────────────────────────────────────────────────────

@app.post("/api/redesign/{session_id}/{slide_idx}")
async def redesign(
    session_id: str,
    slide_idx: int,
    instruction: str = Form("Rearrange elements into a completely new layout. Use cards, columns, or a sidebar. Keep the same colors and fonts but make the spatial arrangement totally different."),
    palette: str = Form("modern-dark"),
    iterations: int = Form(2),
    mode: str = Form("restyle"),
):
    """Run Gemini AI redesign on a slide (2-call pipeline)."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    pres: Presentation = session["presentation"]
    if slide_idx < 0 or slide_idx >= len(pres.slides):
        raise HTTPException(404, f"Slide {slide_idx} not found")

    slide = pres.slides[slide_idx]

    # Get screenshot for Gemini: use the PDF screenshot (stored as background image)
    # or fall back to rendering via HTML
    png_path = Path(session["dir"]) / f"slide_{slide_idx}_original.png"
    if not png_path.exists():
        bg_src = slide.background.image_src if slide.background else None
        if bg_src and bg_src.startswith("data:image"):
            # Extract the PDF screenshot from background
            import base64 as b64mod
            _, b64_data = bg_src.split(",", 1)
            png_path.write_bytes(b64mod.b64decode(b64_data))
        else:
            try:
                render_slide_to_png(slide, str(png_path))
            except Exception as e:
                raise HTTPException(500, f"Failed to render original: {e}")

    # Call Gemini (2-call pipeline)
    try:
        new_slide, reference_image_path = redesign_slide(
            slide=slide,
            screenshot_path=str(png_path),
            instruction=instruction,
            palette=palette,
            max_iterations=iterations,
            mode=mode,
            presentation=pres,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Gemini redesign failed: {e}")

    # Store redesigned version
    session["redesigned"][slide_idx] = new_slide

    # Store reference image path
    if reference_image_path:
        session.setdefault("reference_images", {})[slide_idx] = reference_image_path

    # Render the redesigned version
    redesigned_png = Path(session["dir"]) / f"slide_{slide_idx}_redesigned.png"
    redesigned_png.unlink(missing_ok=True)  # Invalidate old render
    try:
        render_slide_to_png(new_slide, str(redesigned_png))
    except Exception as e:
        print(f"Warning: failed to render redesigned slide: {e}")

    # Prepare response
    response_data = {
        "slide_idx": slide_idx,
        "slide": _strip_base64_from_slide(new_slide.model_dump()),
        "has_reference_image": reference_image_path is not None,
    }

    return response_data


# ── Schema CRUD ─────────────────────────────────────────────────────────────

@app.get("/api/schema/{session_id}/{slide_idx}")
async def get_slide_schema(session_id: str, slide_idx: int, version: str = "original"):
    """Get the JSON schema for a slide (base64 images stripped, use /api/image/ to fetch them)."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    pres: Presentation = session["presentation"]
    if slide_idx < 0 or slide_idx >= len(pres.slides):
        raise HTTPException(404, f"Slide {slide_idx} not found")

    slide = _get_slide_for_version(session, slide_idx, version)
    data = slide.model_dump()
    _strip_base64_from_slide(data)
    return data


@app.put("/api/schema/{session_id}/{slide_idx}")
async def update_slide_schema(session_id: str, slide_idx: int, slide_data: dict):
    """Update a slide schema (from the editor)."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    try:
        slide = Slide.model_validate(slide_data)
    except Exception as e:
        raise HTTPException(400, f"Invalid slide schema: {e}")

    session["redesigned"][slide_idx] = slide

    # Invalidate cached renders (both versions)
    for version in ("original", "redesigned"):
        png = Path(session["dir"]) / f"slide_{slide_idx}_{version}.png"
        png.unlink(missing_ok=True)

    return {"status": "ok", "slide_idx": slide_idx}


# ── Image Serving ───────────────────────────────────────────────────────────

def _strip_base64_from_slide(data: dict) -> dict:
    """Strip base64 image data from a slide dict, replacing with API URLs."""
    for el in data.get("elements", []):
        src = el.get("image_src") or ""
        if src and src.startswith("data:") and len(src) > 200:
            el["_has_image"] = True
            el["image_src"] = ""
    bg = data.get("background") or {}
    bg_src = bg.get("image_src") or ""
    if bg_src and bg_src.startswith("data:") and len(bg_src) > 200:
        bg["_has_image"] = True
        bg["image_src"] = ""
    return data


def _get_slide_for_version(session: dict, slide_idx: int, version: str) -> Slide:
    """Get the correct slide object for a given version."""
    pres: Presentation = session["presentation"]
    if version == "redesigned" and slide_idx in session["redesigned"]:
        return session["redesigned"][slide_idx]
    return pres.slides[slide_idx]


@app.get("/api/image/{session_id}/{slide_idx}/{element_id}")
async def get_element_image(session_id: str, slide_idx: int, element_id: str, version: str = "original"):
    """Serve an individual element's image as binary."""
    session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    pres: Presentation = session["presentation"]
    if slide_idx < 0 or slide_idx >= len(pres.slides):
        raise HTTPException(404, f"Slide {slide_idx} not found")

    slide = _get_slide_for_version(session, slide_idx, version)

    # Find the element
    for el in slide.elements:
        if el.id == element_id and el.image_src and el.image_src.startswith("data:"):
            # Parse data URI: data:image/png;base64,XXXXX
            header, b64_data = el.image_src.split(",", 1)
            # Extract mime type: data:image/png;base64 → image/png
            mime = header.split(":")[1].split(";")[0] if ":" in header else "image/png"
            img_bytes = base64.b64decode(b64_data)
            return Response(content=img_bytes, media_type=mime)

    raise HTTPException(404, f"Image element '{element_id}' not found in slide {slide_idx}")


# ── Health ──────────────────────────────────────────────────────────────────

@app.get("/api/health")
async def health():
    return {"status": "ok", "sessions": len(SESSIONS)}


# ── Serve frontend at root ──────────────────────────────────────────────────

@app.get("/")
async def root():
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return {"message": "Slide Redesigner API. Frontend not built yet."}
