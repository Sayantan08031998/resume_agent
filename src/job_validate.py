"""Job posting validation & interactive resolution.

Two user-facing cases:
  CASE 1 — no job posting configured at all
     → ask the user to send/paste the job posting URL from the careers page.

  CASE 2 — a job name/title is configured but doesn't match any live opening
     → tell the user it didn't match and list the actual openings so they can
       pick the correct one (exact slug or title from the portal).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from job_sync import JOBS_INDEX_URL, list_jobs, parse_job_page, sync_config

log = logging.getLogger("resume-agent")


def normalize(s: str) -> str:
    return " ".join(s.lower().replace("–", "-").replace("&", "and").split())


def validate_configured_job(configured_title: str, source_url: str,
                            index_url: str = JOBS_INDEX_URL) -> dict:
    """Check the configured job against the live careers page.

    Returns one of:
      {status: "ok", title, url}
      {status: "missing"}                              # nothing configured
      {status: "no_match", configured, available: [{title, slug}]}
    """
    if not source_url and not configured_title:
        return {"status": "missing"}

    try:
        jobs = list_jobs(index_url)
    except Exception as exc:  # noqa: BLE001 — network down ≠ bad config
        log.warning("careers page unreachable (%s) — trusting local config", exc)
        return {"status": "ok", "title": configured_title, "url": source_url,
                "note": "careers page unreachable; using local rubric as-is"}

    if not jobs:
        return {"status": "ok", "title": configured_title, "url": source_url,
                "note": "no openings listed on the portal; using local rubric"}

    # resolve which opening (if any) the config points at
    target_slug = source_url.rstrip("/").rsplit("/", 1)[-1].lower() if source_url else ""
    for job in jobs:
        if job["slug"] == target_slug:
            return {"status": "ok", "title": job["title"], "url": job["url"]}
        if configured_title and normalize(configured_title) == normalize(job["title"]):
            return {"status": "ok", "title": job["title"], "url": job["url"]}

    # configured name given but matches nothing on the portal
    return {
        "status": "no_match",
        "configured": configured_title or target_slug or "(unnamed)",
        "available": [{"title": j["title"], "slug": j["slug"]} for j in jobs],
    }


def resolve_job(user_choice: str, config_path: Path,
                index_url: str = JOBS_INDEX_URL) -> dict:
    """Apply the user's job choice (slug or title) and sync the rubric.

    Raises ValueError with the list of valid choices when nothing matches.
    """
    jobs = list_jobs(index_url)
    choice = user_choice.strip()
    norm = normalize(choice)

    matched: Optional[dict] = None
    for job in jobs:
        if choice.lower() == job["slug"].lower() or norm == normalize(job["title"]):
            matched = job
            break
    if matched is None:
        # fuzzy contains-match as a convenience
        cands = [j for j in jobs if norm and (norm in normalize(j["title"])
                                              or norm in j["slug"])]
        if len(cands) == 1:
            matched = cands[0]

    if matched is None:
        valid = ", ".join(f"{j['slug']} ({j['title']})" for j in jobs)
        raise ValueError(
            f"'{user_choice}' does not match any opening on the careers page. "
            f"Valid options: {valid}"
        )

    parsed = sync_config(matched["url"], config_path)
    return {"title": parsed["title"], "url": matched["url"],
            "required": parsed["required_skills"],
            "preferred": parsed["preferred_skills"]}
