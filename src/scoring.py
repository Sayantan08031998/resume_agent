"""Score a candidate against job requirements and decide shortlist/reject."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from candidate import Candidate


DEFAULT_WEIGHTS = {"skills": 0.40, "experience": 0.25, "education": 0.15, "keywords": 0.10, "overall_quality": 0.10}


@dataclass
class ScoreBreakdown:
    skills_score: float = 0.0        # 0-100
    experience_score: float = 0.0
    education_score: float = 0.0
    keyword_score: float = 0.0
    quality_score: float = 0.0
    hard_rule_failures: list[str] = field(default_factory=list)
    weights: dict = field(default_factory=dict)

    def total_with(self, weights: dict) -> float:
        """Weighted total; missing keys fall back to defaults, then normalize."""
        w = {**DEFAULT_WEIGHTS, **{k: v for k, v in weights.items() if k in DEFAULT_WEIGHTS}}
        total_sum = sum(w.values())
        if total_sum <= 0:
            w, total_sum = DEFAULT_WEIGHTS, 1.0
        return round(
            self.skills_score * (w["skills"] / total_sum)
            + self.experience_score * (w["experience"] / total_sum)
            + self.education_score * (w["education"] / total_sum)
            + self.keyword_score * (w["keywords"] / total_sum)
            + self.quality_score * (w["overall_quality"] / total_sum),
            1,
        )


@dataclass
class Evaluation:
    candidate: Candidate
    score: ScoreBreakdown
    total_score: float
    matched_required: list[str]
    missing_required: list[str]
    matched_preferred: list[str]
    decision: str                     # "SHORTLIST" | "REJECT"
    reasons: list[str]
    target_role: str = ""             # role this CV was scored against


def evaluate(candidate: Candidate, job: dict, weights: dict, thresholds: dict, hard_rules: dict) -> Evaluation:
    required: list[str] = job.get("required_skills", [])
    preferred: list[str] = job.get("preferred_skills", [])
    cand_skills = set(candidate.skills)

    matched_required = [s for s in required if s in cand_skills]
    missing_required = [s for s in required if s not in cand_skills]
    matched_preferred = [s for s in preferred if s in cand_skills]

    # ---------------- skills (40%) ----------------
    if required:
        req_ratio = len(matched_required) / len(required)
    else:
        req_ratio = 1.0
    pref_ratio = (len(matched_preferred) / len(preferred)) if preferred else 0.0
    skills_score = round(req_ratio * 80 + min(pref_ratio, 1.0) * 20, 1)

    # -------------- experience (25%) ----------------
    min_years = float(job.get("min_years_experience", 0))
    pref_years = float(job.get("preferred_years_experience", min_years))
    years = candidate.total_experience_years
    if years >= pref_years:
        experience_score = 100.0
    elif years >= min_years:
        # linear between min and preferred
        span = max(pref_years - min_years, 0.001)
        experience_score = round(70 + 30 * (years - min_years) / span, 1)
    elif years >= min_years * 0.6:
        experience_score = round(50 + 20 * (years / max(min_years, 0.001)), 1)
    else:
        experience_score = round(max(10.0, 25 * (years / max(min_years, 0.001))), 1)

    # seniority alignment bonus/penalty is folded into experience
    wanted = {"junior": 1, "mid": 2, "senior": 4, "lead": 5, "staff": 6, "principal": 7}.get(
        str(job.get("seniority", "mid")).lower(), 2
    )
    delta = candidate.seniority_level - wanted
    if abs(delta) >= 3:
        experience_score = round(max(experience_score - 15, 0), 1)
    elif delta == 0:
        experience_score = round(min(experience_score + 5, 100), 1)

    # -------------- education (15%) ----------------
    level_map = {"high_school": 1, "associate": 2, "bachelor": 3, "master": 4, "doctorate": 5}
    need_level = level_map.get(str(job.get("education_level", "bachelor")).lower(), 3)
    got_level = candidate.max_education_level
    if got_level >= need_level:
        education_score = 90.0
    elif got_level == need_level - 1:
        education_score = 65.0
    elif got_level > 0:
        education_score = 40.0
    else:
        education_score = 0.0
    wanted_fields = {f.lower() for f in job.get("fields_of_study", [])}
    got_fields = {f.lower() for f in candidate.fields_of_study}
    if wanted_fields:
        if got_fields & wanted_fields:
            education_score = min(education_score + 10, 100)
        elif got_fields:
            education_score = max(education_score - 10, 0)

    # -------------- keywords (10%) ----------------
    domain_keywords: list[str] = job.get("domain_keywords", [])
    if domain_keywords:
        text = " " + " ".join(candidate.sections.values()).lower() + " " + candidate.raw_text.lower()
        # whole words only: "api" must not count inside "rapid"
        hits = sum(1 for kw in domain_keywords
                   if re.search(r"(?<![a-z0-9])" + re.escape(kw.lower()) + r"(?![a-z0-9])", text))
        keyword_score = round(hits / len(domain_keywords) * 100, 1)
    else:
        keyword_score = 0.0

    # -------------- quality (10%) ----------------
    quality = 0.0
    if candidate.email:
        quality += 25
    if candidate.phone:
        quality += 15
    if candidate.name != "Unknown":
        quality += 10
    if "experience" in candidate.sections:
        quality += 15
    if "education" in candidate.sections:
        quality += 10
    if "skills" in candidate.sections:
        quality += 15
    if candidate.word_count >= 200:
        quality += 10
    quality_score = round(min(quality, 100), 1)

    breakdown = ScoreBreakdown(
        skills_score=skills_score,
        experience_score=experience_score,
        education_score=education_score,
        keyword_score=keyword_score,
        quality_score=quality_score,
        weights=weights,
    )
    total = breakdown.total_with(weights)

    # ---------------- hard rules ----------------
    failures: list[str] = []
    missing_must = [s for s in job.get("must_have_skills", []) if s not in cand_skills]
    if missing_must:
        failures.append("missing must-have skill(s): " + ", ".join(missing_must))
    if hard_rules.get("require_contact_email", True) and not candidate.email:
        failures.append("no contact email found")
    if hard_rules.get("require_any_education", True) and candidate.max_education_level == 0:
        failures.append("no recognizable education entry")
    if years < float(thresholds.get("min_years_experience", 0)):
        failures.append(f"experience below floor ({years:.1f}y)")
    if req_ratio < float(thresholds.get("min_skill_match_ratio", 0)):
        failures.append(f"required-skill coverage {req_ratio:.0%} below floor")

    # ---------------- decision ----------------
    cutoff = float(thresholds.get("shortlist_score", 60))
    reasons: list[str] = []
    if failures:
        decision = "REJECT"
        reasons.append("failed hard rules: " + "; ".join(failures))
    elif total >= cutoff:
        decision = "SHORTLIST"
        reasons.append(f"score {total} >= cutoff {cutoff}")
    else:
        decision = "REJECT"
        reasons.append(f"score {total} < cutoff {cutoff}")

    if missing_required:
        reasons.append("missing required skills: " + ", ".join(missing_required))
    if matched_required:
        reasons.append("matched required skills: " + ", ".join(matched_required))

    return Evaluation(
        candidate=candidate,
        score=breakdown,
        total_score=total,
        matched_required=matched_required,
        missing_required=missing_required,
        matched_preferred=matched_preferred,
        decision=decision,
        reasons=reasons,
        target_role=str(job.get("title", "")),
    )
