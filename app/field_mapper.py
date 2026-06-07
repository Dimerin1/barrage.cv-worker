"""
Field-to-profile mapper: maps vision-detected FormFields to user profile values.

Uses value_hint as the PRIMARY mapping signal (per D-07). Falls back to label
matching when value_hint is empty or ambiguous. Unmapped required fields are
logged as warnings for Phase 5 AI answering (per D-08).
"""

from __future__ import annotations

import logging
import re

from app.vision_types import FormField

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# PRIMARY signal: value_hint keywords -> user_profile keys (D-07)
# ---------------------------------------------------------------------------

VALUE_HINT_MAP: dict[str, list[str]] = {
    "first_name": ["first name", "given name", "imie"],
    "last_name": ["last name", "surname", "family name", "nazwisko"],
    "full_name": ["full name", "name and surname", "imie i nazwisko"],
    "email": ["email", "email address", "e-mail", "mail"],
    "phone": ["phone", "phone number", "telephone", "mobile", "tel"],
    "city": ["city", "location", "town", "miejsce", "lokalizacja"],
    "linkedin": ["linkedin", "linkedin url", "linkedin profile"],
    "salary": [
        "salary",
        "salary expectation",
        "expected salary",
        "compensation",
        "wynagrodzenie",
    ],
    "experience_years": [
        "years of experience",
        "experience",
        "work experience",
        "doswiadczenie",
    ],
    "education": ["education", "education level", "degree", "wyksztalcenie"],
    "start_date": [
        "availability",
        "start date",
        "available from",
        "notice period",
        "dostepnosc",
    ],
    "english_level": [
        "language skills",
        "english level",
        "english proficiency",
        "znajomosc jezyka",
    ],
    "relocation": [
        "relocation willingness",
        "relocation",
        "considering relocation",
    ],
}

# ---------------------------------------------------------------------------
# FALLBACK signal: Polish/English label patterns -> user_profile keys
# ---------------------------------------------------------------------------

FIELD_LABEL_MAP: dict[str, list[str]] = {
    "first_name": ["imię", "imie", "first name", "name"],
    "last_name": ["nazwisko", "last name", "surname"],
    "full_name": [
        "imię i nazwisko",
        "imie i nazwisko",
        "full name",
        "name and surname",
    ],
    "email": ["e-mail", "email", "adres e-mail", "adres email", "mail"],
    "phone": [
        "telefon",
        "numer telefonu",
        "phone",
        "tel",
        "nr telefonu",
        "mobile",
    ],
    "city": ["miasto", "city", "lokalizacja", "location", "miejscowość"],
    "linkedin": ["linkedin", "profil linkedin", "linkedin url", "linkedin profile"],
    "salary": [
        "oczekiwania finansowe",
        "wynagrodzenie",
        "salary",
        "expected salary",
        "oczekiwane wynagrodzenie",
    ],
    "experience_years": [
        "doświadczenie",
        "lata doświadczenia",
        "experience",
        "years of experience",
        "staż",
    ],
    "education": ["wykształcenie", "education", "poziom wykształcenia"],
    "start_date": [
        "dostępność",
        "data rozpoczęcia",
        "availability",
        "start date",
        "kiedy możesz rozpocząć",
    ],
    "english_level": [
        "znajomość języka angielskiego",
        "english language skills",
        "english level",
        "poziom angielskiego",
    ],
    "relocation": [
        "relokacja",
        "relokację",
        "rozważasz relokację",
        "considering relocation",
        "relocation",
    ],
}


def _match_against_map(
    text: str, mapping: dict[str, list[str]]
) -> str | None:
    """Return the profile key if *text* matches any pattern in *mapping*."""
    normalized = text.lower().strip()
    if not normalized:
        return None
    for profile_key, patterns in mapping.items():
        for pattern in patterns:
            if pattern in normalized:
                return profile_key
    return None


def _resolve_value(profile_key: str, user_profile: dict) -> str | None:
    """Look up profile_key in user_profile, handling aliases for DB column names."""
    # DB columns don't always match mapper keys — try aliases
    _ALIASES = {
        "first_name": ["first_name", "name"],  # users.name = full name
        "last_name": ["last_name"],
        "full_name": [],  # special handling below
        "email": ["email"],
        "phone": ["phone"],
        "city": ["city", "location"],  # profiles.location = city
        "linkedin": ["linkedin", "linkedin_url"],
        "salary": ["salary", "salary_min", "desired_salary"],
        "experience_years": ["experience_years", "years_experience"],
        "education": ["education"],
        "start_date": ["start_date", "notice_period"],
        "english_level": ["english_level"],
        "relocation": [],  # Let AI pick from options based on context
    }

    if profile_key == "full_name":
        # Try dedicated name field first (users.name)
        name = user_profile.get("name")
        if name:
            return name
        first = user_profile.get("first_name", "")
        last = user_profile.get("last_name", "")
        if first or last:
            return f"{first} {last}".strip()
        return None

    if profile_key == "first_name":
        # Split from users.name if no first_name field
        if user_profile.get("first_name"):
            return user_profile["first_name"]
        name = user_profile.get("name", "")
        return name.split()[0] if name else None

    if profile_key == "last_name":
        if user_profile.get("last_name"):
            return user_profile["last_name"]
        name = user_profile.get("name", "")
        parts = name.split()
        return " ".join(parts[1:]) if len(parts) > 1 else None

    for alias in _ALIASES.get(profile_key, [profile_key]):
        val = user_profile.get(alias)
        if val is not None and str(val).strip():
            return str(val)
    return None


def map_fields_to_profile(
    fields: list[FormField], user_profile: dict
) -> list[tuple[FormField, str | None]]:
    """Map detected form fields to user profile values.

    Strategy (per D-07):
      1. PRIMARY — match field.value_hint against VALUE_HINT_MAP
      2. FALLBACK — match field.label against FIELD_LABEL_MAP
      3. Skip auto_check fields (RODO/GDPR checkboxes handled by filler, D-06)
      4. Unmapped required fields are logged as warnings (Phase 5 AI, D-08)

    Returns list of (FormField, value_or_None) tuples.
    """
    results: list[tuple[FormField, str | None]] = []

    for f in fields:
        # Skip consent checkboxes — handled separately by the filler (D-06)
        if f.auto_check:
            logger.debug("Skipping auto_check field: %s", f.label)
            continue

        value: str | None = None

        # PRIMARY: value_hint matching
        profile_key = _match_against_map(f.value_hint, VALUE_HINT_MAP)

        # FALLBACK: label matching
        if profile_key is None:
            profile_key = _match_against_map(f.label, FIELD_LABEL_MAP)

        if profile_key is not None:
            value = _resolve_value(profile_key, user_profile)

        if value is None and f.required:
            logger.warning(
                "Unmapped required field: label=%r value_hint=%r type=%s selector=%s",
                f.label,
                f.value_hint,
                f.field_type,
                f.selector,
            )

        results.append((f, value))

    mapped_count = sum(1 for _, v in results if v is not None)
    logger.info(
        "Field mapping: %d/%d fields mapped (%d skipped auto_check)",
        mapped_count,
        len(results),
        sum(1 for f in fields if f.auto_check),
    )

    return results
