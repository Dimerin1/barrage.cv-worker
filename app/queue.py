"""Progress / cancellation shim (standalone edition).

The SaaS used Redis for the run queue, live progress, and cancellation flags.
Standalone needs none of that: runs are launched directly by the CLI, progress
is printed to the console, and cancellation is a process-local flag toggled by
Ctrl-C. These functions keep the original names/signatures so any module that
imports `app.queue` keeps working — they just don't touch Redis.
"""

from __future__ import annotations

from typing import Optional

# Process-local cancellation flag (set by the CLI's SIGINT handler).
_cancelled: bool = False

# Last-known progress per run (in-memory, for parity with get_progress()).
_progress: dict[str, dict] = {}


def request_cancel(run_id: Optional[str] = None) -> None:
    global _cancelled
    _cancelled = True


def cancel_all() -> None:
    global _cancelled
    _cancelled = True


# ─── Async API (mirrors the original Redis module) ────────────────────

async def update_progress(run_id, status, applied=0, skipped=0, failed=0,
                          current_job=None, error=None, queue_position=None):
    _progress[run_id] = {
        "status": status, "applied": applied, "skipped": skipped, "failed": failed,
        "current_job": current_job, "error": error,
    }
    line = f"[{status}] applied={applied} skipped={skipped} failed={failed}"
    if current_job:
        line += f" | {current_job}"
    if error:
        line += f" | error: {error}"
    print(line)


async def get_progress(run_id) -> Optional[dict]:
    return _progress.get(run_id)


async def is_cancelled(run_id=None) -> bool:
    return _cancelled


async def request_cancel_async(run_id) -> None:
    request_cancel(run_id)


async def clear_cancel(run_id=None) -> None:
    global _cancelled
    _cancelled = False


# Queue ops are unused standalone (CLI dispatches directly) but kept as no-ops.
async def enqueue_run(run_data: dict) -> None:
    return None


async def dequeue_run() -> Optional[dict]:
    return None


async def queue_length() -> int:
    return 0


async def get_redis():
    return None


async def close_redis():
    return None
