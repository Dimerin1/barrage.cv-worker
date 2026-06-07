"""
Vision type contracts for form field detection via screenshot analysis.

Used by vision_engine.py to return structured results from CLIProxy vision calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class FormField:
    """Single form field detected by vision analysis."""

    field_type: str  # "text" | "email" | "tel" | "textarea" | "select" | "custom_dropdown" | "checkbox" | "radio" | "file" | "number" | "date"
    label: str  # Human-readable label from the form (e.g., "Imie i nazwisko")
    required: bool  # Whether the field appears mandatory (asterisk, "required" text)
    selector: str  # CSS selector to target the field (e.g., "input[name='firstName']", "#email")
    value_hint: str = ""  # What kind of data the field expects (e.g., "first name", "city", "years of experience")
    auto_check: bool = False  # True for RODO/GDPR consent checkboxes that should be auto-checked
    options: list[str] = field(default_factory=list)  # For select/radio: available option texts
    coordinates: tuple[int, int] | None = None  # Fallback: pixel coordinates (x, y) center of field
    group: str = ""  # Grouping hint (e.g., "personal", "experience", "education")
    dropdown_wrapper: str | None = None  # CSS selector for clickable wrapper (custom dropdowns)


@dataclass
class VisionResult:
    """Result of form field detection via vision API."""

    fields: list[FormField] = field(default_factory=list)
    page_title: str = ""
    form_count: int = 0
    confidence: float = 0.0  # 0.0-1.0 overall confidence
    raw_response: str = ""  # Raw JSON string from vision API for debugging
