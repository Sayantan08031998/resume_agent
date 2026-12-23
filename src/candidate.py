"""Extract structured candidate data from raw resume text."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from parser import normalize_text, split_sections
from skills_db import match_skills

# ----------------------------------------------------------------- contact
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
PHONE_RE = re.compile(
    r"(?:\+?\d{1,3}[\s\-]?)?"                      # country code
    r"(?:\(?\d{2,5}\)?[\s\-]?)\d{2,5}[\s\-]?\d{3,5}"  # flexible IN/US/EU grouping
)
LINKEDIN_RE = re.compile(r"(?:linkedin\.com|lnkd\.in)/[a-zA-Z0-9\-_%/]+", re.I)
GITHUB_RE = re.compile(r"(?:github\.com|gitlab\.com)/[a-zA-Z0-9\-_%/]+", re.I)
URL_RE = re.compile(r"https?://[^\s)>\]]+")
LOCATION_RE = re.compile(
    r"\b(?:Bangalore|Bengaluru|Mumbai|Delhi|New Delhi|Noida|Gurgaon|Gurugram|Hyderabad|Chennai|Pune|Kolkata|Ahmedabad|Jaipur|Indore|Remote)\b",
    re.I,
)

# ------------------------------------------------------------- experience
# "3+ years", "3.5 yrs of experience", "experience: 7 years"
YEARS_EXPLICIT_RE = re.compile(
    r"(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years?|yrs?\.?)\s+(?:of\s+)?(?:total\s+)?(?:work\s+|professional\s+|industry\s+)?experience",
    re.I,
)
# Date ranges: "Jan 2020 - Present", "06/2018 – 2021", "2019–2022"
DATE_RANGE_RE = re.compile(
    r"((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d{4}|\d{1,2}/\d{4}|\d{4})\s*[-–—to]{1,3}\s*"
    r"(present|current|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d{4}|\d{1,2}/\d{4}|\d{4})",
    re.I,
)
SENIORITY_TITLES = {
    "intern": 0, "trainee": 0, "junior": 1, "associate": 2, "engineer": 2,
    "developer": 2, "analyst": 2, "consultant": 3, "senior": 4, "lead": 5,
    "manager": 5, "staff": 6, "principal": 7, "architect": 6, "director": 7,
}
DEGREE_LEVELS = {
    "high school": 1, "secondary": 1, "diploma": 2, "associate": 2,
    "bachelor": 3, "bachelors": 3, "b.tech": 3, "btech": 3, "b.e": 3, "be": 3,
    "bsc": 3, "b.sc": 3, "ba": 3, "bca": 3, "b.com": 3, "undergraduate": 3,
    "master": 4, "masters": 4, "m.tech": 4, "mtech": 4, "m.e": 4, "me": 4,
    "msc": 4, "m.sc": 4, "ma": 4, "mba": 4, "mca": 4, "postgraduate": 4,
    "phd": 5, "ph.d": 5, "doctorate": 5, "doctoral": 5, "post doc": 5, "postdoc": 5,
}
FIELD_KEYWORDS = [
    "computer science", "software engineering", "information technology",
    "computer engineering", "data science", "artificial intelligence", "machine learning",
    "cybersecurity", "cyber security", "information security", "computational linguistics",
    "information science", "linguistics", "electronics", "electrical",
    "mechanical", "civil", "mathematics", "statistics", "physics", "chemistry",
    "biology", "business administration", "commerce", "finance", "economics",
    "accounting", "marketing", "human resources", "arts", "psychology",
    "communications", "journalism", "law", "medicine", "nursing", "pharmacy",
]


@dataclass
class Candidate:
    file: str
    name: str = "Unknown"
    email: str = ""
    phone: str = ""
    linkedin: str = ""
    github: str = ""
    location: str = ""
    total_experience_years: float = 0.0
    max_job_title: str = ""
    seniority_level: int = 0
    education_entries: list[dict] = field(default_factory=list)
    max_education_level: int = 0
    fields_of_study: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    sections: dict[str, str] = field(default_factory=dict)
    raw_text: str = ""
    word_count: int = 0

    @property
    def has_contact_info(self) -> bool:
        return bool(self.email or self.phone)


def extract_candidate(path_name: str, raw_text: str) -> Candidate:
    sections = split_sections(raw_text)
    normalized_full = normalize_text(raw_text)
    header = sections.get("header", "")

    cand = Candidate(file=path_name, raw_text=raw_text, sections=sections)
    cand.word_count = len(raw_text.split())

    # ---- name: first non-contact line of the header ------------------
    for line in header.splitlines():
        clean = line.strip().strip("#").strip()
        if not clean or EMAIL_RE.search(clean) or PHONE_RE.search(clean):
            continue
        if URL_RE.search(clean) or LOCATION_RE.search(clean):
            continue
        words = clean.split()
        if 1 <= len(words) <= 5 and all(w.replace(".", "").isalpha() or w in {"kumar", "md."} for w in words):
            cand.name = clean.title()
            break

    cand.email = (EMAIL_RE.search(raw_text).group(0) if EMAIL_RE.search(raw_text) else "")
    phone_match = PHONE_RE.search(raw_text)
    cand.phone = phone_match.group(0).strip() if phone_match else ""
    cand.linkedin = (m.group(0) if (m := LINKEDIN_RE.search(raw_text)) else "")
    cand.github = (m.group(0) if (m := GITHUB_RE.search(raw_text)) else "")
    loc = LOCATION_RE.search(raw_text)
    cand.location = loc.group(0).title() if loc else ""

    # ---- experience ---------------------------------------------------
    exp_text = normalize_text(sections.get("experience", "") + " " + sections.get("header", ""))
    cand.total_experience_years = _estimate_years(exp_text, raw_text)

    # job titles: lines that look like "Senior Engineer | Company" etc.
    title_pattern = re.compile(
        r"\b(intern|trainee|junior|associate|senior|lead|staff|principal|architect|manager|director|"
        r"engineer|developer|analyst|consultant|scientist|specialist|administrator|designer)\b",
        re.I,
    )
    best_title = ""
    best_level = -1
    for line in sections.get("experience", "").splitlines():
        if title_pattern.search(line):
            level = max((lvl for t, lvl in SENIORITY_TITLES.items() if re.search(rf"\b{t}\b", line, re.I)), default=-1)
            if level > best_level:
                best_level = level
                best_title = line.strip()[:80]
    cand.max_job_title = best_title
    cand.seniority_level = max(best_level, 0)

    # ---- education -----------------------------------------------------
    edu_text = sections.get("education", "")
    for line in edu_text.splitlines():
        line_n = normalize_text(line)
        if not line_n:
            continue
        level = max((lvl for deg, lvl in DEGREE_LEVELS.items() if deg in line_n), default=0)
        field_hit = next((f for f in FIELD_KEYWORDS if f in line_n), "")
        year_m = re.search(r"\b(19|20)\d{2}\b", line)
        if level or field_hit:
            cand.education_entries.append({
                "level": level,
                "field": field_hit,
                "year": year_m.group(0) if year_m else "",
                "line": line.strip()[:120],
            })
    cand.max_education_level = max([e["level"] for e in cand.education_entries], default=0)
    cand.fields_of_study = sorted({e["field"] for e in cand.education_entries if e["field"]})

    # ---- skills ---------------------------------------------------------
    skill_text = normalized_full
    cand.skills = match_skills(skill_text)

    return cand


def _estimate_years(exp_text: str, raw_text: str) -> float:
    """Best-of: explicit 'X years of experience' vs. date-range span."""
    years = 0.0
    for m in YEARS_EXPLICIT_RE.finditer(raw_text):
        try:
            years = max(years, float(m.group(1)))
        except ValueError:
            pass

    span_months = 0
    today = date.today()
    for m in DATE_RANGE_RE.finditer(raw_text):
        start = _parse_point(m.group(1))
        end = _parse_point(m.group(2))
        if start is None:
            continue
        if end is None:
            end = (today.year, today.month)
        months = (end[0] - start[0]) * 12 + (end[1] - start[1])
        if 0 < months <= 12 * 40:
            span_months = max(span_months, months)

    span_years = round(span_months / 12, 1)
    return max(years, span_years)


def _parse_point(token: str) -> Optional[tuple[int, int]]:
    token = token.strip().lower()
    if token in ("present", "current"):
        return None  # handled by caller as today
    month_names = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    m = re.match(r"([a-z]+)\.?\s*(\d{4})", token)
    if m:
        mon = month_names.index(m.group(1)[:3]) + 1 if m.group(1)[:3] in month_names else 1
        return int(m.group(2)), mon
    m = re.match(r"(\d{1,2})/(\d{4})", token)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.match(r"^(\d{4})$", token)
    if m:
        return int(m.group(1)), 1
    return None
