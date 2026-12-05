"""In-memory verification state shared between routes and the orchestrator.

Lives at services/ rather than api/ so api/parsing.py can clear stale entries
on source updates without forming a parsing→verification import edge.

Two dicts:

* ``verify_jobs`` — job_id -> {"status", "pdfs", "error"?}; lifecycle states
  are ``running`` / ``done`` / ``failed`` and are written by the verification
  endpoint job wrappers.
* ``verify_results`` — pdf_id -> {source_id -> VerificationResult}; the
  orchestrator writes here as each source finalises.
"""

from models.verification_result import VerificationResult

_MAX_COMPLETED_JOBS = 100
_MAX_CACHED_PDF_RESULTS = 50

verify_jobs: dict[str, dict] = {}
verify_results: dict[str, dict[str, VerificationResult]] = {}


def prune_completed_jobs(max_completed: int = _MAX_COMPLETED_JOBS) -> None:
    """Evict the oldest non-running job records and idle PDF result maps."""
    completed = [jid for jid, info in verify_jobs.items() if info.get("status") != "running"]
    overflow = len(completed) - max_completed
    if overflow > 0:
        for jid in completed[:overflow]:
            verify_jobs.pop(jid, None)
    prune_idle_results()


def prune_idle_results(max_pdfs: int = _MAX_CACHED_PDF_RESULTS) -> None:
    """Evict oldest idle PDF result maps from RAM (reloaded from disk on demand)."""
    if len(verify_results) <= max_pdfs:
        return
    running_pdfs: set[str] = set()
    for info in verify_jobs.values():
        if info.get("status") == "running":
            running_pdfs.update(info.get("pdfs") or ())
    idle = [
        pid
        for pid, rows in verify_results.items()
        if pid not in running_pdfs and all(r.status != "in_progress" for r in rows.values())
    ]
    overflow = len(verify_results) - max_pdfs
    for pid in idle[: max(0, overflow)]:
        verify_results.pop(pid, None)
