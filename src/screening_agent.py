"""The Resume Screening Agent: goal-driven loop over a tool registry.

Pipeline (deterministic engine) vs Agent:
  - The rule engine still computes ground-truth scores.
  - The AGENT decides *how* to get there: which parser to try, when to retry
    with a different strategy, whether evidence supports each skill credit,
    and audits its own scorecard before finalizing.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

import yaml

from agent_core import Goal, PlanStep, StepStatus, Trajectory, TOOL_REGISTRY, get_tool, tool
from candidate import extract_candidate
from stages import candidate_key
from alerts import clear as clear_alert, raise_alert
from email_bridge import INBOX_LOG_NAME
from email_bridge import (EmailConfigError, fetch_email_cvs, notify_hr,
                          notify_candidate_rejection)
from job_sync import sync_config
from parser import SUPPORTED_EXTENSIONS, ExtractionError, extract_text
from dedup import DuplicateRegistry, content_hash_of
from reasoner import HeuristicBrain, Judgment, LLMReasoner, ReviewFinding, get_reasoner
from role_askback import PendingRoles, parse_role_from_reply, role_question, send_role_question
from roles import RoleAssignments, RoleMatcher, open_roles, save_held_cvs
from router import route, write_summary_report
from scoring import evaluate

log = logging.getLogger("resume-agent")

BASE_DIR = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ context
class DuplicateSkipError(Exception):
    """Raised when a resume is byte-identical to one already processed."""


def _get_registry(ctx: RunContext) -> DuplicateRegistry:
    if ctx._registry is None:
        ctx._registry = DuplicateRegistry(ctx.paths["output_root"])
    return ctx._registry


# ------------------------------------------------------- candidate notices
NOTICES_NAME = ".notified_candidates.json"


def _load_notices(root: Path) -> dict:
    """Ledger of candidates already emailed a status update.

    Maps identity key (email/name) -> {"decision", "file", "at"} so a
    candidate is never sent the same status email twice, even across runs.
    """
    path = root / NOTICES_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, OSError, FileNotFoundError):
        pass
    return {}


def _save_notices(root: Path, notices: dict) -> None:
    path = root / NOTICES_NAME
    try:
        path.write_text(json.dumps(notices, indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("could not save candidate notices: %s", exc)


def record_notice(notices: dict, key: str, decision: str, file_name: str,
                  role: str, by: str) -> dict:
    """Note that a candidate was emailed. Keeps earlier emails in 'history'."""
    entry = {"decision": decision, "file": file_name, "role": role, "by": by,
             "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    prior = notices.get(key)
    history = []
    if prior:
        history = prior.get("history", []) + [
            {k: v for k, v in prior.items() if k != "history"}]
    if history:
        entry["history"] = history
    notices[key] = entry
    return entry


def notice_for_cv(notices: dict, key: str, file_name: str) -> tuple[Optional[dict], Optional[dict]]:
    """(email sent for this CV, latest email sent for an earlier CV of the same person).

    "Already emailed" goes by CV: a new application from someone who was
    emailed before can be emailed again, with a warning.
    """
    prior = notices.get(key) if key else None
    if not prior:
        return None, None
    entries = [{k: v for k, v in prior.items() if k != "history"}] + list(reversed(prior.get("history", [])))
    this = next((e for e in entries if e.get("file") == file_name), None)
    earlier = next((e for e in entries if e.get("file") != file_name), None)
    return this, earlier


def _notice_key(candidate: dict) -> str:
    return candidate_key(candidate)


class RunContext:
    """Shared mutable state for one agent run."""

    def __init__(self, cfg: dict, paths: dict, dry_run: bool = False):
        self.cfg = cfg
        self.paths = paths
        self.dry_run = dry_run
        self.reasoner = get_reasoner(cfg)
        self.files: list[Path] = []
        self.hashes: dict[str, str] = {}          # file -> content hash
        self.superseded: list[dict] = []           # new CV replacing older one
        self._registry: Optional[DuplicateRegistry] = None
        # per-CV role matching: each resume judged against ITS role's rubric
        self.roles: dict[str, dict] = {}             # slug -> rubric (roles.yaml)
        self.role_matcher: Optional[RoleMatcher] = None
        self.assignments: Optional[RoleAssignments] = None   # HR's manual picks
        self.job_bindings: dict[str, dict] = {}    # file -> {slug, title, ...}
        self.rubrics: dict[str, dict] = {}         # file -> rubric it was scored with
        self.file_thresholds: dict[str, dict] = {}  # file -> thresholds (role overrides)
        self.review_flags: dict[str, str] = {}     # file -> why HR should check it
        self.routed: dict[str, str] = {}           # file -> routed copy (relative path)
        self.duplicates: dict[str, str] = {}       # file -> earlier file with the same CV
        self.email_subjects: dict[str, str] = {}   # file -> subject it arrived with
        # role-less CVs: held for HR (or asked by email when enabled)
        self.pending_roles: Optional[PendingRoles] = None
        self.held: dict[str, dict] = {}            # file -> hold info (this run)
        self.file_paths: dict[str, Path] = {}   # file name -> full path
        self.parsed: dict[str, str] = {}          # file -> raw text
        self.candidates: dict[str, object] = {}
        self.evaluations: dict[str, object] = {}
        self.judgments: dict[str, list[Judgment]] = {}
        self.findings: dict[str, list[ReviewFinding]] = {}
        self.adjusted_scores: dict[str, float] = {}
        self.final_decisions: dict[str, str] = {}
        self.ocr_used: set[str] = set()
        # email bridge availability (credentials file present)
        self.email_enabled = False
        try:
            from email_bridge import load_email_config
            load_email_config()   # raises if missing/malformed
            self.email_enabled = True
        except EmailConfigError:
            log.info("email bridge disabled — no email_config.json")

    @property
    def multi_role(self) -> bool:
        return bool(self.roles)

    @property
    def llm_mode(self) -> bool:
        from reasoner import LLMReasoner
        return isinstance(self.reasoner, LLMReasoner)


# -------------------------------------------------------------------- tools
@tool("discover_resumes")
def discover_resumes(ctx: RunContext, input_dir: str = "") -> dict:
    folder = Path(input_dir) if input_dir else ctx.paths["input_dir"]
    files = [
        p for p in sorted(folder.rglob("*"))
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
        and not p.name.startswith(("~$", ".", "_"))
    ]
    ctx.files = files
    for f in files:
        ctx.file_paths[f.name] = f
    return {"count": len(files), "files": [f.name for f in files]}


@tool("parse_resume")
def parse_resume(ctx: RunContext, path_str: str, strategy: str = "auto") -> dict:
    """Extract text from one resume. strategy: auto | pypdf | pdfplumber | ocr

    DUPLICATE CHECK: content hash of extracted text is matched against the
    registry. Duplicates are skipped (already processed); updates (same
    candidate, changed content) supersede the older file.
    """
    path = Path(path_str)
    if strategy == "ocr":
        text = _ocr_pdf(path)
    else:
        text = extract_text(path)
    ctx.parsed[path.name] = text

    # ---- duplicate detection ------------------------------------------
    reg = _get_registry(ctx)
    h = content_hash_of(text)
    verdict = {"status": "new"}
    try:
        cand = ctx.candidates.get(path.name)
        name = cand.name if cand else ""
        email = cand.email if cand else ""
        verdict = reg.check(h, name, email)
    except Exception as exc:  # noqa: BLE001 — dedup must never break parsing
        log.warning("dedup check failed for %s: %s", path.name, exc)

    if verdict["status"] == "duplicate":
        ctx.duplicates[path.name] = verdict["of"]
        raise DuplicateSkipError(
            f"duplicate of {verdict['of']} ({verdict['reason']}) — already processed"
        )
    if verdict["status"] == "update":
        log.info("%s supersedes earlier CV %s (same candidate, new version)",
                 path.name, verdict["supersedes"])
        ctx.superseded.append({"new": path.name, "old": verdict["supersedes"]})

    ctx.hashes[path.name] = h
    return {"file": path.name, "chars": len(text), "strategy": strategy,
            "dedup": verdict["status"], "supersedes": verdict.get("supersedes")}


def _ocr_pdf(path: Path) -> str:
    """OCR fallback for scanned PDFs (pytesseract + pdf2image, if installed)."""
    try:
        import io

        import pytesseract
        from pdf2image import convert_from_path

        pages = convert_from_path(str(path), dpi=200)
        texts = [pytesseract.image_to_string(p) for p in pages]
        out = "\n".join(texts)
        ctx_ref = None  # stored by caller
        return out
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError(f"OCR unavailable/failed: {exc}") from exc


@tool("extract_profile")
def extract_profile(ctx: RunContext, file_name: str) -> dict:
    text = ctx.parsed[file_name]
    full_path = ctx.file_paths.get(file_name, Path(file_name))
    cand = extract_candidate(str(full_path), text)
    ctx.candidates[file_name] = cand
    return {"file": file_name, "name": cand.name, "skills_found": len(cand.skills),
            "experience_years": cand.total_experience_years}


def _hold(ctx: RunContext, file_name: str, kind: str, note: str, **extra) -> dict:
    """Park a CV for HR instead of scoring it against the wrong rubric.

    kind: "ask_sent"   - the candidate was emailed and asked which role
          "needs_role" - HR must assign a role (dashboard) before it is scored
    """
    info = {"status": "hold", "kind": kind, "note": note, **extra}
    ctx.held[file_name] = info
    return info


def _role_question_draft(ctx: RunContext, file_name: str, cand) -> Optional[str]:
    """Write the 'which role?' email as a draft for HR to send. Returns its path."""
    if ctx.dry_run or not cand.email:
        return None
    open_list = [r for r in ctx.roles.values() if r["status"] != "closed"]
    mail = role_question(cand.name, open_list, file_name, ctx.cfg.get("email_templates"))
    body = f"To: {cand.email}\nSubject: {mail['subject']}\n\n{mail['body']}"
    drafts = ctx.paths["output_root"] / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    path = drafts / f"ask_role_{Path(file_name).stem}.txt"
    path.write_text(body, encoding="utf-8")
    return f"drafts/{path.name}"


def _handle_roleless_cv(ctx: RunContext, file_name: str, cand) -> dict:
    """No role found in the CV: never guess. Either bind from the candidate's
    reply, or hold the CV for HR.

      • we asked before (HR's "Ask which role" button, or automatically):
        they replied with an open role → bind to it; replied with something
        else → hold for HR with what they said; no reply yet → hold, waiting
      • notifications.ask_candidate_for_role is true (off by default), email
        works and they have an address → email them, hold until they reply
        (at most 2 asks)
      • otherwise → hold for HR to assign a role, with the question written
        as a draft in output/drafts/ that HR can send
    """
    h = ctx.hashes.get(file_name, "")
    pending = ctx.pending_roles.get(h) if ctx.pending_roles else None
    ask_count = (pending or {}).get("ask_count", 0)
    open_list = [r for r in ctx.roles.values() if r["status"] != "closed"]

    # 1) we asked (HR's button or automatically): read their reply
    if pending and pending.get("sent") and not ctx.dry_run:
        who = pending.get("email") or cand.email
        reply = _find_role_reply(ctx, who, _asked_ts(pending)) if ctx.email_enabled else None
        if reply:
            parsed = parse_role_from_reply(reply["body"], open_list)
            if parsed["status"] == "matched":
                ctx.pending_roles.resolve(h)
                if ctx.assignments is not None:   # keep the answer if the CV is screened again
                    try:
                        ctx.assignments.set(file_name, parsed["slug"])
                    except Exception as exc:  # noqa: BLE001
                        log.warning("could not save the role for %s: %s", file_name, exc)
                log.info("%s replied with role '%s' — binding", who, parsed["title"])
                return {"slug": parsed["slug"], "title": parsed["title"], "confidence": 1.0,
                        "evidence": f"candidate replied: {parsed['evidence']}"}
            said = " ".join(reply["body"].split())[:160]
            return _hold(ctx, file_name, "needs_role",
                         f"the candidate replied but named no open role (\"{said}\") — assign a role",
                         ask_count=ask_count, asked_at=pending.get("asked_at"),
                         asked_by=pending.get("by", "agent"))
        auto_again = (time.time() - _asked_ts(pending) > 7 * 86400) and ask_count < 2
        if not (auto_again and ctx.cfg.get("notifications", {}).get("ask_candidate_for_role", False)):
            return _hold(ctx, file_name, "ask_sent",
                         f"asked {who} which role on {pending.get('asked_at', '?')[:10]}; "
                         "waiting for their reply", ask_count=ask_count,
                         asked_at=pending.get("asked_at"), asked_by=pending.get("by", "agent"))

    auto_ask = bool(ctx.cfg.get("notifications", {}).get("ask_candidate_for_role", False))
    if ask_count >= 2:
        return _hold(ctx, file_name, "needs_role",
                     f"no role in CV and no usable reply after {ask_count} emails — assign a role")
    if auto_ask and ctx.email_enabled and cand.email:
        if ctx.dry_run:
            return _hold(ctx, file_name, "ask_sent", "dry-run: would email the candidate for the role")
        try:
            sent = send_role_question(cand.email, cand.name, open_list, file_ref=file_name,
                                      custom=ctx.cfg.get("email_templates"))
        except Exception as exc:  # noqa: BLE001 — a failed ask must not score vs a wrong role
            sent = {"sent": False, "error": str(exc)}
        if sent.get("sent") and ctx.pending_roles:
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            ctx.pending_roles.set_asked(h, {
                "email": cand.email, "file": file_name, "ask_count": ask_count + 1,
                "asked_at": now, "sent": True, "by": "agent",
            })
            return _hold(ctx, file_name, "ask_sent",
                         f"asked {cand.email} which role (ask #{ask_count + 1})",
                         ask_count=ask_count + 1, asked_at=now, asked_by="agent")
        draft = _role_question_draft(ctx, file_name, cand)
        return _hold(ctx, file_name, "needs_role",
                     f"no role in CV; could not email the candidate ({sent.get('error', 'smtp')})"
                     " — assign a role", draft=draft)

    draft = _role_question_draft(ctx, file_name, cand)
    why = "no role in CV, file name or email subject — assign a role"
    if draft:
        why += " (or send the drafted question)"
    return _hold(ctx, file_name, "needs_role", why, draft=draft)


def _find_role_reply(ctx: RunContext, candidate_email: str, since_ts: float = 0.0) -> Optional[dict]:
    """Look for an inbox reply from this candidate answering the role question."""
    try:
        from role_askback import find_role_reply

        return find_role_reply(candidate_email, since_ts)
    except Exception as exc:  # noqa: BLE001 — reply lookup must never block
        log.warning("role-reply lookup failed: %s", exc)
        return None


def _asked_ts(pending: dict) -> float:
    try:
        return time.mktime(time.strptime(pending.get("asked_at", ""), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


def _rubric_and_thresholds(ctx: RunContext, slug: Optional[str]) -> tuple[dict, dict]:
    """The rubric and thresholds a CV is scored with: its role's, or config.job."""
    if slug and slug in ctx.roles:
        role = ctx.roles[slug]
        return role, {**ctx.cfg["thresholds"], **role["thresholds"]}
    return ctx.cfg["job"], dict(ctx.cfg["thresholds"])


@tool("score_candidate")
def score_candidate(ctx: RunContext, file_name: str) -> dict:
    """Score a candidate against the rubric of the role THEY applied for.

    Multi-role mode (roles.yaml has roles): HR's manual assignment wins, then
    detection. A tie between roles scores the CV against each tied role,
    keeps the best fit and flags it for HR review. No role at all → held.
    Single-job mode: every CV is scored against config.yaml's job.
    """
    cand = ctx.candidates[file_name]
    binding: dict = {"slug": None, "title": ctx.cfg["job"].get("title", ""), "confidence": None}
    candidates_slugs: list[str] = []

    if ctx.multi_role:
        assigned = ctx.assignments.get(file_name) if ctx.assignments else None
        if assigned and assigned in ctx.roles:
            binding = {"slug": assigned, "title": ctx.roles[assigned]["title"], "confidence": 1.0,
                       "evidence": "assigned by HR"}
            candidates_slugs = [assigned]
        else:
            detected = ctx.role_matcher.detect(
                cand.raw_text, email_subject=ctx.email_subjects.get(file_name, ""),
                file_name=file_name)
            if detected.get("slug"):
                binding = detected
                candidates_slugs = [detected["slug"]] + detected.get("tied_with", [])
            else:
                binding = _handle_roleless_cv(ctx, file_name, cand)
                if binding.get("status") == "hold":
                    return {"file": file_name, "score": None, "decision": "ON_HOLD",
                            "target_role": None, "note": binding["note"]}
                candidates_slugs = [binding["slug"]]

    # score against each candidate role; keep the best fit
    best = None
    for slug in candidates_slugs or [None]:
        rubric, thresholds = _rubric_and_thresholds(ctx, slug)
        ev = evaluate(cand, rubric, ctx.cfg["weights"], thresholds, ctx.cfg["hard_rules"])
        hard_failed = any(r.startswith("failed hard rules") for r in ev.reasons)
        key = (not hard_failed, ev.total_score)
        if best is None or key > best[0]:
            best = (key, slug, rubric, thresholds, ev)
    _, slug, rubric, thresholds, ev = best

    if len(candidates_slugs) > 1:
        others = [ctx.roles[s]["title"] for s in candidates_slugs if s != slug]
        binding = {**binding, "slug": slug, "title": ctx.roles[slug]["title"]}
        ctx.review_flags[file_name] = (
            f"CV fits more than one role equally ({', '.join([binding['title']] + others)}); "
            f"scored against each and kept the best fit — HR to confirm the role")
    if slug and ctx.roles.get(slug, {}).get("status") == "draft":
        ev.reasons.append("rubric for this role is still a draft — not yet approved by HR")

    ctx.job_bindings[file_name] = binding
    ctx.rubrics[file_name] = rubric
    ctx.file_thresholds[file_name] = thresholds
    if binding.get("slug"):
        ev.reasons.insert(0, f"judged against '{binding['title']}' "
                             f"({binding.get('evidence', 'signal')})")
    ctx.evaluations[file_name] = ev
    return {"file": file_name, "score": ev.total_score, "decision": ev.decision,
            "matched_required": ev.matched_required,
            "target_role": binding.get("title") or rubric.get("title")}


@tool("verify_evidence")
def verify_evidence(ctx: RunContext, file_name: str) -> dict:
    """AGENT-ONLY STEP: judge whether each credited skill has resume evidence."""
    cand = ctx.candidates[file_name]
    judgments: list[Judgment] = []

    # judge against the skills of the rubric this CV was scored with
    rubric = ctx.rubrics.get(file_name) or ctx.cfg["job"]

    # judge every required + preferred skill plus any matched skill
    skills_to_judge = list(dict.fromkeys(
        rubric.get("required_skills", [])
        + rubric.get("preferred_skills", [])
        + cand.skills[:12]
    ))

    # LLM reasoner: judge concurrently (5s/call serially would be too slow)
    from reasoner import LLMReasoner
    try:
        if isinstance(ctx.reasoner, LLMReasoner) and ctx.reasoner.enabled:
            judgments = ctx.reasoner.judge_skills_batch(skills_to_judge, cand.raw_text, cand.sections)
        else:
            judgments = [ctx.reasoner.judge_skill(s, cand.raw_text, cand.sections)
                         for s in skills_to_judge]
    except Exception as exc:  # noqa: BLE001 — never lose evidence checks entirely
        log.warning("LLM batch judgment failed (%s); falling back to heuristic", exc)
        brain = HeuristicBrain()
        judgments = [brain.judge_skill(s, cand.raw_text, cand.sections)
                     for s in skills_to_judge]

    # holistic judgments
    judgments.append(ctx.reasoner.judge_leadership(cand.raw_text))
    judgments.append(ctx.reasoner.judge_impact(cand.raw_text))

    ctx.judgments[file_name] = judgments
    supported = sum(1 for j in judgments if j.verdict == "supported")
    return {"file": file_name, "judged": len(judgments), "supported": supported,
            "uncertain": sum(1 for j in judgments if j.verdict == "uncertain")}


@tool("self_audit")
def self_audit(ctx: RunContext, file_name: str) -> dict:
    """AGENT-ONLY STEP: review own draft scorecard; produce findings + delta."""
    ev = ctx.evaluations[file_name]
    payload = {
        "name": ev.candidate.name,
        "score": ev.total_score, "decision": ev.decision,
        "matched_required": ev.matched_required, "missing_required": ev.missing_required,
        "experience_years": ev.candidate.total_experience_years,
        "breakdown": {
            "skills": ev.score.skills_score, "experience": ev.score.experience_score,
            "education": ev.score.education_score, "keywords": ev.score.keyword_score,
            "quality": ev.score.quality_score,
        },
    }
    findings = ctx.reasoner.review_scorecard(payload, ctx.judgments.get(file_name, []))
    ctx.findings[file_name] = findings

    delta = sum(f.suggested_delta for f in findings)
    adjusted = max(0.0, min(100.0, ev.total_score + delta))
    ctx.adjusted_scores[file_name] = round(adjusted, 1)

    # final decision honors hard-rule failures absolutely
    thresholds = ctx.file_thresholds.get(file_name) or ctx.cfg["thresholds"]
    cutoff = float(thresholds.get("shortlist_score", 60))
    hard_failed = any(r.startswith("failed hard rules") for r in ev.reasons)
    if hard_failed:
        final = "REJECT"
    else:
        final = "SHORTLIST" if adjusted >= cutoff else "REJECT"
    ctx.final_decisions[file_name] = final

    return {"file": file_name, "findings": len(findings), "delta": round(delta, 1),
            "adjusted_score": round(adjusted, 1), "final_decision": final}


@tool("route_resume")
def route_resume(ctx: RunContext, file_name: str) -> dict:
    # ON_HOLD CVs (no role yet) are not routed or registered, so they are
    # picked up again on the next run once a role is known
    if file_name in ctx.held:
        info = ctx.held[file_name]
        log.info("%s held: %s", file_name, info["note"])
        return {"file": file_name, "routed_to": None, "decision": "ON_HOLD", "note": info["note"]}
    if ctx.dry_run:
        # no file copied/moved, no scorecard, not registered as processed
        return {"file": file_name, "routed_to": None, "dry_run": True,
                "decision": ctx.final_decisions.get(
                    file_name, ctx.evaluations[file_name].decision)}
    ev = ctx.evaluations[file_name]
    # apply agent's final decision to routing (not just the raw rule score)
    final = ctx.final_decisions.get(file_name, ev.decision)
    if final != ev.decision:
        cutoff = float((ctx.file_thresholds.get(file_name) or ctx.cfg["thresholds"])
                       .get("shortlist_score", 60))
        ev.decision = final
        # reword any stale cutoff reason so the report doesn't contradict itself
        ev.reasons = [r for r in ev.reasons if not r.startswith("score ")]
        ev.reasons.insert(0, f"agent override after self-audit: adjusted "
                             f"{ctx.adjusted_scores[file_name]} vs cutoff {cutoff} "
                             f"(rule score was {ev.total_score})")
    dest = route(ev, ctx.paths,
                 copy_mode=ctx.cfg["output"].get("copy_mode", True),
                 write_feedback=cfg_output_flag(ctx, "write_feedback_files", True))
    if dest:
        try:
            ctx.routed[file_name] = str(dest.relative_to(ctx.paths["output_root"]))
        except ValueError:
            ctx.routed[file_name] = dest.name

    # register content hash so this exact CV is never double-processed
    try:
        reg = _get_registry(ctx)
        h = ctx.hashes.get(file_name)
        if h:
            reg.register(h, file_name, name=ev.candidate.name,
                         email=ev.candidate.email, decision=final,
                         score=ctx.adjusted_scores.get(file_name, ev.total_score),
                         target_role=str(ctx.job_bindings.get(file_name, {}).get("title", "")
                                         or ctx.cfg.get("job", {}).get("title", "")))
    except Exception as exc:  # noqa: BLE001
        log.warning("registry write failed for %s: %s", file_name, exc)

    return {"file": file_name, "routed_to": str(dest) if dest else None, "decision": final}


def cfg_output_flag(ctx: RunContext, key: str, default):
    return ctx.cfg["output"].get(key, default)


@tool("fetch_email_cvs")
def t_fetch_email_cvs(ctx: RunContext, since_hours: int = 24 * 30) -> dict:
    """AGENT TOOL: pull resume attachments from the CV inbox into input/."""
    if ctx.dry_run:
        return {"fetched": [], "skipped": [], "dry_run": True}
    dest = ctx.paths["input_dir"]
    root = ctx.paths["output_root"]
    try:
        out = fetch_email_cvs(dest, since_hours=since_hours,
                              log_path=root / INBOX_LOG_NAME,
                              options=ctx.cfg.get("inbox") or {})
    except Exception as exc:  # noqa: BLE001 — a dead inbox must be visible, not fatal
        raise_alert(root, "inbox", f"Couldn't read the CV inbox: {exc}", key="inbox")
        return {"fetched": [], "skipped": [], "error": str(exc)}
    if out["errors"]:
        raise_alert(root, "inbox", "Couldn't read the CV inbox: " + "; ".join(out["errors"]),
                    key="inbox")
    else:
        clear_alert(root, "inbox")
    # remember which subject each file arrived with — key signal for
    # binding the CV to the post it applies for
    for fname, subject in (out.get("subjects") or {}).items():
        ctx.email_subjects[fname] = subject
    if out["errors"]:
        return {"fetched": out["fetched"], "skipped": out["skipped"],
                "error": "; ".join(out["errors"])}
    # refresh the file list so the planner sees new arrivals
    discover_resumes(ctx, "")
    return out


@tool("sync_job_page")
def t_sync_job_page(ctx: RunContext, job_url: str = "") -> dict:
    """AGENT TOOL: sync screening rubric with the live careers job page."""
    if ctx.dry_run:   # sync rewrites config.yaml
        return {"dry_run": True, "note": "config.yaml left unchanged"}
    url = job_url or (ctx.cfg["job"].get("source_url") or "")
    if not url:
        return {"error": "no job_url configured (set job.source_url in config.yaml)"}
    parsed = sync_config(url, BASE_DIR / "config.yaml")
    # hot-reload the synced rubric into this run's context
    import yaml as _yaml
    ctx.cfg = _yaml.safe_load((BASE_DIR / "config.yaml").read_text(encoding="utf-8"))
    for key in ("weights", "thresholds", "hard_rules"):
        ctx.cfg.setdefault(key, {})
    return {"title": parsed["title"], "required": parsed["required_skills"],
            "preferred": parsed["preferred_skills"], "years": parsed["min_years_experience"]}


@tool("notify_hr")
def t_notify_hr(ctx: RunContext, dry_run: bool = False) -> dict:
    """AGENT TOOL: email the shortlist to HR after a completed run."""
    if ctx.dry_run:
        return {"sent": False, "dry_run": True}
    shortlisted = [
        {"name": r["name"], "email": r.get("email", ""),
         "score": r.get("adjusted_score") or r.get("rule_score"),
         "matched_required": r.get("matched_required", []),
         "target_role": r.get("target_role", "")}
        for r in _build_results(ctx) if r["decision"] == "SHORTLIST"
    ]
    if not shortlisted:
        return {"sent": False, "reason": "no shortlisted candidates to report"}
    report = ctx.paths.get("report_file")
    roles = sorted({c["target_role"] for c in shortlisted if c["target_role"]})
    label = roles[0] if len(roles) == 1 else (
        f"{len(roles)} roles" if roles else ctx.cfg["job"].get("title", "open role"))
    out = notify_hr(shortlisted, label,
                    report_path=Path(report) if report else None, dry_run=dry_run)
    if out.get("error"):
        raise_alert(ctx.paths["output_root"], "email",
                    f"The shortlist email to HR failed: {out['error']}", key="email:hr")
    elif out.get("sent"):
        clear_alert(ctx.paths["output_root"], "email:hr")
    return out


@tool("notify_candidates")
def t_notify_candidates(ctx: RunContext, dry_run: bool = False) -> dict:
    """AGENT TOOL: email rejected candidates a status update.

    Runs at the end of the pipeline (after routing). One notice per
    candidate — ever — tracked in output/.notified_candidates.json.
    Skips candidates with no email address on their resume (logged).
    """
    if ctx.dry_run:
        return {"sent": 0, "skipped": 0, "dry_run": True}
    # feature toggle (default ON when email is configured)
    enabled = ctx.cfg.get("notifications", {}).get("reject_emails", True)
    if not enabled:
        return {"sent": 0, "skipped": 0,
                "reason": "candidate rejection emails disabled "
                          "(notifications.reject_emails=false)"}

    root = ctx.paths["output_root"]
    notices = _load_notices(root)
    default_title = ctx.cfg["job"].get("title", "open role")

    sent, skipped, details = 0, 0, []
    for r in _build_results(ctx):
        if r.get("decision") != "REJECT":
            continue
        if r.get("needs_review"):
            # role was a close call: HR confirms before the candidate hears anything
            skipped += 1
            details.append(f"{r.get('file', '?')}: held back — role needs HR review")
            continue
        cand = {
            "name": r.get("name", ""),
            "email": r.get("email", ""),
            "file": r.get("file", ""),
            "target_role": r.get("target_role") or default_title,
        }
        key = _notice_key(cand)
        if not key:
            skipped += 1
            details.append(f"{r.get('file', '?')}: no email/name — cannot notify")
            continue
        prior = notices.get(key)
        if prior:   # already emailed, by this agent or by HR from the dashboard
            skipped += 1
            details.append(f"{cand['email'] or cand['name']}: already emailed "
                           f"({prior.get('decision', '?').lower()}) on {prior.get('at', '?')}")
            continue
        out = notify_candidate_rejection(cand, cand["target_role"], dry_run=dry_run,
                                         custom=ctx.cfg.get("email_templates"))
        if out.get("sent"):
            sent += 1
            record_notice(notices, key, "REJECT", cand["file"], cand["target_role"],
                          by="agent")
            details.append(f"sent → {cand['email']} ({cand['name']})")
        elif out.get("dry_run"):
            details.append(f"dry-run → would email {cand['email'] or cand['name']}")
        else:
            skipped += 1
            details.append(f"{cand['email'] or cand['name']}: send failed "
                           f"({out.get('error') or out.get('reason', '?')})")
    _save_notices(root, notices)
    failed = [d for d in details if "send failed" in d]
    if failed:
        raise_alert(root, "email", f"{len(failed)} automatic rejection email(s) failed: "
                    + "; ".join(failed[:5]), key="email:auto")
    log.info("candidate notices: %d sent, %d skipped", sent, skipped)
    return {"sent": sent, "skipped": skipped, "details": details}


@tool("write_reports")
def write_reports(ctx: RunContext) -> dict:
    if ctx.dry_run:
        return {"summary": None, "visual": None, "dry_run": True}
    evals = _report_evaluations(ctx)
    job = _report_job(ctx)
    write_summary_report(evals, job, ctx.paths["report_file"])

    # visual report (charts) — best effort
    visual = None
    try:
        from reporting import generate_visual_report
        visual = generate_visual_report(evals, job,
                                        ctx.paths["output_root"] / "report",
                                        cutoff=float(ctx.cfg["thresholds"].get("shortlist_score", 60)))
    except Exception as exc:  # noqa: BLE001
        log.warning("visual report skipped: %s", exc)

    # trajectory dump — the audit trail of agent reasoning
    return {"summary": str(ctx.paths["report_file"]), "visual": str(visual) if visual else None}


def _report_evaluations(ctx: RunContext) -> list:
    """Evaluations as the dashboard shows them: the agent's adjusted score and
    final decision, labelled with the role each CV was scored against."""
    from dataclasses import replace
    out = []
    for fname, ev in ctx.evaluations.items():
        out.append(replace(
            ev,
            total_score=ctx.adjusted_scores.get(fname, ev.total_score),
            decision=ctx.final_decisions.get(fname, ev.decision),
            target_role=(ctx.job_bindings.get(fname) or {}).get("title") or ev.target_role,
        ))
    return out


def _report_job(ctx: RunContext) -> dict:
    if not ctx.multi_role:
        return ctx.cfg["job"]
    used = sorted({e.target_role for e in _report_evaluations(ctx) if e.target_role})
    title = used[0] if len(used) == 1 else f"{len(used)} roles"
    return {"title": title, "department": "", "roles": used, "multi_role": True}


# -------------------------------------------------------------- planning
def _resolve_input_path(ctx_files: Optional[dict], name: str) -> Optional[str]:
    """Map a bare file name to its discovered full path."""
    if not ctx_files:
        return None
    return str(ctx_files.get(name, "")) or None


def build_plan(goal: Goal, ctx: RunContext) -> list[PlanStep]:
    """Decompose the goal into an ordered plan.

    AGENTIC PLANNING: for each resume, the reasoner (LLM or heuristic)
    proposes the step sequence from file observations. Proposals are
    validated against the tool registry + arg contracts; anything invalid
    falls back to the default deterministic sequence.
    """
    steps: list[PlanStep] = [
        PlanStep("discover_resumes", "find all resume files in the input folder",
                 {"input_dir": goal.input_dir}),
    ]
    # ---- email/careers pipeline steps are planned in run_agent's pre-phase --
    # (fetch_email_cvs must run before discovery; sync_job_page before scoring)
    _ = ctx.email_enabled  # kept for clarity; see run_agent
    # observation per file the planner can condition on
    for f in ctx.files:
        try:
            size = f.stat().st_size
        except OSError:
            size = 0
        observation = {
            "file": f.name, "suffix": f.suffix.lower(), "size_bytes": size,
            "path": str(f),
        }
        proposed = None
        if isinstance(ctx.reasoner, LLMReasoner):
            try:
                proposed = ctx.reasoner.plan_for_resume(
                    f.name, observation, goal.description, list(TOOL_REGISTRY.keys()))
            except Exception as exc:  # noqa: BLE001 — planning must never be fatal
                log.warning("LLM planner failed for %s: %s", f.name, exc)
        planned = _validate_plan(proposed, f.name, ctx.file_paths) or _default_plan_for(f)
        if proposed and _validate_plan(proposed, f.name, ctx.file_paths):
            traj_note = f"LLM-planned {len(planned)} steps for {f.name}"
        else:
            traj_note = f"default plan for {f.name}"
        for p in planned:
            why = p.get("why") or p["purpose_hint"]
            steps.append(PlanStep(p["tool"], why, dict(p["args"])))
        if planned:
            steps[-len(planned)].reflections.append(traj_note)
    steps.append(PlanStep("write_reports", "generate summary + visual reports", {}))
    if ctx.email_enabled:
        steps.append(PlanStep("notify_hr", "email the shortlist to HR",
                              {"dry_run": ctx.dry_run}))
        steps.append(PlanStep("notify_candidates",
                              "email rejected candidates a status update",
                              {"dry_run": ctx.dry_run}))
    return steps


# arg contract per tool: which keys each tool legitimately needs
_TOOL_ARG_CONTRACT = {
    "parse_resume": {"path_str", "strategy"},
    "extract_profile": {"file_name"},
    "score_candidate": {"file_name"},
    "verify_evidence": {"file_name"},
    "self_audit": {"file_name"},
    "route_resume": {"file_name"},
    "fetch_email_cvs": {"since_hours"},
    "sync_job_page": {"job_url"},
    "notify_hr": {"dry_run"},
    "notify_candidates": {"dry_run"},
}


def _validate_plan(proposed: Optional[list[dict]], file_name: str,
                   ctx_files: Optional[dict] = None) -> Optional[list[dict]]:
    """Whitelist-validate a proposed plan. Returns cleaned steps or None."""
    if not proposed:
        return None
    cleaned: list[dict] = []
    seen_tools: set[str] = set()
    for item in proposed:
        tool_name = item.get("tool", "")
        if tool_name not in _TOOL_ARG_CONTRACT:      # hallucinated/unknown tool
            return None
        if tool_name in seen_tools and tool_name != "parse_resume":
            return None                               # duplicate step (retry handled by reflector)
        seen_tools.add(tool_name)
        args = item.get("args") or {}
        keep = {k: v for k, v in args.items() if k in _TOOL_ARG_CONTRACT[tool_name]}
        # hard-bind the file identity so the model can't retarget another resume
        if "file_name" in _TOOL_ARG_CONTRACT[tool_name]:
            keep["file_name"] = file_name
        if tool_name == "parse_resume":
            keep.setdefault("path_str", file_name)
            # resolve bare filenames to the discovered full path
            if not Path(keep["path_str"]).is_absolute() and "/" not in str(keep["path_str"]):
                full = _resolve_input_path(ctx_files, keep["path_str"])
                if full:
                    keep["path_str"] = full
            if keep.get("strategy") not in (None, "auto", "ocr"):
                keep.pop("strategy", None)            # unknown strategy → drop it
        cleaned.append({"tool": tool_name, "args": keep,
                        "why": item.get("why", ""), "purpose_hint": item.get("why", "")})
    # structural sanity: parse first, route last (when present)
    tools_seq = [c["tool"] for c in cleaned]
    if tools_seq and tools_seq[0] != "parse_resume":
        return None
    if "route_resume" in tools_seq and tools_seq[-1] not in ("route_resume",):
        return None
    if len(cleaned) < 2:                              # must at least parse + do something
        return None
    return cleaned


def _default_plan_for(file_path: Path) -> list[dict]:
    """Deterministic fallback sequence for one resume."""
    return [
        {"tool": "parse_resume", "args": {"path_str": str(file_path)},
         "why": "extract text", "purpose_hint": "extract text"},
        {"tool": "extract_profile", "args": {"file_name": file_path.name},
         "why": "structure into candidate profile", "purpose_hint": "structure profile"},
        {"tool": "score_candidate", "args": {"file_name": file_path.name},
         "why": "rule-engine score", "purpose_hint": "rule-engine score"},
        {"tool": "verify_evidence", "args": {"file_name": file_path.name},
         "why": "evidence-check skill credits", "purpose_hint": "evidence check"},
        {"tool": "self_audit", "args": {"file_name": file_path.name},
         "why": "self-review scorecard", "purpose_hint": "self audit"},
        {"tool": "route_resume", "args": {"file_name": file_path.name},
         "why": "shortlist or reject", "purpose_hint": "route file"},
    ]


# -------------------------------------------------------------- parallelism
def _run_parallel(ctx: RunContext, traj: Trajectory, steps: list[PlanStep]) -> None:
    """Execute identical tool steps for different files concurrently."""
    from concurrent.futures import ThreadPoolExecutor

    def work(step: PlanStep):
        step.status = StepStatus.RUNNING
        step.started_at = time.time()
        step.attempts += 1
        try:
            fn = get_tool(step.name)
            step.result = fn(ctx, **step.args)
            step.status = StepStatus.DONE
            step.error = ""
        except Exception as exc:  # noqa: BLE001
            step.error = str(exc)
            step.status = StepStatus.FAILED
        finally:
            step.duration_ms = (time.time() - step.started_at) * 1000

    max_workers = min(4, len(steps))   # stay polite to the API
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        list(pool.map(work, steps))

    for s in steps:
        if s.status == StepStatus.FAILED:
            traj.observe(s, f"{s.name} failed for {s.args.get('file_name', '?')}: {s.error[:80]}")
        else:
            traj.observe(s, f"{s.name} done for {s.args.get('file_name', '?')} "
                            f"({s.duration_ms:.0f}ms, parallel)")


# ------------------------------------------------------------ the agent loop
def reflect(step: PlanStep, result=None, error: str = "", ctx: Optional[RunContext] = None) -> tuple[str, str]:
    """AGENTIC REFLECTION: the reasoner decides what to do next.

    Returns (verdict, reason) where verdict is one of:
        proceed | retry:<strategy> | skip
    LLM mode: model chooses from the trajectory context.
    Heuristic mode: deterministic rules (same behavior as before).
    """
    strategies = ["ocr", "same"]
    # duplicates are a clean skip, never worth an LLM call or retry
    if error and ("duplicate of" in error or "already processed" in error):
        return "skip", f"duplicate detected: {error[:110]}"
    traj_summary = ""
    if ctx is not None and hasattr(ctx, "_traj") and ctx._traj is not None:
        recent = ctx._traj.steps[-6:]
        traj_summary = "\n".join(
            f"- {s.name} ({s.status.value}, attempt {s.attempts})"
            + (f" — {s.error[:80]}" if s.error else "")
            for s in recent
        )
    try:
        decision = ctx.reasoner.reflect_on_step(
            step_name=step.name, purpose=step.purpose,
            result=result if isinstance(result, dict) else {},
            error=error, attempts=step.attempts,
            trajectory_summary=traj_summary, strategies=strategies,
        ) if ctx is not None else None
    except Exception as exc:  # noqa: BLE001 — reflection must never be fatal
        log.warning("reflector failed (%s); using default rules", exc)
        decision = None

    if decision:
        action = decision.get("action", "proceed")
        strategy = decision.get("strategy", "")
        reason = decision.get("reason", "")
        # validate the model's choice against the whitelist
        if action == "retry":
            strat = strategy if strategy in strategies else "same"
            return f"retry:{strat}", reason or f"reflector chose retry via {strat}"
        if action == "skip":
            return "skip", reason or "reflector chose to skip"
        return "proceed", reason

    # fallback: no reasoner decision (shouldn't happen — heuristic always answers)
    if error and step.attempts >= 2:
        return "skip", "default rule: repeated failure"
    return "proceed", ""


def run_agent(cfg: dict, paths: dict, dry_run: bool = False) -> dict:
    """Execute the full agentic screening run. Returns trajectory summary."""
    ctx = RunContext(cfg, paths, dry_run=dry_run)
    # multi-role mode when roles.yaml has open roles; else config.yaml's job
    try:
        ctx.roles = open_roles()
    except Exception as exc:  # noqa: BLE001 — a broken roles.yaml must be visible, not silent
        raise RuntimeError(f"roles.yaml could not be read: {exc}") from exc
    if ctx.multi_role:
        ctx.role_matcher = RoleMatcher(ctx.roles)
        ctx.assignments = RoleAssignments(paths["output_root"])
        target = f"{len(ctx.roles)} open roles"
    else:
        target = f"'{cfg['job'].get('title', 'open role')}'"
    goal = Goal(
        description=f"Screen all resumes in {paths['input_dir']} for {target}",
        job_title=target,
        input_dir=str(paths["input_dir"]),
    )
    traj = Trajectory(goal)
    ctx._traj = traj   # reflector reads recent steps for trajectory context

    log.info("agent start: %s (reasoner: %s)", goal.description,
             f"LLM: {ctx.reasoner.provider}" if ctx.llm_mode else "heuristic")

    # ---- PLAN phase: email fetch → rubric sync → discovery, then plans ----
    if ctx.multi_role:
        drafts = [r["title"] for r in ctx.roles.values() if r["status"] == "draft"]
        log.info("role matcher ready: %d role rubric(s) from roles.yaml%s", len(ctx.roles),
                 f" ({len(drafts)} still draft)" if drafts else "")
    else:
        log.info("single-job mode: every CV is scored against '%s'", cfg["job"].get("title", ""))
    # ask-back state for role-less CVs (persists across runs)
    ctx.pending_roles = PendingRoles(ctx.paths["output_root"])

    pre_steps: list[PlanStep] = []
    if ctx.email_enabled:
        pre_steps.append(PlanStep("fetch_email_cvs",
                                  "pull new resume attachments from the CV inbox",
                                  {"since_hours": 24 * 30}))
        job_url = "" if ctx.multi_role else ctx.cfg["job"].get("source_url", "")
        if job_url:
            pre_steps.append(PlanStep("sync_job_page",
                                      "refresh screening rubric from the live careers page",
                                      {"job_url": job_url}))
    pre_steps.append(PlanStep("discover_resumes", "find all resume files",
                              {"input_dir": goal.input_dir}))

    result = None
    for pre in pre_steps:
        pre.status = StepStatus.RUNNING
        traj.steps.append(pre)
        try:
            pre_result = get_tool(pre.name)(ctx, **pre.args)
            pre.result = pre_result
            pre.status = StepStatus.DONE
            if pre.name == "discover_resumes":
                result = pre_result
                traj.observe(pre, f"found {result['count']} resume(s)")
            else:
                summary_txt = str(pre_result)[:100]
                traj.observe(pre, f"{pre.name}: {summary_txt}")
        except Exception as exc:  # noqa: BLE001
            pre.status = StepStatus.FAILED
            pre.error = str(exc)
            traj.observe(pre, f"{pre.name} failed: {exc}")
            log.warning("%s failed (continuing): %s", pre.name, exc)

    if result is None or result["count"] == 0:
        traj.observe(traj.steps[-1], "no resumes found; nothing to do")
        return traj.to_dict()

    plan = build_plan(goal, ctx)
    traj.steps.extend(plan[1:])  # skip duplicate discover step

    # ---- ACT/OBSERVE/REFLECT loop ----------------------------------------
    # LLM mode: the expensive per-file steps (verify_evidence, self_audit) are
    # independent across files → run them concurrently to keep wall-time sane.
    llm_parallel = ctx.llm_mode and len(ctx.files) > 1

    i = 0
    ordered_steps = plan[1:]
    while i < len(ordered_steps):
        step = ordered_steps[i]
        i += 1
        if step.status == StepStatus.SKIPPED:
            continue
        step.status = StepStatus.RUNNING
        step.started_at = time.time()
        step.attempts += 1

        # fan-out: when hitting the first expensive LLM step for a file,
        # run that same step for ALL pending files concurrently
        if (llm_parallel and step.name in ("verify_evidence", "self_audit")
                and step.attempts == 1):
            siblings = [s for s in ordered_steps[i:]
                        if s.name == step.name and s.status == StepStatus.PENDING]
            if siblings:
                _run_parallel(ctx, traj, [step] + siblings)
                continue

        try:
            fn = get_tool(step.name)
            result = fn(ctx, **step.args)
            step.result = result
            step.status = StepStatus.DONE
            verdict, reason = reflect(step, result=result, ctx=ctx)
        except Exception as exc:  # noqa: BLE001
            step.error = str(exc)
            step.status = StepStatus.FAILED
            verdict, reason = reflect(step, error=str(exc), ctx=ctx)

        step.duration_ms = (time.time() - step.started_at) * 1000
        if reason and reason != "proceed":
            step.reflections.append(f"reflector: {reason[:120]}")

        # act on reflection
        if verdict.startswith("retry"):
            strategy = verdict.split(":", 1)[1]
            new_step = PlanStep(step.name, step.purpose + f" [retry via {strategy}]",
                                dict(step.args))
            if strategy == "ocr" and step.name == "parse_resume":
                new_step.args["strategy"] = "ocr"
            new_step.attempts = step.attempts
            new_step.reflections = step.reflections + [f"retrying with {strategy}"]
            traj.note_strategy_change(
                f"{step.name} on {step.args.get('file_name', step.args.get('path_str', '?'))}: "
                f"{verdict} after failure/error"
            )
            ordered_steps.insert(i, new_step)   # execute immediately after this one
            # keep trajectory display order aligned with execution order
            try:
                traj.steps.insert(traj.steps.index(step) + 1, new_step)
            except ValueError:
                traj.steps.append(new_step)
        elif verdict == "skip":
            if step.status != StepStatus.SKIPPED:
                step.reflections.append("skipped after repeated failure")
            step.status = StepStatus.SKIPPED
            # cascade: skip downstream steps for this file
            fname = step.args.get("file_name") or Path(step.args.get("path_str", "x")).name
            for later in ordered_steps:
                if later.status == StepStatus.PENDING and later.args.get("file_name") == fname:
                    later.status = StepStatus.SKIPPED
                    later.reflections.append("skipped: upstream parse failed")
            traj.observe(step, f"skipped {fname} — unrecoverable")

    # ---- finalize ---------------------------------------------------------
    traj.observe(traj.steps[-1], "run complete")
    summary = {
        "trajectory": traj.to_dict(),
        "results": _build_results(ctx),
        "llm_mode": ctx.llm_mode,
        "llm_provider": ctx.reasoner.provider if ctx.llm_mode else "heuristic",
    }

    if dry_run:
        log.info("dry-run done: %d file(s) checked, nothing sent or routed", len(ctx.files))
        return summary

    # remember duplicates so the upload list can say "same CV as X"
    try:
        dup_path = paths["output_root"] / ".duplicates.json"
        known = json.loads(dup_path.read_text(encoding="utf-8")) if dup_path.is_file() else {}
        known.update(ctx.duplicates)
        dup_path.write_text(json.dumps(known, indent=1), encoding="utf-8")
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not save duplicates list: %s", exc)

    # remember held CVs so watch mode doesn't re-run them every poll
    try:
        save_held_cvs(paths["output_root"],
                      {f: ctx.hashes.get(f, "") for f, info in ctx.held.items()
                       if info["kind"] == "needs_role"})
    except OSError as exc:
        log.warning("could not save held CVs: %s", exc)

    # write trajectory JSON for auditability
    try:
        traj_path = paths["output_root"] / "trajectory.json"
        traj_path.parent.mkdir(parents=True, exist_ok=True)
        traj_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    except OSError as exc:
        log.warning("could not write trajectory: %s", exc)

    _run_health_alerts(ctx)

    n_short = sum(1 for d in ctx.final_decisions.values() if d == "SHORTLIST")
    log.info("agent done: %d file(s), %d shortlisted, %d rejected, %d on hold | "
             "trajectory: output/trajectory.json",
             len(ctx.files), n_short, len(ctx.final_decisions) - n_short, len(ctx.held))
    return summary


def _run_health_alerts(ctx: RunContext) -> None:
    """Turn problems from this run into dashboard alerts. Never raises."""
    from reasoner import LLMReasoner

    root = ctx.paths["output_root"]
    r = ctx.reasoner
    if isinstance(r, LLMReasoner) and r.enabled:
        why = getattr(r, "_deactivated_reason", None)
        if why:
            if r.active is not None:
                raise_alert(root, "llm", f"The AI judge changed provider during a run ({why}). "
                            f"The remaining CVs were judged by {r.active.label}.",
                            key="llm", level="warn")
            else:
                raise_alert(root, "llm", f"The AI judge stopped during a run ({why}). Simpler "
                            "rule-based checks were used for the remaining CVs, so their scores "
                            "may be less accurate. Run the analysis again later.", key="llm")
        elif r.calls_made:
            clear_alert(root, "llm")
    if ctx.email_enabled:
        try:
            from email_bridge import check_bounces
            sent_to = {k.split(":", 1)[1] for k in _load_notices(root) if k.startswith("email:")}
            if sent_to:
                for b in check_bounces(sent_to):
                    raise_alert(root, "bounce", f"An email to {b['to']} bounced: {b['reason']}",
                                key=f"bounce:{b['message_id']}", once=True)
            clear_alert(root, "bounce-check")
        except Exception as exc:  # noqa: BLE001
            raise_alert(root, "bounce", f"Couldn't check the HR mailbox for bounced emails: {exc}",
                        key="bounce-check", level="warn")


def _build_results(ctx: RunContext) -> list[dict]:
    out = []
    # ON_HOLD candidates first — HR must see who still needs a role
    for fname, info in ctx.held.items():
        cand = ctx.candidates.get(fname)
        if cand is None:
            continue
        out.append({
            "id": Path(fname).stem,
            "file": fname,
            "name": cand.name,
            "email": cand.email,
            "phone": cand.phone,
            "max_job_title": cand.max_job_title,
            "experience_years": cand.total_experience_years,
            "skills": cand.skills,
            "rule_score": None,
            "adjusted_score": None,
            "decision": "ON_HOLD",
            "hold_kind": info["kind"],
            "target_role": None,
            "target_slug": None,
            "matched_required": [],
            "missing_required": [],
            "matched_preferred": [],
            "breakdown": {},
            "judgments": [],
            "audit_findings": [],
            "reasons": [info["note"]],
            "note": info["note"],
            "draft": info.get("draft"),
            "content_hash": ctx.hashes.get(fname, ""),
            "asked_role": ({"at": info.get("asked_at"), "by": info.get("asked_by"),
                            "count": info.get("ask_count", 0)} if info.get("asked_at") else None),
        })
    for fname, ev in ctx.evaluations.items():
        cand = ev.candidate
        judgments = ctx.judgments.get(fname, [])
        findings = ctx.findings.get(fname, [])
        binding = ctx.job_bindings.get(fname) or {}
        slug = binding.get("slug")
        thresholds = ctx.file_thresholds.get(fname) or ctx.cfg["thresholds"]
        out.append({
            "id": Path(fname).stem,
            "file": fname,
            "name": cand.name,
            "email": cand.email,
            "phone": cand.phone,
            "max_job_title": cand.max_job_title,
            "experience_years": cand.total_experience_years,
            "skills": cand.skills,
            "rule_score": ev.total_score,
            "adjusted_score": ctx.adjusted_scores.get(fname, ev.total_score),
            "decision": ctx.final_decisions.get(fname, ev.decision),
            "target_role": binding.get("title") or ev.target_role or "",
            "target_slug": slug,
            "role_evidence": binding.get("evidence", ""),
            "rubric_status": ctx.roles.get(slug, {}).get("status") if slug else None,
            "cutoff": float(thresholds.get("shortlist_score", 60)),
            "needs_review": fname in ctx.review_flags,
            "review_reason": ctx.review_flags.get(fname, ""),
            "routed_to": ctx.routed.get(fname),
            "matched_required": ev.matched_required,
            "missing_required": ev.missing_required,
            "matched_preferred": ev.matched_preferred,
            "breakdown": {
                "skills": ev.score.skills_score,
                "experience": ev.score.experience_score,
                "education": ev.score.education_score,
                "keywords": ev.score.keyword_score,
                "quality": ev.score.quality_score,
            },
            "judgments": [
                {"claim": j.claim, "verdict": j.verdict, "confidence": j.confidence,
                 "evidence": j.evidence, "reasoning": j.reasoning}
                for j in judgments
            ],
            "audit_findings": [
                {"field": f.field, "severity": f.severity, "message": f.message,
                 "delta": f.suggested_delta, "reasoning": f.reasoning}
                for f in findings
            ],
            "reasons": ev.reasons,
        })
    return out
