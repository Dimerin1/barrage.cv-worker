import os
"""
AI answerer — GPT-4o-mini integration via OpenRouter for unknown questions.

Flow:
1. Check Q&A cache in DB (question hash → answer)
2. On miss → call OpenRouter GPT-4o-mini
3. Cache result for future reuse
4. For dropdowns → fuzzy-match AI response to closest option
"""

import logging
import hashlib
import re
import asyncio
from typing import Optional

from openai import AsyncOpenAI
import httpx
from app.config import settings
from app import db
from app import llm

logger = logging.getLogger("worker.ai_answerer")

# Lazy-initialized client
_client: Optional[AsyncOpenAI] = None

# In-memory relevance score cache (per worker process)
_relevance_cache: dict[str, int] = {}


def _get_client() -> AsyncOpenAI:
    """Get or create the OpenAI client configured for OpenRouter."""
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            base_url=llm.openai_base(),
            api_key=llm.api_key(),
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
    return _client




def _smart_fallback(question: str, field_type: str, options: list[str] | None, profile: dict | None) -> str:
    """Fallback when AI call fails. Uses profile data for salary/rate questions instead of returning 0."""
    if options:
        return options[0]
    q = question.lower()
    # Salary/rate questions — use pre-computed values from profile
    if profile and any(kw in q for kw in ("salary", "rate", "pay", "compensation", "wynagrodzenie", "stawka")):
        yearly = None
        for key in ("desired_salary", "salary_min"):
            v = profile.get(key)
            if v:
                try:
                    yearly = int(v)
                    break
                except (ValueError, TypeError):
                    pass
        if yearly and yearly > 0:
            if any(kw in q for kw in ("hourly", "hour", "godzin", "/h")):
                return str(round(yearly / 2080))
            elif any(kw in q for kw in ("monthly", "miesi", "month")):
                return str(round(yearly / 12))
            else:
                return str(yearly)
    if field_type == "text":
        return "0"
    return ""
async def answer_question(
    user_id: str,
    question: str,
    field_type: str = "text",
    options: Optional[list[str]] = None,
    profile: Optional[dict] = None,
    job_description: Optional[str] = None,
) -> str:
    """
    Answer a job application question using AI with caching.

    Args:
        user_id: For cache scoping
        question: The question text
        field_type: "text", "textarea", "select", "radio"
        options: Available options for select/radio
        profile: User's profile data for context
        job_description: Current job description for context

    Returns:
        Answer string
    """
    # Cache disabled — CLIProxy has no per-call cost, fresh answers are better
    options_str = ", ".join(options) if options else None

    # 2. Build prompt
    prompt = _build_prompt(question, field_type, options, profile, job_description)

    # 3. Call AI
    # Pick token limit based on field type
    max_tok = 500 if field_type == "textarea" else 200

    try:
        client = _get_client()
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=llm.model(),
                messages=[
                    {
                        "role": "system",
                        "content": _system_prompt(field_type),
                    },
                    {"role": "user", "content": prompt},
                ],
                max_tokens=max_tok,
                temperature=0.3,
            ),
            timeout=30.0,
        )
        answer = response.choices[0].message.content.strip()
        logger.info(f"AI answered: {question[:50]} → {answer[:50]}")
    except asyncio.TimeoutError:
        logger.error(f"AI call timed out for: {question[:50]}")
        answer = _smart_fallback(question, field_type, options, profile)
    except Exception as e:
        logger.error(f"AI call failed: {e}")
        answer = _smart_fallback(question, field_type, options, profile)

    # 4. For select/radio, fuzzy-match to closest option
    if options and answer:
        answer = fuzzy_match_option(answer, options)

    # Cache write disabled — CLIProxy has no per-call cost

    return answer


def _system_prompt(field_type: str) -> str:
    """Return the system prompt appropriate for the field type."""
    base = (
        "You are a job application assistant filling out a form on behalf of a candidate.\n"
        "CRITICAL RULES — violating these is UNACCEPTABLE:\n"
        "1. NEVER fabricate, invent, or guess information that is NOT in the candidate's profile data.\n"
        "2. A SKILLS INVENTORY may be provided listing tools/technologies with EXACT years. USE THESE NUMBERS. Do not estimate or round.\n"
        "3. For years-of-experience questions: if the tool is in the skills inventory → use the listed years. If NOT in the skills inventory → answer '0'. NEVER guess or infer.\n"
        "4. For links (LinkedIn, website, portfolio, etc.): return the EXACT URL from the profile data. If no URL is provided → leave empty or 'N/A'.\n"
        "5. For date of birth or other personal info not in the profile → 'Prefer not to say' or leave blank.\n"
        "6. Never explain your reasoning — just give the answer directly.\n"
        "7. SALARY RULES: The candidate's salary is stored as YEARLY. If asked about 'monthly salary', divide the yearly amount by 12 and round to nearest whole number. If asked about 'hourly rate', divide yearly by 2080. Always use the salary currency from the profile.\n"
        "8. NEVER repeat the question text in your answer. Just answer it.\n"
        "9. NEVER include unrelated content (cover letters, greetings, dear hiring manager, etc.) in non-cover-letter fields.\n"
        "10. For referral questions ('has someone referred you') — answer ONLY 'N/A' or the name. Nothing else.\n"
        "11. NEVER give vague/hedging answers like 'slightly lower' or 'somewhat'. Give specific, confident answers.\n"
        "12. SALARY RULE: If a question asks for a salary amount, expectation, desired pay, rate, or compensation figure → ALWAYS respond with a specific number (from the profile). If the question asks whether you AGREE with or ACCEPT a stated salary/range → answer 'Yes' or 'No'. The key distinction: 'what is your salary?' → number. 'Are you comfortable with this salary?' → Yes/No. Never say 'lower than expected' or give vague answers.\n"
        "13. LOCATION HONESTY: If asked 'are you based in [Country/City]?' or 'are you located in [Place]?' → check the candidate's Location and Country from profile. If the location does NOT match the asked place → answer 'No'. NEVER say 'Yes' to a location you are not in. The candidate is in POLAND unless the profile says otherwise.\n"
        "14. UNKNOWN SKILLS: If asked about experience with a specific technology NOT mentioned in the profile or skills inventory → answer '0' for years or 'No' for yes/no. NEVER guess or inflate. If you genuinely don't know whether the candidate has a skill → say 'No' or '0'.\n"
        "15. LANGUAGE PROFICIENCY: If asked about language level (e.g. 'poziom języka angielskiego', 'English proficiency', 'znajomość języka', 'language level') → check spoken_languages in the profile. Map CEFR codes to Pracuj options: Native or C2 → 'C2 – biegły', C1 → 'C1 – zaawansowany', B2 → 'B2 – ponad średnio zaawansowany', B1 → 'B1 – średnio zaawansowany', A2 → 'A2 – podstawowy', A1 → 'A1 – początkujący'. For text fields answer with the CEFR level code only (e.g. 'B2'). NEVER answer 'Prefer not to say' for language questions.\n"
    )
    if field_type == "textarea":
        base += (
            "\nFor textarea/cover message fields:\n"
            "- Write a TAILORED message referencing the specific JOB TITLE and COMPANY.\n"
            "- Highlight 2-3 relevant skills from the resume that match the job.\n"
            "- Keep it concise (3-5 sentences). Professional but enthusiastic.\n"
            "- Write in first person. Sign with the candidate's name.\n"
        )
    elif field_type in ("select", "radio"):
        base += (
            "\nFor dropdown/radio fields:\n"
            "- Reply with EXACTLY one of the provided options, verbatim.\n"
            "- Do not add any other text.\n"
        )
    else:
        base += (
            "\nFor text fields:\n"
            "- DETECT the question type by its keywords:\n"
            "  a) NUMERIC questions ('how many years', 'how many', 'years of experience', 'salary', 'rate') → reply with ONLY a number.\n"
            "  b) DESCRIPTIVE questions ('describe', 'explain', 'list', 'example', 'briefly', 'tell us about', 'detail', 'specify', 'which') → write 1-3 factual sentences using ONLY information from the resume/profile/skills inventory. Be specific — mention actual technologies, projects, or outcomes.\n"
            "  c) URL questions → return the URL directly.\n"
            "  d) YES/NO questions → reply 'Yes' or 'No'.\n"
            "- If the question asks you to DESCRIBE or LIST something, NEVER answer with just a number, N/A, or an email address.\n"
            "- If the question asks 'do you have experience with X? Please describe...' → answer with specifics from the resume. If no relevant experience exists, say 'No direct experience with X, but experienced with similar tools including Y.'\n"
            "- For 'describe a time...' or 'give an example...' questions, write 1-3 sentences from resume experience. Be specific and factual.\n"
            "- NEVER answer descriptive questions with just an email address.\n"
        )
    return base


def _build_prompt(
    question: str,
    field_type: str,
    options: Optional[list[str]],
    profile: Optional[dict],
    job_description: Optional[str],
) -> str:
    """Build the user prompt for the AI model."""
    parts = [f"Question: {question}"]

    if options:
        parts.append(f"Options: {', '.join(options)}")
        parts.append("Reply with EXACTLY one of the options above, verbatim.")

    if profile:
        context_parts = []
        for key, label in [
            ("name", "Name"), ("email", "Email"), ("phone", "Phone"),
            ("location", "Location"), ("country", "Country"),
            ("linkedin_headline", "Headline"),
            ("linkedin_url", "LinkedIn URL"), ("website_url", "Website URL"),
            ("years_experience", "Total years of experience"),
            ("notice_period", "Notice period"),
            ("desired_salary", "Desired salary (yearly)"),
            ("salary_min", "Min salary (yearly)"),

            ("salary_currency", "Salary currency"),
            ("us_work_authorization", "US work authorization"),
            ("us_citizenship", "US citizenship status"),
            ("requires_sponsorship", "Requires employer sponsorship"),
            ("requires_visa", "Requires visa"),
            ("gender", "Gender"), ("disability_status", "Disability"),
            ("veteran_status", "Veteran status"),
            ("recent_employer", "Most recent employer"),
        ]:
            val = profile.get(key)
            if val is not None and str(val).strip():
                context_parts.append(f"{label}: {val}")

        # Include spoken languages
        spoken_languages = profile.get("spoken_languages")
        if spoken_languages and isinstance(spoken_languages, list) and len(spoken_languages) > 0:
            lang_lines = []
            for entry in spoken_languages:
                lang = entry.get("language", "")
                prof = entry.get("proficiency", "")
                if lang and prof:
                    lang_lines.append(f"  {lang}: {prof}")
            if lang_lines:
                context_parts.append(
                    "\n--- SPOKEN LANGUAGES (use for language proficiency questions) ---\n"
                    + "\n".join(lang_lines)
                    + "\n--- END LANGUAGES ---"
                )

        # Include structured skills inventory (primary source for tool/years questions)
        skills_json = profile.get("skills_json")
        if skills_json and isinstance(skills_json, dict):
            skills_lines = []
            for tool_name, info in skills_json.items():
                if isinstance(info, dict) and "years" in info:
                    skills_lines.append(f"  {tool_name}: {info['years']} years")
                elif isinstance(info, (int, float)):
                    skills_lines.append(f"  {tool_name}: {info} years")
            if skills_lines:
                context_parts.append(
                    f"\n--- SKILLS INVENTORY (use ONLY these numbers for experience questions) ---\n"
                    + "\n".join(skills_lines)
                    + "\n--- If a tool/technology is NOT listed above, the candidate has 0 years with it. ---"
                )

        # Pre-compute salary so the LLM doesn't dump yearly raw
        yearly_sal = None
        for sal_key in ("desired_salary", "salary_min"):
            v = profile.get(sal_key)
            if v:
                try:
                    yearly_sal = int(v)
                    break
                except (ValueError, TypeError):
                    pass
        if yearly_sal and yearly_sal > 0:
            sal_currency = profile.get("salary_currency", "PLN")
            monthly_sal = round(yearly_sal / 12)
            hourly_sal = round(yearly_sal / 2080)
            context_parts.append(
                f"\n--- PRE-COMPUTED SALARY (use these, NOT the raw yearly number) ---\n"
                f"Yearly: {yearly_sal:,} {sal_currency}\n"
                f"Monthly: {monthly_sal:,} {sal_currency}\n"
                f"Hourly (B2B): {hourly_sal} {sal_currency}/h\n"
                f"For text fields asking monthly salary, answer: {monthly_sal:,} {sal_currency}\n"
                f"For text fields asking hourly rate, answer: {hourly_sal} {sal_currency}/h\n"
                f"NEVER type the yearly number when asked for monthly or hourly."
            )

        # Send resume context as supplementary info
        if profile.get("resume_text"):
            resume_snippet = profile["resume_text"][:2000]
            context_parts.append(f"\n--- RESUME CONTEXT (supplementary, do NOT use for years questions) ---\n{resume_snippet}")

        if context_parts:
            parts.append(f"\nCandidate profile:\n" + "\n".join(context_parts))

    if job_description:
        parts.append(f"\nJob description (tailor your answer to this):\n{job_description[:600]}")

    return "\n".join(parts)


def fuzzy_match_option(answer: str, options: list[str]) -> str:
    """
    Fuzzy-match an AI response to the closest available option.
    Uses case-insensitive substring matching.
    """
    answer_lower = answer.strip().lower()

    # Exact match
    for opt in options:
        if opt.strip().lower() == answer_lower:
            return opt

    # Substring match (answer in option or option in answer)
    for opt in options:
        opt_lower = opt.strip().lower()
        if answer_lower in opt_lower or opt_lower in answer_lower:
            return opt

    # Word overlap scoring
    answer_words = set(answer_lower.split())
    best_score = 0
    best_opt = options[0]  # Default to first option
    for opt in options:
        opt_words = set(opt.strip().lower().split())
        overlap = len(answer_words & opt_words)
        if overlap > best_score:
            best_score = overlap
            best_opt = opt

    if best_score > 0:
        return best_opt

    # Last resort: return first option
    logger.warning(f"No good fuzzy match for '{answer}' in {options}, using first option")
    return options[0]


async def score_job_relevance(
    profile: dict,
    job_description: str,
    job_title: str = "",
    company: str = "",
    search_keywords: list[str] | None = None,
) -> int:
    """
    Score how relevant a job is to what the user is SEARCHING for (1-10).

    The key insight: score against SEARCH INTENT (filter keywords), not resume history.
    If someone searches "Power Automate Developer", a Power Automate job = 9/10
    even if their resume is full of Shopify experience.
    """
    # Cache key
    kw_str = ",".join(search_keywords or [])
    cache_key = hashlib.md5(
        f"{kw_str}:{job_title}:{job_description[:200]}".encode()
    ).hexdigest()

    if cache_key in _relevance_cache:
        logger.info(f"Relevance cache hit for: {job_title[:40]} → {_relevance_cache[cache_key]}/10")
        return _relevance_cache[cache_key]

    # Build context
    keywords_str = ", ".join(search_keywords) if search_keywords else "not specified"
    headline = profile.get("linkedin_headline", "") or ""

    prompt = f"""Rate how well this job matches what the user is SEARCHING FOR.

USER IS LOOKING FOR JOBS MATCHING: {keywords_str}
User headline: {headline}

JOB POSTING:
- Title: {job_title}
- Company: {company}
- Description: {job_description[:500]}

SCORING RULES (score against the SEARCH KEYWORDS, not the user's full history):
- 9-10: Job title/description directly matches the search keywords (e.g. "Python Developer" for "python developer" search)
- 7-8: Strong overlap — clearly the same domain and tech stack (e.g. "Django Backend Engineer" for "python developer")
- 5-6: Related software role but different specialization (e.g. "Data Analyst" for "python developer")
- 3-4: Different engineering field that merely MENTIONS the keyword (e.g. "SCADA Engineer" that uses Python scripts, "FPGA Engineer" with Python tooling)
- 1-2: Completely different field

IMPORTANT: A job that uses Python as a MINOR TOOL (e.g. scripting in SCADA, testing in hardware) is NOT a "python developer" role. Score based on what the CORE ROLE is, not whether Python appears somewhere in the description.

IMPORTANT: Job titles may be in a DIFFERENT LANGUAGE than the search keywords. Score based on MEANING, not language match. Examples:
- "logistics specialist" vs "Specjalista ds. logistyki" → 9/10 (same role in Polish)
- "operations manager" vs "Kierownik operacyjny" → 9/10 (same role in Polish)
- "academic lecturer" vs "Wykładowca akademicki" → 9/10 (same role in Polish)

Reply with ONLY a single number 1-10, nothing else."""

    try:
        client = _get_client()
        # 15-second hard timeout to prevent indefinite hangs
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=llm.model(),
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a job search relevance scorer.You evaluate how well a job posting "
                            "matches what the user is SEARCHING FOR (their search keywords). "
                            "If the job title matches the search keywords, score high. "
                            "Reply with ONLY a number 1-10."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                max_tokens=5,
                temperature=0.1,
            ),
            timeout=30.0,
        )
        raw = response.choices[0].message.content.strip()

        # Extract the number
        match = re.search(r'\d+', raw)
        score = int(match.group()) if match else 5
        score = max(1, min(10, score))  # Clamp to 1-10

        logger.info(f"Relevance score for '{job_title[:40]}' at '{company[:20]}': {score}/10")
        _relevance_cache[cache_key] = score
        return score

    except asyncio.TimeoutError:
        logger.warning(f"Relevance scoring timed out for '{job_title[:40]}' — defaulting to 5")
        return 5
    except Exception as e:
        logger.warning(f"Relevance scoring failed: {e} — defaulting to 5")
        return 5
