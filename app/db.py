"""Local data layer (standalone edition) — a drop-in replacement for the
Postgres `db` module used by the SaaS worker.

It exposes the EXACT same async function names/signatures the automation modules
call, but:
  • reads (profile / filter / credentials / proxy) come from config.yaml
  • writes (applications, run counters) go to a local SQLite history file + console
  • daily limits / dedupe are computed from that SQLite history
  • the LinkedIn 2FA PIN poll becomes an interactive stdin prompt

Before a run, the CLI calls `set_run_context(...)` to tell this module which
user/search is active. Everything else mirrors the original interface so the
brain modules (apply.py, pracuj_apply.py, linkedin_auth.py, ...) work unchanged.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from app.config import settings, _DATA

# ─── Active run context (set by the CLI before dispatch) ──────────────

_CTX: dict = {
    "user_id": "local-user",
    "run_id": "local-run",
    "platform": "linkedin",
    "filter_id": "local-filter",
    "profile": {},
    "search": {},        # the selected search/filter from config.yaml
    "credentials": {},   # {"linkedin": {email,password}, "pracuj": {...}}
    "proxy": None,
    "daily_limit": 50,
}


def set_run_context(**kwargs) -> None:
    _CTX.update(kwargs)


def current_context() -> dict:
    return _CTX


# ─── Local SQLite history (dedupe + daily counts + record of applications) ──

_DB_PATH = os.path.join(_DATA, "history.db")
_conn: Optional[sqlite3.Connection] = None


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        os.makedirs(_DATA, exist_ok=True)
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT, run_id TEXT, platform TEXT,
                job_id TEXT, offer_id TEXT,
                title TEXT, company TEXT, url TEXT,
                status TEXT, failure_reason TEXT, answers_json TEXT,
                applied_at TEXT
            )
            """
        )
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY, user_id TEXT, platform TEXT,
                status TEXT, applied INTEGER, skipped INTEGER, failed INTEGER,
                error TEXT, started_at TEXT, completed_at TEXT
            )
            """
        )
        _conn.commit()
    return _conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_prefix() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ─── Connection-pool stubs (no-ops; kept for import compatibility) ────

async def get_pool():
    return None


async def close_pool():
    return None


# ─── Run management (console + SQLite) ────────────────────────────────

_STATUS_ICON = {"APPLIED": "[+]", "SKIPPED": "[-]", "FAILED": "[x]"}


async def update_run_status(run_id, status, applied=0, skipped=0, failed=0, error_message=None):
    db = _db()
    if status == "RUNNING":
        db.execute(
            "INSERT INTO runs (run_id,user_id,platform,status,applied,skipped,failed,started_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET status=excluded.status",
            (run_id, _CTX["user_id"], _CTX["platform"], status, applied, skipped, failed, _now()),
        )
    else:
        db.execute(
            "INSERT INTO runs (run_id,user_id,platform,status,applied,skipped,failed,error,completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
            "status=excluded.status, applied=excluded.applied, skipped=excluded.skipped, "
            "failed=excluded.failed, error=excluded.error, completed_at=excluded.completed_at",
            (run_id, _CTX["user_id"], _CTX["platform"], status, applied, skipped, failed, error_message, _now()),
        )
    db.commit()
    if status != "RUNNING":
        print(f"[run] {status}  applied={applied} skipped={skipped} failed={failed}"
              + (f"  error={error_message}" if error_message else ""))


async def update_run_progress(run_id, applied, skipped, failed):
    db = _db()
    db.execute("UPDATE runs SET applied=?, skipped=?, failed=? WHERE run_id=?",
               (applied, skipped, failed, run_id))
    db.commit()


async def update_run_counters(run_id, applied, skipped, failed):
    await update_run_progress(run_id, applied, skipped, failed)


async def complete_run(run_id, status, applied, skipped, failed, error=""):
    await update_run_status(run_id, status, applied, skipped, failed, error or None)


async def heartbeat(run_id):
    return None


async def get_run(run_id) -> Optional[dict]:
    p = _CTX.get("profile", {}) or {}
    run = {
        "id": run_id,
        "user_id": _CTX["user_id"],
        "filter_id": _CTX["filter_id"],
        "platform": _CTX["platform"],
        "maxApplications": _CTX.get("max_applications"),
        "max_applications": _CTX.get("max_applications"),
    }
    if p.get("desired_salary"):
        run["salary_yearly"] = p["desired_salary"]
    elif p.get("salary_min"):
        run["salary_yearly"] = p["salary_min"]
    return run


# ─── Plan limits / trial ──────────────────────────────────────────────

async def get_user_plan_limit(user_id) -> int:
    return int(_CTX.get("daily_limit", 50))


async def is_trial_user(user_id) -> bool:
    # False → AI relevance scoring stays enabled (trial mode disables it in the SaaS).
    return False


async def get_today_applied_count(user_id, platform: Optional[str] = None) -> int:
    db = _db()
    if platform:
        cur = db.execute(
            "SELECT COUNT(*) FROM applications WHERE user_id=? AND platform=? AND status='APPLIED' AND applied_at>=?",
            (user_id, platform, _today_prefix()),
        )
    else:
        cur = db.execute(
            "SELECT COUNT(*) FROM applications WHERE user_id=? AND status='APPLIED' AND applied_at>=?",
            (user_id, _today_prefix()),
        )
    return cur.fetchone()[0] or 0


async def get_daily_application_count_by_platform(user_id, platform) -> int:
    return await get_today_applied_count(user_id, platform)


# ─── Profile / filter (from config.yaml) ──────────────────────────────

async def get_user_profile(user_id) -> Optional[dict]:
    p = dict(_CTX.get("profile") or {})
    if not p:
        return None
    if p.get("desired_salary"):
        p["salary_yearly"] = p["desired_salary"]
    elif p.get("salary_min"):
        p["salary_yearly"] = p["salary_min"]
    return p


def _resolve_resume_abs() -> Optional[str]:
    """Absolute path to the resume for the active search (search overrides profile)."""
    search = _CTX.get("search") or {}
    profile = _CTX.get("profile") or {}
    raw = search.get("resume_path") or profile.get("resume_path")
    if not raw:
        return None
    raw = os.path.expanduser(str(raw))
    if not os.path.isabs(raw):
        raw = os.path.abspath(raw)
    if not os.path.exists(raw):
        print(f"[warn] resume file not found: {raw}")
        return None
    return raw


async def get_job_filter(filter_id) -> Optional[dict]:
    s = dict(_CTX.get("search") or {})
    if not s:
        return None
    abs_resume = _resolve_resume_abs()

    f: dict = {
        # LinkedIn columns consumed by search.load_search_config()
        "keywords": s.get("keywords", []),
        "location": s.get("location", "") or "",
        "experience_level": s.get("experience_level", []),
        "job_type": s.get("job_type", []),
        "remote": s.get("remote", []),
        "date_posted": s.get("date_posted", "Past week") or "Past week",
        "exclude_keywords": s.get("exclude_keywords", []),
        "exclude_companies": s.get("exclude_companies", []),
        "max_experience": s.get("max_experience", -1),
        "max_applications_per_run": s.get("max_applications", settings.max_applications_per_run),
        "tailor_resume": bool(s.get("tailor_resume", False)),
        "geo_id": s.get("geo_id"),
        # Pracuj search params live under config (worker reads run_data; here for parity)
        "config": json.dumps(s),
        # Resume fields (both platforms)
        "resume_label": s.get("resume_label") or (os.path.basename(abs_resume) if abs_resume else None),
        "resume_filename": os.path.basename(abs_resume) if abs_resume else None,
        "resume_id": s.get("name") or filter_id,
        "resume_needs_sync": True,
    }

    if abs_resume:
        if (_CTX.get("platform") or "").lower() == "linkedin":
            # apply.py rebuilds f"{settings.resumes_dir}/{resume_path}", so split the
            # absolute path into dir + basename to get the correct absolute result.
            settings.resumes_dir = os.path.dirname(abs_resume)
            f["resume_path"] = os.path.basename(abs_resume)
        else:
            # pracuj_apply._resolve_resume_path passes absolute paths through unchanged.
            f["resume_path"] = abs_resume
    else:
        f["resume_path"] = None
    return f


async def get_filter_resume(filter_id) -> Optional[dict]:
    abs_resume = _resolve_resume_abs()
    if not abs_resume:
        return None
    return {"id": filter_id, "label": os.path.basename(abs_resume), "path": abs_resume, "needs_sync": True}


async def clear_resume_sync_flag(resume_id):
    return None


# ─── Proxy ────────────────────────────────────────────────────────────

async def get_user_proxy_config(user_id) -> Optional[dict]:
    pr = _CTX.get("proxy")
    if pr and pr.get("host"):
        return {
            "host": pr.get("host"),
            "port": pr.get("port"),
            "username": pr.get("username", ""),
            "password": pr.get("password", ""),
        }
    return None


async def set_user_proxy_config(user_id, host, port, username, password, order_id=""):
    return None


# ─── Credentials (plaintext from config; crypto.decrypt is a passthrough) ──

def _creds(platform: str) -> Optional[dict]:
    c = (_CTX.get("credentials") or {}).get(platform) or {}
    if not c.get("email") or not c.get("password"):
        return None
    # crypto.decrypt_credential(cipher, iv) returns `cipher` unchanged when no key is set.
    return {
        "email_encrypted": c["email"],
        "password_encrypted": c["password"],
        "email_iv": "",
        "password_iv": "",
    }


async def get_linkedin_credentials(user_id) -> Optional[dict]:
    return _creds("linkedin")


async def get_pracuj_credentials(user_id) -> Optional[dict]:
    return _creds("pracuj")


async def save_pracuj_credentials(*args, **kwargs):
    return None


# ─── Application tracking (SQLite + console) ──────────────────────────

def _record(platform, *, job_id="", offer_id="", title="", company="", url="",
            status="APPLIED", failure_reason=None, answers_json=None):
    db = _db()
    db.execute(
        "INSERT INTO applications (user_id,run_id,platform,job_id,offer_id,title,company,url,"
        "status,failure_reason,answers_json,applied_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (_CTX["user_id"], _CTX["run_id"], platform, job_id, offer_id, title, company, url,
         status, failure_reason, answers_json, _now()),
    )
    db.commit()
    icon = _STATUS_ICON.get(status, "•")
    extra = f"  ({failure_reason})" if failure_reason and status != "APPLIED" else ""
    print(f"  {icon} {status:<8} {(title or '')[:48]:<48} @ {(company or '')[:28]}{extra}")


async def create_application(run_id, linkedin_job_id, job_title, company, job_url,
                             location=None, status="APPLIED", work_style=None,
                             failure_reason=None, answers_json=None):
    _record("linkedin", job_id=linkedin_job_id, title=job_title, company=company, url=job_url,
            status=status, failure_reason=failure_reason, answers_json=answers_json)


async def is_already_applied(run_id, linkedin_job_id) -> bool:
    db = _db()
    cur = db.execute(
        "SELECT 1 FROM applications WHERE user_id=? AND job_id=? AND status='APPLIED' LIMIT 1",
        (_CTX["user_id"], linkedin_job_id),
    )
    return cur.fetchone() is not None


async def get_applied_offer_ids_pracuj(user_id) -> set:
    db = _db()
    cur = db.execute(
        "SELECT DISTINCT offer_id FROM applications WHERE user_id=? AND platform='pracuj' "
        "AND status='APPLIED' AND offer_id IS NOT NULL AND offer_id!=''",
        (user_id,),
    )
    return {row[0] for row in cur.fetchall()}


async def record_application_pracuj(run_id, job_url, job_title, company, status,
                                    pracuj_offer_id="", failure_reason="", answers_json=None):
    aj = json.dumps(answers_json) if isinstance(answers_json, (dict, list)) else answers_json
    _record("pracuj", offer_id=pracuj_offer_id, title=job_title, company=company, url=job_url,
            status=status, failure_reason=failure_reason or None, answers_json=aj)


# ─── Q&A cache (disabled — fresh answers every time, as in the SaaS) ──

async def get_cached_answer(user_id, question, options=None) -> Optional[str]:
    return None


async def cache_answer(*args, **kwargs):
    return None


# ─── LinkedIn 2FA / email-PIN verification (interactive) ──────────────

async def create_verification_request(user_id):
    print("\n[2FA] LinkedIn sent a verification code to your email.")


async def poll_verification_pin(user_id, timeout=300, interval=3) -> Optional[str]:
    loop = asyncio.get_event_loop()
    try:
        pin = await loop.run_in_executor(
            None, input, "[2FA] Enter the LinkedIn verification code (blank to abort): "
        )
    except EOFError:
        return None
    pin = (pin or "").strip()
    return pin or None


async def reset_verification_with_message(user_id, message):
    print(f"[2FA] {message}")


async def complete_verification(user_id):
    return None


async def check_run_cancelled(run_id) -> bool:
    # Cancellation in the CLI is handled via Ctrl-C / the queue shim, not the DB.
    return False
