"""
Resume tailor — generates a customized resume PDF for each job application.

Flow (two-pass strategy):
1. Analyze JD → extract must-haves, nice-to-haves, key tech, soft skills
2. Tailor resume content using JD analysis as guide (GPT-4.1)
3. Generate PDF from premium HTML template
4. Return path to tailored PDF

Uses GPT-4.1 (full model, not mini) for highest quality rewriting.
This is a MAX-plan feature, so cost is justified (~$0.004/resume).

Anti-hallucination rules:
- NEVER invent education, skills, companies, or metrics
- Verify education against resume text post-generation
- Temperature 0.2 for factuality
"""

import os
import json
import hashlib
import logging
import asyncio
from typing import Optional
from pathlib import Path

from openai import AsyncOpenAI
import httpx
from jinja2 import Template
from app.config import settings
from app import llm

logger = logging.getLogger("worker.resume_tailor")

# Lazy-initialized client (shared with ai_answerer)
_client: Optional[AsyncOpenAI] = None

# Cache: hash → tailored PDF path (avoid re-tailoring for similar JDs)
_tailor_cache: dict[str, str] = {}

TEMPLATE_PATH = Path(__file__).parent.parent / "templates" / "resume_template.html"

# Model for resume tailoring — defaults to LLM_MODEL (configurable via env).
TAILOR_MODEL = llm.model()
ANALYSIS_MAX_TOKENS = 800
REWRITE_MAX_TOKENS = 5000
TEMPERATURE = 0.2
RESUME_CONTEXT_LIMIT = 8000
JD_CONTEXT_LIMIT = 3000


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            base_url=llm.openai_base(),
            api_key=llm.api_key(),
            timeout=httpx.Timeout(60.0, connect=10.0),
        )
    return _client


def _cache_key(resume_text: str, description: str) -> str:
    """Generate cache key from resume + JD to avoid re-tailoring similar jobs."""
    content = f"{resume_text[:500]}:{description[:300]}"
    return hashlib.md5(content.encode()).hexdigest()


async def tailor_for_job(
    resume_text: str,
    description: str,
    job_title: str,
    profile: dict,
    job_id: str,
    photo_path: Optional[str] = None,
) -> str:
    """
    Main entry point: tailor resume for a specific job and return PDF path.

    Args:
        resume_text: Full text of user's resume
        description: Job description text from LinkedIn
        job_title: Title of the job posting
        profile: User profile dict (name, email, phone, etc.)
        job_id: LinkedIn job ID (for unique filenames)
        photo_path: Optional path to user's profile photo

    Returns:
        Path to generated PDF file
    """
    # Check cache
    cache_key = _cache_key(resume_text, description)
    if cache_key in _tailor_cache and os.path.exists(_tailor_cache[cache_key]):
        logger.info(f"Resume tailor cache hit for: {job_title[:40]}")
        return _tailor_cache[cache_key]

    # Pass 1: Analyze the job description
    jd_analysis = await _analyze_jd(description, job_title)

    # Pass 2: Tailor resume content using JD analysis
    tailored = await _tailor_resume_content(
        resume_text, description, job_title, profile, jd_analysis
    )

    # Generate PDF
    output_path = f"/tmp/tailored_{job_id[:20]}_{cache_key[:8]}.pdf"
    await _generate_pdf(tailored, profile, output_path, photo_path)

    # Cache result
    _tailor_cache[cache_key] = output_path
    logger.info(f"Tailored resume generated: {output_path}")

    return output_path


async def _analyze_jd(description: str, job_title: str) -> dict:
    """
    Pass 1: Extract structured requirements from the job description.

    Returns:
    {
        "target_title": "...",
        "must_haves": ["requirement1", ...],
        "nice_to_haves": ["requirement1", ...],
        "key_technologies": ["tech1", ...],
        "soft_skills": ["skill1", ...],
        "industry_keywords": ["keyword1", ...]
    }
    """
    system_prompt = """You are a job description analyst. Extract the key requirements from job postings with precision.

You MUST respond with ONLY valid JSON, no markdown, no code fences."""

    user_prompt = f"""Analyze this job posting and extract structured requirements.

Job Title: {job_title}
Job Description:
{description[:JD_CONTEXT_LIMIT]}

Return JSON with this EXACT structure:
{{
  "target_title": "The exact job title to optimize the resume for",
  "must_haves": ["List of MUST-HAVE requirements — deal-breakers, required skills, minimum qualifications"],
  "nice_to_haves": ["List of NICE-TO-HAVE / preferred qualifications"],
  "key_technologies": ["Specific tools, languages, frameworks, platforms mentioned"],
  "soft_skills": ["Soft skills and competencies valued (leadership, communication, etc.)"],
  "industry_keywords": ["Important industry terms, certifications, methodologies mentioned"]
}}

Be precise. List actual requirements, not generic filler. If the JD is vague, extract what you can."""

    try:
        client = _get_client()
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=TAILOR_MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=ANALYSIS_MAX_TOKENS,
                temperature=TEMPERATURE,
                response_format={"type": "json_object"},
            ),
            timeout=30.0,
        )
        raw = response.choices[0].message.content.strip()
        analysis = json.loads(raw)

        logger.info(
            f"JD analysis: {len(analysis.get('must_haves', []))} must-haves, "
            f"{len(analysis.get('key_technologies', []))} technologies"
        )
        return analysis

    except Exception as e:
        logger.warning(f"JD analysis failed, using fallback: {e}")
        # Fallback: return minimal analysis so Pass 2 still works
        return {
            "target_title": job_title,
            "must_haves": [],
            "nice_to_haves": [],
            "key_technologies": [],
            "soft_skills": [],
            "industry_keywords": [],
        }


async def _tailor_resume_content(
    resume_text: str,
    description: str,
    job_title: str,
    profile: dict,
    jd_analysis: dict,
) -> dict:
    """
    Pass 2: Tailor resume content using JD analysis as a guide.

    Returns structured dict:
    {
        "summary": "Tailored professional summary...",
        "experience": [
            {"title": "...", "company": "...", "dates": "...", "bullets": ["..."]}
        ],
        "skills": {"Category": ["Skill1", "Skill2"]},
        "education": [
            {"degree": "...", "school": "...", "year": "..."}
        ]
    }
    """
    target_title = jd_analysis.get("target_title", job_title)
    must_haves = jd_analysis.get("must_haves", [])
    key_tech = jd_analysis.get("key_technologies", [])
    soft_skills = jd_analysis.get("soft_skills", [])
    industry_kw = jd_analysis.get("industry_keywords", [])

    system_prompt = f"""You are an elite resume writer. Your job is to REFRAME the candidate's real experience
through the lens of what THIS specific job needs — while NEVER fabricating anything.

=== ABSOLUTE RULES (violating ANY = automatic failure) ===
1. PRESERVE ALL METRICS EXACTLY: every dollar amount, percentage, count, and number from the
   original resume MUST appear verbatim in your output. "$10,000/mo" stays "$10,000/mo".
   "18 endpoints" stays "18 endpoints". "9 workflows" stays "9 workflows".
2. NEVER ADD SKILLS NOT IN THE RESUME. If the JD asks for "Java" but the candidate only knows
   "Python" — do NOT add Java anywhere. Only use technologies the candidate actually mentions.
3. NEVER INVENT AN INDUSTRY. Do not write "ready to bring X to the Y industry" — describe
   WHAT the candidate built, not what industry you think they should target.
4. NEVER INVENT degrees, schools, certifications, companies, job titles, or dates.
5. If the resume has no education section, return "education": [].
6. NEVER use filler phrases: "seamless integration", "high-velocity execution",
   "fostering a culture of", "impact-driven", "operational excellence".

BAD vs GOOD examples:
  BAD:  "enabling seamless integration and error reduction across distributed systems"
  GOOD: "Built Express.js REST API (18 endpoints) for lead management and campaign orchestration"

  BAD:  "fostering a culture of ownership and impact-driven execution"
  GOOD: "Led team of 30+ remote workers, managing recruitment and performance tracking"

  BAD:  "Ready to bring a builder mindset to AI-native infrastructure challenges in the mortgage industry"
  GOOD: "Built end-to-end AI sales pipeline processing live phone calls into personalized websites"

=== JD ANALYSIS (your guide) ===
Target Role: {target_title}
Must-Have Requirements: {json.dumps(must_haves)}
Key Technologies: {json.dumps(key_tech)}
Soft Skills Valued: {json.dumps(soft_skills)}
Industry Keywords: {json.dumps(industry_kw)}

=== STEP 0: MAP EXPERIENCE TO REQUIREMENTS ===
Before writing, mentally map each JD requirement to candidate experience:
- Direct match: candidate has the exact skill → use JD terminology
- Transferable match: candidate did something similar → reframe the bullet to highlight
  the transferable aspect WITHOUT adding skills the candidate doesn't have
- No match: skip it entirely, do NOT fabricate

=== REWRITING STRATEGY ===

PROFESSIONAL SUMMARY (3-4 lines):
- Describe WHAT the candidate built and achieved — not what industry they target
- Weave in TOP 3 must-have skills the candidate ACTUALLY demonstrates
- Use exact JD terminology where the candidate's experience genuinely matches
- End with a concrete value proposition, not buzzwords

EXPERIENCE — REFRAME EVERY BULLET:
- Include EVERY role from the resume. Never drop a role.
- Keep every bullet SPECIFIC: tool names, numbers, concrete outcomes
- Format: [Action Verb] + [What you did] + [With what tool/approach] + [Impact/Result]
- Lead each role's bullets with the most JD-relevant achievements
- 4-6 bullets for recent/most-relevant roles, 2-3 for older/less-relevant roles
- Use JD terminology naturally where truthfully applicable

SKILLS SECTION:
- 3-5 categories that mirror JD priorities
- Category names = JD priorities (e.g., "AI & LLM" not "Other")
- Only include skills that actually appear in the resume
- Must-have technologies listed FIRST in each category

KEY PROJECTS:
- Extract named projects/products from the resume (e.g., "WebStruct", "Barrage.cv")
- For each: name, 1-2 bullet descriptions, and the tech stack used
- Reorder projects by relevance to the JD
- If the resume has no distinct projects section, extract project names from experience bullets

LANGUAGES:
- Copy language proficiencies exactly from the resume
- If not mentioned, omit entirely

PAGE DENSITY:
- Aim for dense, full pages — sparse resumes lose credibility
- 2 pages is fine if content is substantive

You MUST respond with ONLY valid JSON, no markdown, no code fences."""

    user_prompt = f"""Tailor this candidate's resume for the {target_title} role.

=== CANDIDATE'S ACTUAL RESUME ===
{resume_text[:RESUME_CONTEXT_LIMIT]}

=== TARGET JOB DESCRIPTION (for context) ===
{description[:JD_CONTEXT_LIMIT]}

=== CANDIDATE CONTACT INFO (use as-is, do not modify) ===
Name: {profile.get("name", "Candidate")}
Email: {profile.get("email", "")}
Phone: {profile.get("phone", "")}
Location: {profile.get("location", "")}
LinkedIn: {profile.get("linkedin_url", "")}

Return a JSON object with this EXACT structure:
{{
  "summary": "3-4 line professional summary describing WHAT the candidate built — no industry guessing, no buzzwords",
  "experience": [
    {{
      "title": "EXACT job title from resume (do NOT change)",
      "company": "EXACT company name from resume (do NOT change)",
      "dates": "EXACT dates from resume (do NOT change)",
      "bullets": [
        "Specific bullet with tool names, numbers, and outcomes",
        "Every metric from the original resume preserved exactly"
      ]
    }}
  ],
  "skills": {{
    "JD-Priority Category": ["Only skills actually in the resume"],
    "Another Category": ["Never add skills not mentioned in resume"]
  }},
  "projects": [
    {{
      "name": "Project Name — Short Descriptor",
      "bullets": [
        "What the project does in one line",
        "Stack: list of actual technologies used"
      ]
    }}
  ],
  "languages": [
    {{
      "name": "Language name",
      "level": "Proficiency level from resume"
    }}
  ],
  "education": []
}}

CRITICAL REMINDERS:
- "education" MUST be [] unless the resume EXPLICITLY mentions a degree/school
- Job titles, company names, dates = EXACT from resume, never modified
- Only include skills that actually appear in the resume text
- Preserve ALL numbers and metrics from the original resume
- "projects" should contain named systems/products from the resume, reordered by JD relevance
- "languages" should be copied exactly from the resume, or [] if not mentioned"""

    try:
        client = _get_client()
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=TAILOR_MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=REWRITE_MAX_TOKENS,
                temperature=TEMPERATURE,
                response_format={"type": "json_object"},
            ),
            timeout=50.0,
        )
        raw = response.choices[0].message.content.strip()

        # Parse JSON response
        tailored = json.loads(raw)

        # Validate structure
        if not isinstance(tailored.get("experience"), list):
            tailored["experience"] = []
        if not isinstance(tailored.get("skills"), dict):
            tailored["skills"] = {}
        if not isinstance(tailored.get("education"), list):
            tailored["education"] = []
        if not isinstance(tailored.get("projects"), list):
            tailored["projects"] = []
        if not isinstance(tailored.get("languages"), list):
            tailored["languages"] = []
        if not tailored.get("summary"):
            tailored["summary"] = ""

        # Anti-hallucination guard: verify education entries against resume text
        verified_education = []
        for edu in tailored.get("education", []):
            school = edu.get("school", "").lower()
            degree = edu.get("degree", "").lower()
            resume_lower = resume_text.lower()
            if (school and any(word in resume_lower for word in school.split() if len(word) > 4)) or \
               (degree and any(word in resume_lower for word in degree.split() if len(word) > 4)):
                verified_education.append(edu)
            else:
                logger.warning(f"Filtered hallucinated education: {edu}")
        tailored["education"] = verified_education

        logger.info(
            f"Resume tailored ({TAILOR_MODEL}): {len(tailored['experience'])} jobs, "
            f"{sum(len(v) for v in tailored['skills'].values())} skills, "
            f"{len(tailored.get('projects', []))} projects, "
            f"{len(tailored['education'])} education entries"
        )
        return tailored

    except asyncio.TimeoutError:
        logger.error("Resume tailoring timed out")
        raise
    except json.JSONDecodeError as e:
        logger.error(f"AI returned invalid JSON: {e}")
        raise
    except Exception as e:
        logger.error(f"Resume tailoring failed: {e}")
        raise


async def _generate_pdf(
    tailored: dict,
    profile: dict,
    output_path: str,
    photo_path: Optional[str] = None,
) -> None:
    """Generate a PDF resume from tailored content using WeasyPrint."""
    import weasyprint

    # Load and render HTML template
    template_str = TEMPLATE_PATH.read_text(encoding="utf-8")
    template = Template(template_str)

    # Resolve photo to base64 data URI if exists
    photo_data_uri = None
    if photo_path and os.path.exists(photo_path):
        import base64
        ext = os.path.splitext(photo_path)[1].lower()
        mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(
            ext.lstrip("."), "image/png"
        )
        with open(photo_path, "rb") as f:
            photo_bytes = f.read()

        # Compress photo to keep PDF under LinkedIn's 2 MB limit
        try:
            from PIL import Image
            import io
            img = Image.open(io.BytesIO(photo_bytes))
            # Resize to max 200x200 and compress as JPEG
            img.thumbnail((200, 200), Image.LANCZOS)
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=60, optimize=True)
            photo_bytes = buf.getvalue()
            mime = "image/jpeg"
            logger.info(f"Photo compressed: {len(photo_bytes)} bytes")
        except Exception as e:
            logger.warning(f"Photo compression failed, using original: {e}")

        b64 = base64.b64encode(photo_bytes).decode()
        photo_data_uri = f"data:{mime};base64,{b64}"

    # Calculate content density for adaptive spacing
    experience = tailored.get("experience", [])
    projects = tailored.get("projects", [])
    languages = tailored.get("languages", [])
    total_bullets = sum(len(job.get("bullets", [])) for job in experience)
    total_project_bullets = sum(len(p.get("bullets", [])) for p in projects)
    num_roles = len(experience)
    num_skills = sum(len(v) if isinstance(v, list) else 1 for v in tailored.get("skills", {}).values())
    total_content = total_bullets + total_project_bullets
    
    # Density class: drives CSS spacing adaptation
    if num_roles >= 4 or total_content >= 16 or (num_roles >= 3 and num_skills >= 15):
        density_class = "compact"
    elif num_roles <= 1 and total_content <= 6:
        density_class = "spacious"
    else:
        density_class = "normal"
    
    logger.info(f"Template density: {density_class} ({num_roles} roles, {total_bullets} bullets, {len(projects)} projects, {num_skills} skills)")

    html = template.render(
        name=profile.get("name", ""),
        email=profile.get("email", ""),
        phone=profile.get("phone", ""),
        location=profile.get("location", ""),
        linkedin_url=profile.get("linkedin_url", ""),
        website_url=profile.get("website_url", ""),
        summary=tailored.get("summary", ""),
        experience=experience,
        skills=tailored.get("skills", {}),
        projects=projects,
        languages=languages,
        education=tailored.get("education", []),
        photo_data_uri=photo_data_uri,
        density_class=density_class,
    )

    # Use WeasyPrint — 10-50x faster than Playwright, produces ~200KB PDFs
    MAX_PDF_SIZE = 2 * 1024 * 1024  # 2 MB — LinkedIn's hard limit

    def _render(html_str):
        doc = weasyprint.HTML(string=html_str)
        doc.write_pdf(output_path)

    def _render_with_photo(photo_uri):
        """Render PDF with given photo data URI (or empty string for no photo)."""
        h = template.render(
            name=profile.get("name", ""),
            email=profile.get("email", ""),
            phone=profile.get("phone", ""),
            location=profile.get("location", ""),
            linkedin_url=profile.get("linkedin_url", ""),
            website_url=profile.get("website_url", ""),
            summary=tailored.get("summary", ""),
            experience=experience,
            skills=tailored.get("skills", {}),
            projects=projects,
            languages=languages,
            education=tailored.get("education", []),
            photo_data_uri=photo_uri,
            density_class=density_class,
        )
        return h

    # ── Step 1: Render with current photo ──
    await asyncio.get_event_loop().run_in_executor(None, lambda: _render(_render_with_photo(photo_data_uri or "")))
    pdf_size = os.path.getsize(output_path)
    logger.info(f"PDF generated: {output_path} ({pdf_size} bytes)")

    # ── Step 2: If over 2MB and has photo, try harder compression ──
    if pdf_size > MAX_PDF_SIZE and photo_path and os.path.exists(photo_path):
        logger.warning(f"PDF {pdf_size/1024:.0f}KB > 2MB. Trying harder photo compression.")
        try:
            from PIL import Image
            import io, base64
            img = Image.open(photo_path)
            img.thumbnail((120, 120), Image.LANCZOS)
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=30, optimize=True)
            compressed = buf.getvalue()
            b64 = base64.b64encode(compressed).decode()
            small_photo_uri = f"data:image/jpeg;base64,{b64}"
            logger.info(f"Photo re-compressed: {len(compressed)} bytes (120px, q30)")

            await asyncio.get_event_loop().run_in_executor(None, lambda: _render(_render_with_photo(small_photo_uri)))
            pdf_size = os.path.getsize(output_path)
            logger.info(f"PDF re-generated with smaller photo: {pdf_size} bytes")
        except Exception as e:
            logger.warning(f"Photo re-compression failed: {e}")

    # ── Step 3: If STILL over 2MB, render without photo entirely ──
    if pdf_size > MAX_PDF_SIZE:
        logger.warning(f"PDF still {pdf_size/1024:.0f}KB > 2MB. Rendering without photo.")
        await asyncio.get_event_loop().run_in_executor(None, lambda: _render(_render_with_photo("")))
        pdf_size = os.path.getsize(output_path)
        logger.info(f"PDF without photo: {pdf_size} bytes")

    # ── Step 4: Hard cap — if somehow still over 2MB, error ──
    if pdf_size > MAX_PDF_SIZE:
        raise RuntimeError(
            f"Tailored resume is {pdf_size/1024/1024:.1f}MB — exceeds LinkedIn's 2MB limit. "
            f"Try shortening your resume content."
        )

