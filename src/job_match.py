"""Per-resume job matching: bind each CV to the opening it applies for.

The portal has many openings; until now every CV was scored against one
global rubric. This module detects WHICH opening a candidate is targeting
(from email subject, resume objective/title lines, or skill fingerprint)
and returns the right rubric for that person.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

from job_sync import parse_job_page

log = logging.getLogger("resume-agent")

# ------------------------------------------------------------- role keywords
# slug -> phrases that signal a candidate is targeting this opening
ROLE_SIGNALS: dict[str, list[str]] = {
    "hpc_infrastructure_engineer": [
        "hpc", "high performance computing", "high-performance computing",
        "infrastructure engineer", "gpu cluster", "supercomputing", "slurm",
    ],
    "full_stack_developer": [
        "backend", "back-end", "platform engineer", "full stack", "full-stack",
        "fullstack", "software engineer", "backend & platform", "backend and platform",
    ],
    "data_curator_fm": [
        "data curator", "data curation", "dataset quality", "annotation",
        "data labeling", "data labelling",
    ],
    "ai_data_engineer_fm": [
        "data engineer", "data engineering", "etl", "data pipeline",
    ],
    "research_scientist_data_fm": [
        "research scientist", "data research", "applied research",
    ],
    "research_scientist_pretraining_fm": [
        "pretraining", "pre-training", "foundation model research",
        "training pipelines", "scaling laws",
    ],
    "ml_engineer_fm": [
        "machine learning engineer", "ml engineer", "mle", "inference",
        "model deployment", "ml systems",
    ],
    "kernel_engineer_fm": [
        "kernel engineer", "cuda", "gpu kernel", "triton", "compiler",
        "performance kernel", "simd", "gpu programming",
    ],
    "ai_solutions_partnerships_architect": [
        "solutions architect", "partnerships", "pre-sales", "presales",
        "customer engineer", "solutions & partnerships",
    ],
    "cybersecurity_agentic": [
        "cybersecurity", "cyber security", "security engineer", "infosec",
        "penetration testing", "red team", "agentic security",
    ],
}


class JobMatcher:
    """Detects the target opening for a resume and caches rubrics per job."""

    def __init__(self, jobs: list[dict], cache_dir: Optional[Path] = None):
        self.jobs = {j["slug"]: j for j in jobs}
        self._rubrics: dict[str, dict] = {}
        self._cache_dir = cache_dir

    # ------------------------------------------------------------ detection
    def detect(self, resume_text: str, email_subject: str = "",
               file_name: str = "") -> dict:
        """Return {slug, title, url, confidence, evidence} for the best-matching
        opening, or the fallback marker when nothing matches."""
        hay = " ".join([
            (email_subject or "").lower(),
            file_name.lower().replace("_", " ").replace("-", " "),
            resume_text[:1500].lower(),          # objective/title area weighs most
        ])

        scored: list[tuple[float, str, str]] = []
        for slug, signals in ROLE_SIGNALS.items():
            if slug not in self.jobs:
                continue
            hits = [s for s in signals if s in hay]
            if hits:
                # subject-line hits are the strongest signal a candidate
                # explicitly applied FOR this role
                subj_hits = [s for s in hits if s in (email_subject or "").lower()]
                score = len(hits) + (3 * len(subj_hits))
                scored.append((score, slug, ", ".join(hits[:3])))

        if not scored:
            return {"slug": None, "confidence": 0.0,
                    "reason": "no role signal found in resume/subject"}

        scored.sort(reverse=True)
        best_score, best_slug, evidence = scored[0]
        # ambiguous: two roles within 1 point → flag for human review
        ambiguous = len(scored) > 1 and (scored[0][0] - scored[1][0]) <= 1
        job = self.jobs[best_slug]
        return {
            "slug": best_slug,
            "title": job["title"],
            "url": job["url"],
            "confidence": round(min(best_score / 6.0, 1.0), 2),
            "evidence": evidence,
            "ambiguous_with": scored[1][1] if ambiguous else None,
            "reason": f"matched on: {evidence}",
        }

    # -------------------------------------------------------------- rubrics
    def rubric_for(self, slug: str) -> dict:
        """Parsed rubric for an opening (cached; disk cache if provided)."""
        if slug in self._rubrics:
            return self._rubrics[slug]

        rubric = None
        if self._cache_dir:
            cached = self._cache_dir / f".rubric_{slug}.json"
            if cached.is_file():
                try:
                    import json
                    rubric = json.loads(cached.read_text())
                except (json.JSONDecodeError, OSError):
                    rubric = None
        if rubric is None:
            job = self.jobs.get(slug)
            if not job:
                raise KeyError(f"unknown job slug '{slug}'")
            rubric = parse_job_page(job["url"])
            if self._cache_dir:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                import json
                (self._cache_dir / f".rubric_{slug}.json").write_text(
                    json.dumps(rubric, indent=1))
        self._rubrics[slug] = rubric
        return rubric

    def default_rubric(self) -> dict:
        """Fallback when no role can be detected (generic screening)."""
        return {
            "title": "General Application",
            "url": "",
            "min_years_experience": 2,
            "required_skills": [],
            "preferred_skills": [],
            "nice_to_have": [],
        }
