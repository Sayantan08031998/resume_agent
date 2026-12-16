"""Scrape a Soket careers job page into agent config (job requirements).

The agent uses this to keep its screening rubric in sync with the live job
description instead of a hand-maintained config.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request
from pathlib import Path
from typing import Optional

log = logging.getLogger("resume-agent")

JOBS_INDEX_URL = "https://soket.ai/careers/jobs"

# canonical taxonomy names the agent understands (kept in sync with skills_db)
_CANONICAL = {
    "rust": "rust", "go": "go", "golang": "go", "python": "python",
    "node.js": "node.js", "typescript": "typescript", "javascript": "javascript",
    "react": "react", "next.js": "next.js", "rest api": "rest api",
    "postgresql": "sql", "postgres": "sql", "mysql": "sql", "sql": "sql",
    "redis": "redis", "docker": "docker", "kubernetes": "kubernetes",
    "aws": "aws", "gcp": "gcp", "azure": "azure", "linux": "linux",
    "ci/cd": "ci/cd", "monitoring": "monitoring", "grpc": "grpc",
    "authentication": "security", "authorization": "security",
    "message queues": "message queues", "kafka": "message queues",
    "machine learning": "machine learning", "nlp": "nlp",
    "pytorch": "deep learning", "tensorflow": "deep learning",
    "spark": "spark", "airflow": "etl", "terraform": "terraform",
    "distributed systems": "system design", "c++": "c++", "cuda": "machine learning",
}


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (resume-agent)"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _strip_html(html: str) -> str:
    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", "\n", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&#x27;|&rsquo;", "'", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text


def list_jobs(index_url: str = JOBS_INDEX_URL) -> list[dict]:
    """All open roles on the careers index page."""
    html = _fetch(index_url)
    jobs: list[dict] = []
    seen_slugs: set[str] = set()

    # 1) preferred: pull slugs straight from raw HTML hrefs (survives text-only scraping)
    for m in re.finditer(r'href="[^"]*/careers/jobs/([a-z0-9_\-]+)"', html):
        slug = m.group(1)
        if slug and slug not in seen_slugs:
            seen_slugs.add(slug)
            jobs.append({"slug": slug, "url": f"https://soket.ai/careers/jobs/{slug}"})

    # 2) fallback: absolute URLs if present in the text
    if not jobs:
        text = _strip_html(html)
        for m in re.finditer(r"https://soket\.ai/careers/jobs/([a-z0-9_\-]+)", text):
            slug = m.group(1)
            if slug not in seen_slugs:
                seen_slugs.add(slug)
                jobs.append({"slug": slug, "url": m.group(0)})

    # resolve human titles: prefer the real title from each job's own page
    # (slug-derived "Kernel Engineer Fm" is wrong for matching user replies)
    for job in jobs:
        job["title"] = _real_title(job) or _title_from_slug(job["slug"])
    return jobs


def _real_title(job: dict) -> str:
    """Fetch the actual posting title (one small request, cached by callers)."""
    try:
        text = _strip_html(_fetch(job["url"]))
        m = re.search(r"^\s*(.+?)\s*\|\s*Soket AI Careers", text, re.M)
        if m:
            return m.group(1).strip()
    except Exception:  # noqa: BLE001 — title lookup is best-effort
        pass
    return ""


def _title_from_slug(slug: str) -> str:
    return slug.replace("_", " ").title()


def parse_job_page(url: str) -> dict:
    """Extract structured requirements from one job page."""
    text = _strip_html(_fetch(url))

    title = ""
    # plain-text page: "Software Engineer – Backend & Platform | Soket AI Careers"
    m = re.search(r"^\s*(.+?)\s*\|\s*Soket AI Careers", text, re.M)
    if not m:
        m = re.search(r"#\s*(.+?)\s*\|\s*Soket AI Careers", text)
    if m:
        title = m.group(1).strip()

    # ---- required vs preferred come from section headers -----------------
    def section(start_pat: str, end_pats: list[str]) -> str:
        start = re.search(start_pat, text, re.I)
        if not start:
            return ""
        chunk = text[start.end():]
        for end_pat in end_pats:
            end = re.search(end_pat, chunk, re.I)
            if end:
                chunk = chunk[:end.start()]
        return chunk

    fit_text = section(r"You are a good fit if", [r"You are a strong candidate"])
    strong_text = section(r"You are a strong candidate if you have experience with",
                          [r"Why work with Soket"])
    nice_text = section(r"Nice to have", [r"Why work with Soket"])

    # ---- years of experience --------------------------------------------
    years = 0
    for m in re.finditer(r"(\d)\s*[-–]\s*(\d+)\s*years?|(\d)\s*\+?\s*years?", text):
        lo = int(m.group(1) or m.group(3) or 0)
        hi = int(m.group(2) or lo)
        years = max(years, hi if hi >= lo else lo)

    # ---- skills ------------------------------------------------------------
    def find_skills(chunk: str) -> list[str]:
        found = []
        for alias, canonical in _CANONICAL.items():
            pat = r"(?<![a-z0-9+#.])" + re.escape(alias) + r"(?![a-z0-9+#.])"
            if re.search(pat, chunk, re.I) and canonical not in found:
                found.append(canonical)
        return found

    required = find_skills(fit_text) or find_skills(text[:6000])
    preferred = [s for s in find_skills(strong_text) if s not in required]
    nice = [s for s in find_skills(nice_text) if s not in required and s not in preferred]

    return {
        "title": title,
        "url": url,
        "min_years_experience": years,
        "required_skills": required,
        "preferred_skills": preferred,
        "nice_to_have": nice,
    }


def sync_config(job_url: str, config_path: Path) -> dict:
    """Parse a job page and merge it into config.yaml's job block."""
    import yaml

    parsed = parse_job_page(job_url)
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    job = cfg.get("job") or {}

    job.update({
        "title": parsed["title"] or job.get("title", ""),
        "source_url": job_url,
        "min_years_experience": parsed["min_years_experience"] or job.get("min_years_experience", 0),
        "required_skills": parsed["required_skills"] or job.get("required_skills", []),
        "preferred_skills": (parsed["preferred_skills"] + parsed["nice_to_have"]) or job.get("preferred_skills", []),
    })
    cfg["job"] = job
    config_path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    log.info("config synced from %s → %s (req: %s)", job_url, parsed["title"],
             ", ".join(parsed["required_skills"]))
    return parsed
