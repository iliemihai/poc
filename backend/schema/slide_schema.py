"""Pydantic models for the unified slide schema."""

from __future__ import annotations
from pydantic import BaseModel, Field
from enum import Enum
from typing import Optional


class ElementType(str, Enum):
    TEXT = "text"
    SHAPE = "shape"
    IMAGE = "image"
    LINE = "line"
    GROUP = "group"


class ElementRole(str, Enum):
    TITLE = "title"
    SUBTITLE = "subtitle"
    BODY = "body"
    AUTHOR = "author"
    DATE = "date"
    PAGE_NUMBER = "page_number"
    FOREGROUND_DECORATION = "foreground_decoration"
    BACKGROUND_DECORATION = "background_decoration"
    BULLET = "bullet"
    ICON = "icon"
    LOGO = "logo"
    UNKNOWN = "unknown"


class SlideCategory(str, Enum):
    COVER = "cover"
    AGENDA = "agenda"
    CONTENT = "content"
    CHAPTER = "chapter"
    UNSUPPORTED = "unsupported"


class TextStyle(BaseModel):
    font_family: Optional[str] = "Inter"
    font_size: float = 24
    font_weight: int = 400  # 100-900
    italic: bool = False
    color: str = "#000000"
    text_align: str = "left"
    line_height: float = 1.2
    letter_spacing: float = 0
    text_decoration: Optional[str] = None  # underline, strikethrough


class ShapeStyle(BaseModel):
    fill: Optional[str] = None
    stroke: Optional[str] = None
    stroke_width: float = 0
    opacity: float = 1.0
    corner_radius: float = 0
    shadow: Optional[str] = None  # CSS-like: "2px 4px 8px rgba(0,0,0,0.2)"


class TextRun(BaseModel):
    """A run of text with uniform styling."""
    text: str
    style: TextStyle = Field(default_factory=TextStyle)


class SlideElement(BaseModel):
    id: str
    type: ElementType
    role: ElementRole = ElementRole.UNKNOWN
    x: float
    y: float
    width: float
    height: float
    rotation: float = 0
    z_index: int = 0

    # Text-specific
    text_runs: Optional[list[TextRun]] = None

    # Shape-specific
    shape_type: Optional[str] = None  # rect, ellipse, polygon, path
    shape_style: Optional[ShapeStyle] = None

    # Image-specific
    image_src: Optional[str] = None  # base64 data URI or file path
    image_alt: Optional[str] = None

    # Line-specific
    x2: Optional[float] = None
    y2: Optional[float] = None
    line_color: Optional[str] = None
    line_width: Optional[float] = None

    # Group-specific
    children: Optional[list[SlideElement]] = None

    @property
    def plain_text(self) -> str:
        if self.text_runs:
            return "".join(r.text for r in self.text_runs)
        return ""


class SlideBackground(BaseModel):
    type: str = "solid"  # solid, gradient, image
    color: Optional[str] = "#FFFFFF"
    gradient: Optional[str] = None  # CSS gradient string
    image_src: Optional[str] = None


class Slide(BaseModel):
    index: int = 0
    width: float = 1920
    height: float = 1080
    background: SlideBackground = Field(default_factory=SlideBackground)
    elements: list[SlideElement] = Field(default_factory=list)
    category: Optional[SlideCategory] = None
    notes: Optional[str] = None


class Presentation(BaseModel):
    """Root model for a parsed presentation."""
    source_file: str = ""
    slide_width: float = 1920
    slide_height: float = 1080
    slides: list[Slide] = Field(default_factory=list)
