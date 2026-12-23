"""Generate a visual analysis report: charts (PNG) + executive summary.

Outputs to output/report/:
  - score_distribution.png   histogram of total scores with cutoff line
  - component_breakdown.png  stacked bars of weighted component scores
  - skill_gap.png            bar chart of required-skill coverage
  - experience_vs_score.png  scatter of experience vs score by decision
  - radar chart of top candidates
  - report.html              single-file report embedding all charts
"""
from __future__ import annotations

import base64
import logging
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # headless
import matplotlib.pyplot as plt  # noqa: E402

from scoring import Evaluation  # noqa: E402

log = logging.getLogger("resume-agent")

# consistent palette
C_PASS = "#16a34a"   # green
C_FAIL = "#dc2626"   # red
C_ACCENT = "#2563eb" # blue
C_MUTED = "#94a3b8"  # grey


def generate_visual_report(evaluations: list[Evaluation], job: dict, out_dir: Path,
                           cutoff: float = 60) -> Path:
    """Create all charts + a self-contained HTML report. Returns report path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if not evaluations:
        log.warning("no evaluations; skipping visual report")
        return out_dir / "report.html"

    shortlisted = [e for e in evaluations if e.decision == "SHORTLIST"]
    rejected = [e for e in evaluations if e.decision == "REJECT"]

    # one cutoff line only makes sense when every CV was judged on one role
    show_cutoff = not job.get("multi_role")
    _chart_score_distribution(evaluations, cutoff, out_dir, show_cutoff)
    _chart_component_breakdown(evaluations, out_dir)
    _chart_skill_gap(evaluations, job, out_dir)
    _chart_experience_scatter(evaluations, cutoff, out_dir, show_cutoff)
    _chart_radar_top(shortlisted or evaluations, job, out_dir)

    html = _build_html(evaluations, shortlisted, rejected, job, cutoff, out_dir)
    report_path = out_dir / "report.html"
    report_path.write_text(html, encoding="utf-8")
    log.info("visual report written to %s", report_path)
    return report_path


# --------------------------------------------------------------- charts
def _names(evaluations: list[Evaluation]) -> list[str]:
    seen: dict[str, int] = {}
    names = []
    for e in evaluations:
        base = e.candidate.name
        n = seen.get(base, 0)
        seen[base] = n + 1
        names.append(base if n == 0 else f"{base} ({n + 1})")
    return names


def _chart_score_distribution(evaluations: list[Evaluation], cutoff: float, out_dir: Path,
                              show_cutoff: bool = True) -> None:
    fig, ax = plt.subplots(figsize=(8, 4.5))
    bins = range(0, 105, 10)
    # colour by the actual decision: a hard-rule reject can score above the cutoff
    ax.hist([e.total_score for e in evaluations if e.decision == "SHORTLIST"], bins=bins,
            color=C_PASS, alpha=0.75, label="Shortlisted", edgecolor="white")
    ax.hist([e.total_score for e in evaluations if e.decision != "SHORTLIST"], bins=bins,
            color=C_FAIL, alpha=0.75, label="Rejected", edgecolor="white")
    if show_cutoff:
        ax.axvline(cutoff, color=C_ACCENT, linestyle="--", linewidth=2, label=f"Cutoff = {cutoff:.0f}")
    ax.set_xlabel("Total score (0–100)")
    ax.set_ylabel("Candidates")
    ax.set_title("Score distribution")
    ax.legend(frameon=False)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_dir / "score_distribution.png", dpi=140)
    plt.close(fig)


def _chart_component_breakdown(evaluations: list[Evaluation], out_dir: Path) -> None:
    ordered = sorted(evaluations, key=lambda e: e.total_score, reverse=True)
    names = _names(ordered)
    comps = [
        ("Skills", [e.score.skills_score * 0.40 for e in ordered], "#2563eb"),
        ("Experience", [e.score.experience_score * 0.25 for e in ordered], "#0891b2"),
        ("Education", [e.score.education_score * 0.15 for e in ordered], "#7c3aed"),
        ("Keywords", [e.score.keyword_score * 0.10 for e in ordered], "#d97706"),
        ("Quality", [e.score.quality_score * 0.10 for e in ordered], "#65a30d"),
    ]
    fig, ax = plt.subplots(figsize=(max(8, len(ordered) * 0.9), 4.8))
    bottom = [0.0] * len(ordered)
    for label, values, color in comps:
        ax.bar(names, values, bottom=bottom, label=label, color=color, width=0.62, edgecolor="white")
        bottom = [b + v for b, v in zip(bottom, values)]
    for i, e in enumerate(ordered):
        ax.text(i, e.total_score + 1.5, f"{e.total_score:.0f}", ha="center", fontsize=9, fontweight="bold")
    ax.axhline(60, color="#111827", linestyle="--", linewidth=1.2, alpha=0.6)
    ax.set_ylabel("Weighted contribution")
    ax.set_title("Score composition per candidate")
    ax.set_ylim(0, 108)
    plt.xticks(rotation=30, ha="right", fontsize=9)
    ax.legend(frameon=False, ncol=5, loc="upper center", bbox_to_anchor=(0.5, -0.28), fontsize=8)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_dir / "component_breakdown.png", dpi=140)
    plt.close(fig)


def _chart_skill_gap(evaluations: list[Evaluation], job: dict, out_dir: Path) -> None:
    # coverage among the candidates whose own role requires the skill, so
    # CVs scored against different roles can share one chart
    have: dict[str, int] = {}
    need: dict[str, int] = {}
    for e in evaluations:
        for skill in e.matched_required + e.missing_required:
            need[skill] = need.get(skill, 0) + 1
        for skill in e.matched_required:
            have[skill] = have.get(skill, 0) + 1
    if not need:
        need = {skill: len(evaluations) for skill in job.get("required_skills", [])}
    total = max(len(evaluations), 1)
    skills_sorted = sorted(need, key=lambda s: have.get(s, 0) / max(need[s], 1))[:15]
    pct = [have.get(s, 0) / max(need[s], 1) * 100 for s in skills_sorted]
    if not skills_sorted:
        skills_sorted, pct = ["(no required skills)"], [0.0]

    fig, ax = plt.subplots(figsize=(8, max(3.5, len(skills_sorted) * 0.5)))
    bars = ax.barh(skills_sorted, pct, color=[C_PASS if p >= 50 else C_FAIL for p in pct],
                   edgecolor="white")
    for bar, p in zip(bars, pct):
        ax.text(bar.get_width() + 1.5, bar.get_y() + bar.get_height() / 2,
                f"{p:.0f}%", va="center", fontsize=9)
    ax.set_xlabel("% of candidates with this skill")
    ax.set_title(f"Required-skill coverage (n={total}; % of candidates whose role requires it)")
    ax.set_xlim(0, 112)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_dir / "skill_gap.png", dpi=140)
    plt.close(fig)


def _chart_experience_scatter(evaluations: list[Evaluation], cutoff: float, out_dir: Path,
                              show_cutoff: bool = True) -> None:
    fig, ax = plt.subplots(figsize=(7, 4.5))
    for decision, color, label in (("SHORTLIST", C_PASS, "Shortlisted"), ("REJECT", C_FAIL, "Rejected")):
        xs = [e.candidate.total_experience_years for e in evaluations if e.decision == decision]
        ys = [e.total_score for e in evaluations if e.decision == decision]
        if xs:
            ax.scatter(xs, ys, s=90, color=color, alpha=0.8, edgecolor="white", label=label, zorder=3)
    for e in evaluations:
        ax.annotate(e.candidate.name.split()[0], (e.candidate.total_experience_years, e.total_score),
                    xytext=(6, 4), textcoords="offset points", fontsize=8, color="#374151")
    if show_cutoff:
        ax.axhline(cutoff, color=C_ACCENT, linestyle="--", linewidth=1.5, label=f"Cutoff = {cutoff:.0f}")
    ax.set_xlabel("Years of experience")
    ax.set_ylabel("Total score")
    ax.set_title("Experience vs score")
    ax.legend(frameon=False)
    ax.grid(alpha=0.25, zorder=0)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_dir / "experience_vs_score.png", dpi=140)
    plt.close(fig)


def _chart_radar_top(evaluations: list[Evaluation], job: dict, out_dir: Path) -> None:
    top = sorted(evaluations, key=lambda e: e.total_score, reverse=True)[:5]
    if not top:
        return
    labels = ["Skills", "Experience", "Education", "Keywords", "Quality"]
    angles = [n / len(labels) * 2 * 3.14159 for n in range(len(labels))]
    angles += angles[:1]

    fig, ax = plt.subplots(figsize=(6, 6), subplot_kw={"projection": "polar"})
    palette = ["#2563eb", "#16a34a", "#d97706", "#7c3aed", "#dc2626"]
    for i, e in enumerate(top):
        values = [e.score.skills_score, e.score.experience_score, e.score.education_score,
                  e.score.keyword_score, e.score.quality_score]
        values += values[:1]
        ax.plot(angles, values, color=palette[i % len(palette)], linewidth=2,
                label=f"{e.candidate.name} ({e.total_score:.0f})")
        ax.fill(angles, values, color=palette[i % len(palette)], alpha=0.08)
    ax.set_xticks(angles[:-1])
    ax.set_xticklabels(labels, fontsize=10)
    ax.set_ylim(0, 100)
    ax.set_title("Top candidates — component profile", pad=24)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.06), frameon=False, fontsize=9)
    fig.tight_layout()
    fig.savefig(out_dir / "radar_top_candidates.png", dpi=140)
    plt.close(fig)


# ------------------------------------------------------------------ HTML
def _img64(path: Path) -> str:
    data = base64.b64encode(path.read_bytes()).decode()
    return f"data:image/png;base64,{data}"


def _build_html(evaluations, shortlisted, rejected, job, cutoff, out_dir) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    total = len(evaluations)
    avg = sum(e.total_score for e in evaluations) / max(total, 1)
    pass_rate = len(shortlisted) / max(total, 1) * 100

    # ---- narrative summary ------------------------------------------
    multi = bool(job.get("multi_role"))
    insights: list[str] = []
    if total == 0:
        insights.append("No resumes were processed.")
    else:
        insights.append(
            f"<b>{len(shortlisted)} of {total}</b> candidates ({pass_rate:.0f}%) were shortlisted "
            f"and move to the next round."
        )
        if shortlisted:
            best = max(shortlisted, key=lambda e: e.total_score)
            insights.append(
                f"<b>{best.candidate.name}</b> is the strongest fit at <b>{best.total_score:.0f}/100</b>, "
                f"matching {len(best.matched_required)}/{len(best.matched_required) + len(best.missing_required)} "
                f"required skills with {best.candidate.total_experience_years:.1f} years of experience."
            )
        missing_pool = {}
        for e in rejected:
            for s in e.missing_required:
                missing_pool[s] = missing_pool.get(s, 0) + 1
        if missing_pool:
            worst = sorted(missing_pool.items(), key=lambda kv: -kv[1])[:3]
            worst_s = ", ".join(f"<b>{s}</b> (missing in {n})" for s, n in worst)
            insights.append(f"Biggest skill gaps across the pool: {worst_s}.")
        if avg < cutoff and total > 1 and not multi:
            insights.append(
                "Average score is below cutoff — consider whether the requirement bar "
                "(required skills or experience floor) is set higher than the market offers."
            )
        # rejected on score alone (no hard-rule failure) and close to the cutoff
        near = [e for e in rejected
                if 0 < cutoff - e.total_score <= 10
                and not any(r.startswith("failed hard rules") for r in e.reasons)]
        if near:
            names = ", ".join(f"{e.candidate.name} ({e.total_score:.0f})" for e in near)
            insights.append(
                f"Borderline (within 10 pts of cutoff): {names} — worth a manual second look."
            )

    rows = ""
    for i, e in enumerate(sorted(evaluations, key=lambda x: x.total_score, reverse=True), 1):
        badge = "pass" if e.decision == "SHORTLIST" else "fail"
        reason = next((r for r in e.reasons if r.startswith(("failed", "score", "agent override"))), "")
        role_cell = f"<td class='sub'>{e.target_role or '—'}</td>" if multi else ""
        rows += (
            f"<tr><td>{i}</td><td><b>{e.candidate.name}</b><br>"
            f"<span class='sub'>{e.candidate.email or '—'}</span></td>{role_cell}"
            f"<td class='score'>{e.total_score:.1f}</td>"
            f"<td>{e.candidate.total_experience_years:.1f}y</td>"
            f"<td>{len(e.matched_required)}/{len(e.matched_required) + len(e.missing_required)}</td>"
            f"<td><span class='badge {badge}'>{e.decision}</span></td>"
            f"<td class='sub'>{reason}</td></tr>"
        )

    insight_html = "".join(f"<li>{t}</li>" for t in insights)

    role_section = ""
    if multi:
        per_role: dict[str, list] = {}
        for e in evaluations:
            per_role.setdefault(e.target_role or "—", []).append(e)
        role_rows = "".join(
            f"<tr><td><b>{role}</b></td><td>{len(es)}</td>"
            f"<td class='green'>{sum(e.decision == 'SHORTLIST' for e in es)}</td>"
            f"<td class='red'>{sum(e.decision != 'SHORTLIST' for e in es)}</td>"
            f"<td>{sum(e.total_score for e in es) / len(es):.1f}</td></tr>"
            for role, es in sorted(per_role.items()))
        role_section = (
            "<h2>By role</h2><table><tr><th>Role</th><th>Candidates</th><th>Shortlisted</th>"
            f"<th>Rejected</th><th>Avg score</th></tr>{role_rows}</table>")
    meta_cutoff = "Cutoff set per role" if multi else f"Cutoff {cutoff:.0f}/100"
    role_th = "<th>Role</th>" if multi else ""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Resume Analysis Report — {job.get('title', 'Position')}</title>
<style>
  body {{ font-family: -apple-system, 'Segoe UI', Roboto, sans-serif; margin: 0;
         background:#f1f5f9; color:#0f172a; }}
  .wrap {{ max-width: 1000px; margin: 0 auto; padding: 32px 20px 60px; }}
  h1 {{ font-size: 26px; margin-bottom: 4px; }}
  h2 {{ font-size: 18px; margin: 34px 0 12px; border-bottom: 2px solid #e2e8f0;
        padding-bottom: 6px; }}
  .meta {{ color:#64748b; font-size: 13px; }}
  .cards {{ display:flex; gap:14px; flex-wrap:wrap; margin-top:18px; }}
  .card {{ background:#fff; border-radius:12px; padding:16px 22px; flex:1; min-width:150px;
           box-shadow:0 1px 3px rgba(0,0,0,.08); }}
  .card .num {{ font-size:28px; font-weight:700; }}
  .card .lbl {{ font-size:12px; color:#64748b; text-transform:uppercase; letter-spacing:.05em; }}
  .green {{ color:{C_PASS}; }} .red {{ color:{C_FAIL}; }}
  img.chart {{ width:100%; background:#fff; border-radius:12px;
               box-shadow:0 1px 3px rgba(0,0,0,.08); margin-top:8px; }}
  table {{ border-collapse: collapse; width:100%; background:#fff; border-radius:12px;
           overflow:hidden; box-shadow:0 1px 3px rgba(0,0,0,.08); font-size:14px; }}
  th {{ background:#0f172a; color:#fff; text-align:left; padding:10px 12px; font-size:12px;
        text-transform:uppercase; letter-spacing:.04em; }}
  td {{ padding:10px 12px; border-bottom:1px solid #e2e8f0; vertical-align:top; }}
  tr:last-child td {{ border-bottom:none; }}
  .score {{ font-weight:700; font-size:16px; }}
  .badge {{ padding:3px 10px; border-radius:999px; font-size:11px; font-weight:700; }}
  .badge.pass {{ background:#dcfce7; color:#166534; }}
  .badge.fail {{ background:#fee2e2; color:#991b1b; }}
  .sub {{ color:#64748b; font-size:12px; }}
  ul.insights li {{ margin-bottom:8px; line-height:1.5; }}
  .panel {{ background:#fff; border-radius:12px; padding:18px 22px;
            box-shadow:0 1px 3px rgba(0,0,0,.08); }}
</style></head><body><div class="wrap">
<h1>Resume Analysis Report</h1>
<div class="meta">Position: <b>{job.get('title', '—')}</b> · {job.get('department', '')}
&nbsp;|&nbsp; Generated {now} &nbsp;|&nbsp; {meta_cutoff}</div>

<div class="cards">
  <div class="card"><div class="num">{total}</div><div class="lbl">Resumes processed</div></div>
  <div class="card"><div class="num green">{len(shortlisted)}</div><div class="lbl">Shortlisted</div></div>
  <div class="card"><div class="num red">{len(rejected)}</div><div class="lbl">Rejected</div></div>
  <div class="card"><div class="num">{avg:.1f}</div><div class="lbl">Average score</div></div>
  <div class="card"><div class="num">{pass_rate:.0f}%</div><div class="lbl">Pass rate</div></div>
</div>

<h2>Key takeaways</h2>
<div class="panel"><ul class="insights">{insight_html}</ul></div>
{role_section}

<h2>Score distribution</h2>
<img class="chart" src="{_img64(out_dir / 'score_distribution.png')}">

<h2>Score composition per candidate</h2>
<img class="chart" src="{_img64(out_dir / 'component_breakdown.png')}">

<h2>Required-skill coverage</h2>
<img class="chart" src="{_img64(out_dir / 'skill_gap.png')}">

<h2>Experience vs score</h2>
<img class="chart" src="{_img64(out_dir / 'experience_vs_score.png')}">

<h2>Top candidate profiles</h2>
<img class="chart" src="{_img64(out_dir / 'radar_top_candidates.png')}">

<h2>Candidate ranking</h2>
<table>
<tr><th>#</th><th>Candidate</th>{role_th}<th>Score</th><th>Exp</th><th>Req. skills</th>
<th>Decision</th><th>Main reason</th></tr>
{rows}
</table>

<p class="meta" style="margin-top:26px">Generated by Resume Analysis Agent ·
Scores: skills 40% · experience 25% · education 15% · keywords 10% · quality 10%</p>
</div></body></html>"""
