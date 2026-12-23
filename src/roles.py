"""Role rubrics (roles.yaml) and matching each CV to the role it applies for.

roles.yaml holds one reviewed rubric per opening. When it has roles, the
agent runs in multi-role mode: each CV is matched to a role and scored
against that role's rubric and thresholds. With no roles, every CV is scored
against the single `job` block in config.yaml (single-job mode).

HR can also assign a role to a CV by hand (dashboard or API); that choice
always wins over detection and is kept in output/.role_assignments.json.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

import yaml

from skills_db import TAXONOMY

log = logging.getLogger("resume-agent")

BASE_DIR = Path(__file__).resolve().parent.parent
ROLES_PATH = BASE_DIR / "roles.yaml"
ASSIGNMENTS_NAME = ".role_assignments.json"
CAREERS_CACHE_NAME = ".careers_cache.json"
CAREERS_CACHE_TTL_S = 6 * 3600

STATUSES = ("draft", "approved", "closed")
LIST_FIELDS = ("fields_of_study", "must_have_skills", "required_skills",
               "preferred_skills", "domain_keywords", "signals")
SKILL_FIELDS = ("must_have_skills", "required_skills", "preferred_skills")

_HEADER = """\
# Screening rubric for each open role. See README ("Roles") for every field.
# status: draft (from the posting, not yet checked by HR) | approved | closed
# must_have_skills: missing any is an automatic reject
# Skill names must exist in src/skills_db.py.

"""


# --------------------------------------------------------------- load/save
def load_roles(path: Optional[Path] = None, include_closed: bool = True) -> dict[str, dict]:
    """All roles keyed by slug, normalized. Empty dict when there is no file."""
    path = path or ROLES_PATH
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    roles = {}
    for slug, raw in (data.get("roles") or {}).items():
        role = normalize_role(slug, raw or {})
        if include_closed or role["status"] != "closed":
            roles[slug] = role
    return roles


def open_roles(path: Optional[Path] = None) -> dict[str, dict]:
    return load_roles(path, include_closed=False)


def normalize_role(slug: str, raw: dict) -> dict:
    role = dict(raw)
    role["slug"] = slug
    role["title"] = str(role.get("title") or slug.replace("_", " ").title())
    role["status"] = role.get("status") if role.get("status") in STATUSES else "draft"
    for key in LIST_FIELDS:
        role[key] = [str(v).strip().lower() for v in (role.get(key) or []) if str(v).strip()]
    # a must-have is always also a required skill
    for skill in role["must_have_skills"]:
        if skill not in role["required_skills"]:
            role["required_skills"].append(skill)
    role["min_years_experience"] = float(role.get("min_years_experience") or 0)
    role["preferred_years_experience"] = float(
        role.get("preferred_years_experience") or role["min_years_experience"])
    role["thresholds"] = dict(role.get("thresholds") or {})
    return role


def unknown_skills(role: dict) -> list[str]:
    """Skill names in a rubric that the skills taxonomy cannot match."""
    return sorted({s for key in SKILL_FIELDS for s in role.get(key, []) if s not in TAXONOMY})


def save_role(slug: str, updates: dict, path: Optional[Path] = None,
              replace: bool = False) -> dict:
    """Create or update one role in roles.yaml. Returns the normalized role.

    replace=True: the role becomes exactly `updates` (used to undo an edit).
    """
    path = path or ROLES_PATH
    if not re.fullmatch(r"[a-z0-9_\-]+", slug):
        raise ValueError("role slug may only contain a-z, 0-9, _ and -")
    data = {"roles": {}}
    if path.is_file():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {"roles": {}}
        data.setdefault("roles", {})
    current = {} if replace else dict(data["roles"].get(slug) or {})
    allowed = {"title", "url", "status", "department", "seniority", "education_level",
               "min_years_experience", "preferred_years_experience", "thresholds", "notes",
               "booking_url", *LIST_FIELDS}
    for key, value in updates.items():
        if key not in allowed:
            raise ValueError(f"cannot set '{key}' on a role; allowed: {sorted(allowed)}")
        if key == "status" and value not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        if key == "booking_url" and value and not str(value).startswith("https://"):
            raise ValueError("the booking link must start with https://")
        current[key] = value
    role = normalize_role(slug, current)
    bad = unknown_skills(role)
    if bad:
        raise ValueError("unknown skill(s): " + ", ".join(bad)
                         + " — add them to src/skills_db.py first")
    stored = {k: role[k] for k in ("title", "url", "status", "department", "seniority",
                                   "education_level", "fields_of_study", "min_years_experience",
                                   "preferred_years_experience", *SKILL_FIELDS,
                                   "domain_keywords", "signals", "thresholds", "notes",
                                   "booking_url")
              if role.get(k) not in (None, "")}
    data["roles"][slug] = stored
    path.write_text(_HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110),
                    encoding="utf-8")
    log.info("role '%s' saved (%s)", slug, role["status"])
    return role


# ---------------------------------------------------- HR role assignments
class RoleAssignments:
    """Roles HR picked by hand for specific CV files (beats detection)."""

    def __init__(self, output_root: Path) -> None:
        self.path = Path(output_root) / ASSIGNMENTS_NAME
        try:
            self._data: dict = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._data = {}

    def get(self, file_name: str) -> Optional[str]:
        entry = self._data.get(file_name)
        return entry.get("slug") if entry else None

    def set(self, file_name: str, slug: Optional[str]) -> None:
        """Assign a role; slug None removes the assignment."""
        if slug is None:
            self._data.pop(file_name, None)
        else:
            self._data[file_name] = {"slug": slug, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=1), encoding="utf-8")


HELD_NAME = ".held_cvs.json"


def held_cvs(output_root: Path) -> dict[str, str]:
    """CVs held for a role at the end of the last run: file name -> content hash."""
    try:
        return json.loads((Path(output_root) / HELD_NAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_held_cvs(output_root: Path, held: dict[str, str]) -> None:
    path = Path(output_root) / HELD_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(held, indent=1), encoding="utf-8")


# ---------------------------------------------------------- role matching
def _phrase_re(phrase: str) -> re.Pattern:
    """Whole-word, case-insensitive match ('cuda' must not hit 'barracuda')."""
    body = re.escape(phrase.lower()).replace(r"\ ", r"[\s_\-]+")
    return re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")


class RoleMatcher:
    """Finds which open role a CV is applying for.

    Evidence, strongest first: the full role title or a signal phrase in the
    email subject (x3), the full role title in the CV or file name (x2),
    and signal phrases in the file name or the top of the CV (x1 each).
    Roles that tie for the best score are reported as ambiguous.
    """

    def __init__(self, roles: dict[str, dict]):
        self.roles = {s: r for s, r in roles.items() if r["status"] != "closed"}
        self._signals = {s: [(p, _phrase_re(p)) for p in r["signals"]] for s, r in self.roles.items()}
        self._titles = {s: _phrase_re(r["title"]) for s, r in self.roles.items()}

    def detect(self, resume_text: str, email_subject: str = "", file_name: str = "") -> dict:
        subject = (email_subject or "").lower()
        fname = Path(file_name).stem.lower().replace("_", " ").replace("-", " ")
        top = (resume_text or "")[:1500].lower()

        scored = []
        for slug in self.roles:
            score, hits = 0, []
            if self._titles[slug].search(subject):
                score, hits = score + 3, hits + ["role title in email subject"]
            elif self._titles[slug].search(top) or self._titles[slug].search(fname):
                score, hits = score + 2, hits + ["role title in CV"]
            for phrase, rx in self._signals[slug]:
                if rx.search(subject):
                    score, hits = score + 3, hits + [f"'{phrase}' in email subject"]
                elif rx.search(fname) or rx.search(top):
                    score, hits = score + 1, hits + [f"'{phrase}'"]
            if score:
                scored.append((score, slug, hits))

        if not scored:
            return {"slug": None, "confidence": 0.0, "tied_with": [],
                    "reason": "no role signal found in the CV, file name or email subject"}
        scored.sort(key=lambda x: (-x[0], x[1]))
        best_score, best_slug, hits = scored[0]
        tied = [slug for score, slug, _ in scored[1:] if score == best_score]
        return {
            "slug": best_slug,
            "title": self.roles[best_slug]["title"],
            "confidence": round(min(best_score / 6.0, 1.0), 2),
            "evidence": ", ".join(hits[:3]),
            "tied_with": tied,
            "reason": f"matched on: {', '.join(hits[:3])}",
        }


# ---------------------------------------------------- careers page check
def careers_check(roles: dict[str, dict], output_root: Path, refresh: bool = False) -> dict:
    """Compare roles.yaml with the live careers page (cached for 6 hours).

    Returns {checked_at, missing_rubric: [{slug, title, url}], not_on_site: [slug],
    error?}. Never raises: the careers page being down must not stop screening.
    """
    cache = Path(output_root) / CAREERS_CACHE_NAME
    jobs = None
    checked_at = None
    if not refresh and cache.is_file():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - cached.get("fetched", 0) < CAREERS_CACHE_TTL_S:
                jobs, checked_at = cached["jobs"], cached.get("fetched_at")
        except (OSError, json.JSONDecodeError, KeyError):
            jobs = None
    if jobs is None:
        try:
            from job_sync import JOBS_INDEX_URL, list_jobs
            if not JOBS_INDEX_URL:
                return {"checked_at": None, "missing_rubric": [], "not_on_site": [],
                        "error": "careers page check is off (JOBS_INDEX_URL is empty)"}
            jobs = list_jobs()
            checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"fetched": time.time(), "fetched_at": checked_at,
                                         "jobs": jobs}, indent=1), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log.warning("careers page check failed: %s", exc)
            return {"checked_at": None, "missing_rubric": [], "not_on_site": [], "error": str(exc)}
    live = {j["slug"]: j for j in jobs}
    open_slugs = {s for s, r in roles.items() if r["status"] != "closed"}
    return {
        "checked_at": checked_at,
        "missing_rubric": [{"slug": s, "title": j.get("title", s), "url": j.get("url", "")}
                           for s, j in live.items() if s not in roles],
        "not_on_site": sorted(open_slugs - set(live)),
    }
