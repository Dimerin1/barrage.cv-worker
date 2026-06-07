"""
Skill matcher — accurate matching of question labels to the user's skills inventory.

Architecture (3 layers, fastest first):
1. Flat lookup: pre-computed dict of every variant → years (O(1), microseconds)
2. rapidfuzz: token_set_ratio over lookup keys for typos/formatting (O(n), microseconds for n≤100)
3. AI fallback: called externally by form_engine when matcher returns None

The flat lookup is built from skills_json at profile-load time, NOT at query time.
Each skill name generates multiple entries:
  - Original lowercase: "react.js" → 5
  - Separator-normalized: "react js" → 5
  - Joined form: "reactjs" → 5
  - Initialism for 3+ word skills: "gcp" from "google cloud platform"
  - LLM-provided aliases: "react", "frontend development", etc.
"""

import re
import logging
from typing import Optional

try:
    from rapidfuzz import fuzz, process
except ImportError:
    fuzz = None
    process = None

logger = logging.getLogger("worker.skill_matcher")

# ─── Normalization ────────────────────────────────────

_SEP_RE = re.compile(r'[.\-_/(),:;]+')
_SPACE_RE = re.compile(r'\s+')
_BOILERPLATE = sorted([
    "how many years of experience do you have",
    "how many years of experience",
    "how many years of work experience",
    "years of experience do you have",
    "years of work experience",
    "how many years experience",
    "years of experience",
    "how many years of",
    "how many years",
    "how many year",
    "years experience",
    "do you have with",
    "do you have in",
    "do you have",
    "do you currently have",
    "please enter",
    "please provide",
    "please specify",
    "experience with",
    "experience in",
    "experience do",
], key=len, reverse=True)

# Small words to strip from extracted query
_STOPWORDS = frozenset([
    "with", "in", "using", "of", "the", "a", "an", "and", "or",
    "for", "to", "on", "at", "by", "is", "are", "your", "our",
    "this", "that", "it", "its", "my",
    "experience", "work", "professional", "total",
    "have", "do", "you", "many", "how", "years", "year",
])


def normalize_key(text: str) -> str:
    """
    Normalize a skill name or query into a canonical lowercase form.
    Replaces separators (. - _ / etc.) with spaces, collapses whitespace.

    'React.js'  → 'react js'
    'CI/CD'     → 'ci cd'
    'Node.js'   → 'node js'
    'Retell AI' → 'retell ai'
    """
    s = text.lower().strip()
    s = _SEP_RE.sub(' ', s)
    s = _SPACE_RE.sub(' ', s).strip()
    return s


def joined_form(text: str) -> str:
    """
    Generate the separator-stripped joined form.

    'React.js'  → 'reactjs'
    'CI/CD'     → 'cicd'
    'Node.js'   → 'nodejs'
    'Retell AI' → 'retellai'
    """
    return re.sub(r'[\s.\-_/(),:;]+', '', text.lower()).strip()


def initialism(text: str) -> Optional[str]:
    """
    Generate initialism for multi-word skills (3+ words).

    'Google Cloud Platform' → 'gcp'
    'Customer Relationship Management' → 'crm'
    'Electronic Medical Records' → 'emr'
    """
    words = normalize_key(text).split()
    if len(words) >= 3:
        abbr = ''.join(w[0] for w in words if w not in _STOPWORDS and len(w) >= 2)
        if len(abbr) >= 2:
            return abbr
    return None


def extract_skill_query(label: str) -> str:
    """
    Strip boilerplate from a LinkedIn question label to extract the core skill name.

    'How many years of experience do you have with React?' → 'react'
    'How many years of Python experience do you have?'     → 'python'
    """
    q = label.lower().strip()
    q = q.rstrip('?').strip()
    for bp in _BOILERPLATE:
        q = q.replace(bp, ' ')
    tokens = [t for t in q.split() if t not in _STOPWORDS and len(t) >= 2]
    return ' '.join(tokens).strip()


# ─── Lookup Builder ───────────────────────────────────

def build_lookup(skills_json: dict) -> dict[str, int]:
    """
    Build flat lookup dict from skills_json.
    Each skill generates multiple keys, all mapping to the same years value.
    On collision: keep the higher years (generous to user).
    """
    lookup: dict[str, int] = {}

    for skill_name, info in skills_json.items():
        if isinstance(info, dict):
            years = int(info.get("years", 0))
        elif isinstance(info, (int, float)):
            years = int(info)
        else:
            continue

        if years <= 0:
            continue

        def _add(key: str):
            if key and len(key) >= 2:
                lookup[key] = max(lookup.get(key, 0), years)

        # 1. Normalized form: "react js", "ci cd", "retell ai"
        _add(normalize_key(skill_name))

        # 2. Joined form: "reactjs", "cicd", "retellai"
        _add(joined_form(skill_name))

        # 3. Initialism for 3+ word skills: "gcp", "crm"
        init = initialism(skill_name)
        if init:
            _add(init)

        # 4. LLM-provided aliases
        aliases = info.get("aliases", []) if isinstance(info, dict) else []
        for alias in aliases:
            if not alias or not isinstance(alias, str):
                continue
            _add(normalize_key(alias))
            jf = joined_form(alias)
            if jf != normalize_key(alias):
                _add(jf)

    return lookup


# ─── Match Function ───────────────────────────────────

def match_skill(query_label: str, skills_json: dict) -> Optional[int]:
    """
    Match a question label against the skills inventory.

    Returns:
        Integer years if matched, or None if no match found.
        None signals to form_engine that AI fallback should be tried.
    """
    if not skills_json or not isinstance(skills_json, dict):
        return None

    query = extract_skill_query(query_label)
    if not query or len(query) < 2:
        return None

    lookup = build_lookup(skills_json)
    if not lookup:
        return None

    # ── Layer 1: Exact flat lookup ────────────────────
    if query in lookup:
        logger.info(f"Skill match (exact): '{query_label[:60]}' → '{query}' → {lookup[query]}y")
        return lookup[query]

    q_joined = joined_form(query)
    if q_joined and q_joined != query and q_joined in lookup:
        logger.info(f"Skill match (joined): '{query_label[:60]}' → '{q_joined}' → {lookup[q_joined]}y")
        return lookup[q_joined]

    # ── Layer 2: rapidfuzz similarity ─────────────────
    if fuzz is not None and process is not None:
        keys = list(lookup.keys())
        result = process.extractOne(
            query,
            keys,
            scorer=fuzz.token_set_ratio,
            score_cutoff=85,
        )
        if result:
            matched_key, score, _ = result
            years = lookup[matched_key]
            logger.info(
                f"Skill match (fuzzy {score:.0f}%): '{query_label[:60]}' "
                f"→ '{query}' ~ '{matched_key}' → {years}y"
            )
            return years

    # ── No match → let caller decide (AI fallback) ────
    logger.info(f"Skill MISS: '{query_label[:60]}' → '{query}' → no match")
    return None
