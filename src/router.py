"""Route resume files into shortlist/rejected folders and write scorecards."""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from parser import clean_filename
from scoring import Evaluation

log = logging.getLogger("resume-agent")


def route(evaluation: Evaluation, paths: dict, copy_mode: bool = True, write_feedback: bool = True) -> Path | None:
    """Copy/move resume + write a .md scorecard. Returns destination path."""
    src = Path(evaluation.candidate.file)
    if not src.is_file():
        log.warning("source file missing, skipping routing: %s", src)
        return None

    dest_dir = Path(paths["shortlist_dir"]) if evaluation.decision == "SHORTLIST" else Path(paths["reject_dir"])
    dest_dir.mkdir(parents=True, exist_ok=True)

    prefix = "PASS" if evaluation.decision == "SHORTLIST" else "FAIL"
    base = f"{prefix}_{evaluation.total_score:05.1f}_{clean_filename(src.name)}"
    dest = dest_dir / base
    suffix = src.suffix.lower()
    if suffix and not dest.suffix:
        dest = dest.with_suffix(suffix)

    op = shutil.copy2 if copy_mode else shutil.move
    op(src, dest)
    log.info("routed %s -> %s (%s)", src.name, dest, evaluation.decision)

    if write_feedback:
        scorecard = dest.with_suffix(".scorecard.md")
        scorecard.write_text(render_scorecard(evaluation), encoding="utf-8")
    return dest


def render_scorecard(ev: Evaluation) -> str:
    c = ev.candidate
    lines = [
        f"# Candidate Scorecard — {c.name}",
        "",
        f"- **File:** `{Path(c.file).name}`",
        f"- **Email:** {c.email or '—'}",
        f"- **Phone:** {c.phone or '—'}",
        f"- **Location:** {c.location or '—'}",
        f"- **Experience:** {c.total_experience_years:.1f} years",
        f"- **Highest role:** {c.max_job_title or '—'}",
        f"- **Education level:** {c.max_education_level}/5" + (f" ({', '.join(c.fields_of_study)})" if c.fields_of_study else ""),
        "",
        "## Decision",
        "",
        f"**{ev.decision}** — Total score **{ev.total_score}/100**",
        "",
        "| Component | Weight | Score |",
        "|---|---|---|",
        f"| Skills | 40% | {ev.score.skills_score} |",
        f"| Experience | 25% | {ev.score.experience_score} |",
        f"| Education | 15% | {ev.score.education_score} |",
        f"| Keywords | 10% | {ev.score.keyword_score} |",
        f"| Resume quality | 10% | {ev.score.quality_score} |",
        f"| **Total** | 100% | **{ev.total_score}** |",
        "",
        "## Skills detail",
        "",
        f"- Matched required ({len(ev.matched_required)}): {', '.join(ev.matched_required) or '—'}",
        f"- Missing required ({len(ev.missing_required)}): {', '.join(ev.missing_required) or '—'}",
        f"- Matched preferred ({len(ev.matched_preferred)}): {', '.join(ev.matched_preferred) or '—'}",
        f"- All detected skills ({len(c.skills)}): {', '.join(c.skills) or '—'}",
        "",
        "## Reasons",
        "",
    ]
    lines += [f"- {r}" for r in ev.reasons]
    return "\n".join(lines) + "\n"


def write_summary_report(evaluations: list[Evaluation], job: dict, report_path: Path) -> None:
    """Aggregate markdown report across all processed resumes."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    shortlisted = [e for e in evaluations if e.decision == "SHORTLIST"]
    rejected = [e for e in evaluations if e.decision == "REJECT"]
    ordered = sorted(evaluations, key=lambda e: e.total_score, reverse=True)

    lines = [
        "# Resume Screening Summary Report",
        "",
        f"**Position:** {job.get('title', 'Untitled')} — {job.get('department', '')}",
        f"**Generated:** {_timestamp()}",
        "",
        f"- Resumes processed: **{len(evaluations)}**",
        f"- Shortlisted (next round): **{len(shortlisted)}**",
        f"- Rejected: **{len(rejected)}**",
        "",
        "## Ranking",
        "",
        "| Rank | Candidate | Score | Experience | Required skills | Decision |",
        "|---|---|---|---|---|---|",
    ]
    for i, ev in enumerate(ordered, start=1):
        req = f"{len(ev.matched_required)}/{len(ev.matched_required) + len(ev.missing_required)}"
        lines.append(
            f"| {i} | {ev.candidate.name} | {ev.total_score} | "
            f"{ev.candidate.total_experience_years:.1f}y | {req} | {ev.decision} |"
        )

    lines += ["", "## Shortlisted candidates", ""]
    if shortlisted:
        for ev in sorted(shortlisted, key=lambda e: e.total_score, reverse=True):
            lines.append(f"### {ev.candidate.name} — {ev.total_score}/100")
            lines.append(f"- Email: {ev.candidate.email or '—'} | Experience: {ev.candidate.total_experience_years:.1f}y")
            lines.append(f"- Matched required: {', '.join(ev.matched_required) or '—'}")
            lines.append(f"- Preferred hits: {', '.join(ev.matched_preferred) or '—'}")
            lines.append("")
    else:
        lines += ["_No candidates met the cutoff._", ""]

    lines += ["## Rejected candidates", ""]
    if rejected:
        for ev in sorted(rejected, key=lambda e: e.total_score, reverse=True):
            reasons = next((r for r in ev.reasons if r.startswith(("failed", "score"))), ev.reasons[0] if ev.reasons else "")
            lines.append(f"- **{ev.candidate.name}** ({ev.total_score}): {reasons}")
    else:
        lines += ["_None._"]

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("summary report written to %s", report_path)


def _timestamp() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
