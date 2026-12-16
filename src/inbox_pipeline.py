"""Inbox screening pipeline: email + LinkedIn → analyze → HR forward / CV request.

Usage (from agent.py):
    ./agent.py inbox --dry-run                 # scan, analyze, draft replies (default)
    ./agent.py inbox --send                    # actually send emails
    ./agent.py inbox --linkedin-export FILE    # add a LinkedIn messages export
    ./agent.py inbox --source email            # only email
"""
from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path
from typing import Optional

import yaml

from inbox import (InboxConfig, Message, dedupe_threads, fetch_email_messages,
                   is_career_related, parse_linkedin_export)
from outreach import (OutboxConfig, SendReport, draft_cv_request,
                      draft_hr_forward, draft_linkedin_reply, send_all)

log = logging.getLogger("resume-agent")

BASE_DIR = Path(__file__).resolve().parent.parent
CAREERS_URL = "https://soket.ai/careers/jobs"
CONTACT_EMAILS = ("hr@soket.ai",)


# ------------------------------------------------------------------ ingest
def collect_messages(cfg: InboxConfig, linkedin_export: Optional[Path],
                     source_filter: str = "all") -> list[Message]:
    messages: list[Message] = []

    if source_filter in ("all", "email"):
        try:
            emails = fetch_email_messages(cfg)
            log.info("email: fetched %d message(s)", len(emails))
            messages.extend(emails)
        except RuntimeError as exc:
            log.warning("email connector unavailable: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.error("email fetch failed: %s", exc)

    if linkedin_export and source_filter in ("all", "linkedin"):
        if linkedin_export.is_file():
            li_msgs = parse_linkedin_export(linkedin_export)
            log.info("linkedin: parsed %d message(s) from %s", len(li_msgs), linkedin_export.name)
            messages.extend(li_msgs)
        else:
            log.warning("linkedin export not found: %s", linkedin_export)

    return messages


# ------------------------------------------------------------------ screening
def screen_inbox(dry_run: bool = True, linkedin_export: Optional[Path] = None,
                 source_filter: str = "all", send: bool = False) -> dict:
    """Full pipeline over the inbox. Returns a summary dict."""
    inbox_cfg = InboxConfig.load()
    outbox_cfg = OutboxConfig.load()

    messages = collect_messages(inbox_cfg, linkedin_export, source_filter)
    if not messages:
        log.warning("no messages collected — nothing to do")
        return {"threads": 0, "analyzed": 0, "shortlisted": 0, "cv_requested": 0}

    # keep only career-related traffic
    relevant = [m for m in messages if is_career_related(m, inbox_cfg)]
    threads = dedupe_threads(relevant)
    log.info("%d/%d message(s) career-related → %d thread(s)",
             len(relevant), len(messages), len(threads))

    # load screening config (same job spec as the main agent)
    cfg_path = BASE_DIR / "config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    paths = _paths_for_inbox()

    results: list[dict] = []
    outgoing: list[tuple] = []          # (EmailMessage, recipient)
    li_drafts: list[str] = []

    for thread in threads:
        latest = thread[-1]
        outcome = _process_thread(thread, cfg, paths)
        results.append(outcome)

        if outcome["status"] == "analyzed":
            if outcome["decision"] == "SHORTLIST" and latest.sender_email:
                msg = draft_hr_forward(outcome, CAREERS_URL)
                _attach(msg, outcome)
                outgoing.append((msg, outbox_cfg.hr_email))
            elif outcome["decision"] == "SHORTLIST":
                li_drafts.append(draft_linkedin_reply(False, outcome, CAREERS_URL))
        elif outcome["status"] == "needs_cv":
            if latest.sender_email:
                outgoing.append((draft_cv_request(latest, CAREERS_URL), latest.sender_email))
            else:
                li_drafts.append(draft_linkedin_reply(True, None, CAREERS_URL))

    # send or draft
    report: SendReport = send_all(outgoing, outbox_cfg,
                                  dry_run=dry_run and not send,
                                  out_dir=BASE_DIR / "output" / "outreach")
    _write_linkedin_drafts(li_drafts)

    summary = {
        "threads": len(threads),
        "analyzed": sum(1 for r in results if r["status"] == "analyzed"),
        "shortlisted": sum(1 for r in results if r.get("decision") == "SHORTLIST"),
        "rejected": sum(1 for r in results if r.get("decision") == "REJECT"),
        "cv_requested": sum(1 for r in results if r["status"] == "needs_cv"),
        "emails_sent": report.sent,
        "drafts": report.drafts_written,
        "results": results,
    }
    _write_summary(summary)
    return summary


# ----------------------------------------------------------------- per-thread
def _process_thread(thread: list[Message], cfg: dict, paths: dict) -> dict:
    """One conversation → screened result or 'needs_cv'."""
    latest = thread[-1]
    base = {
        "thread_id": latest.thread_id,
        "source": latest.source,
        "name": latest.sender_name or latest.sender_email or "Unknown",
        "email": latest.sender_email,
        "status": "analyzed",
    }

    cv = next((a for a in latest.attachments if _is_cv_attachment(a)), None)
    if cv is None:
        # check earlier messages in thread for an attachment too
        for m in reversed(thread[:-1]):
            cv = next((a for a in m.attachments if _is_cv_attachment(a)), None)
            if cv:
                break
    if cv is None:
        log.info("[%s] %s: no CV found → will request", latest.source, base["name"])
        return {**base, "status": "needs_cv"}

    # save CV to a temp input dir and run the screening agent on it
    with tempfile.TemporaryDirectory(prefix="inbox_cv_") as tmp:
        tmp_dir = Path(tmp)
        safe_name = _safe_filename(cv["filename"], base["name"])
        cv_path = tmp_dir / safe_name
        cv_path.write_bytes(cv["data"])
        inbox_paths = {**paths, "input_dir": tmp_dir,
                       "shortlist_dir": tmp_dir / "shortlist",
                       "reject_dir": tmp_dir / "rejected",
                       "report_file": tmp_dir / "report.md"}
        try:
            from screening_agent import run_agent
            summary = run_agent(cfg, inbox_paths)
            res = summary["results"][0] if summary["results"] else None
        except Exception as exc:  # noqa: BLE001
            log.error("screening failed for %s: %s", base["name"], exc)
            return {**base, "status": "error", "error": str(exc)}
        if not res:
            return {**base, "status": "error", "error": "no result produced"}

        # copy routed artifacts into the persistent inbox output tree
        _persist_artifacts(tmp_dir, base["name"])

        return {
            **base,
            "cv_file": cv["filename"],
            "rule_score": res["rule_score"],
            "adjusted_score": res["adjusted_score"],
            "decision": res["decision"],
            "matched_required": res.get("matched_required", []),
            "missing_required": res.get("missing_required", []),
            "audit_findings": res.get("audit_findings", []),
            "judgments": res.get("judgments", [])[:6],
            "reasons": res.get("reasons", []),
        }


def _is_cv_attachment(att: dict) -> bool:
    """Thread-level CV detection: in an applicant conversation, a document
    attachment IS the CV, even without 'resume' in the filename."""
    name = att["filename"].lower()
    suffix = Path(name).suffix
    if any(h in name for h in ("resume", "cv", "curriculum", "profile")):
        return suffix in (".pdf", ".docx", ".doc", ".md", ".txt")
    # bare document from an applicant: accept if it has real content
    return suffix in (".pdf", ".docx", ".doc") and len(att.get("data", b"")) > 5_000 \
        or suffix in (".md", ".txt") and len(att.get("data", b"")) > 400


def _safe_filename(original: str, candidate: str) -> str:
    stem = Path(original).stem or f"cv_{_slug(candidate)}"
    suffix = Path(original).suffix or ".pdf"
    clean = "".join(c if c.isalnum() or c in "-_." else "_" for c in f"{stem}{suffix}")
    return clean[:80]


def _slug(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:30] or "candidate"


def _paths_for_inbox() -> dict:
    root = BASE_DIR / "output" / "inbox"
    return {
        "input_dir": root / "input",
        "output_root": root,
        "shortlist_dir": root / "shortlist",
        "reject_dir": root / "rejected",
        "report_file": root / "summary_report.md",
    }


def _persist_artifacts(tmp_dir: Path, name: str) -> None:
    dest_root = BASE_DIR / "output" / "inbox"
    for sub in ("shortlist", "rejected"):
        src = tmp_dir / sub
        if not src.is_dir():
            continue
        dst = dest_root / sub
        dst.mkdir(parents=True, exist_ok=True)
        for f in src.iterdir():
            if f.is_file():
                target = dst / f.name
                i = 1
                while target.exists():
                    target = dst / f"{f.stem}_{i}{f.suffix}"
                    i += 1
                target.write_bytes(f.read_bytes())


def _attach(msg, result: dict) -> None:
    """Attach the scorecard markdown to the HR forward."""
    scorecard = _render_scorecard(result)
    msg.add_attachment(scorecard.encode("utf-8"), maintype="text",
                       subtype="markdown",
                       filename=f"scorecard_{_slug(result['name'])}.md")


def _render_scorecard(result: dict) -> str:
    lines = [
        f"# Scorecard — {result['name']}",
        "",
        f"- Source: {result['source']} | CV: {result.get('cv_file', '—')}",
        f"- Score: {result['adjusted_score']}/100 (rule engine: {result['rule_score']})",
        f"- Decision: {result['decision']}",
        "",
        "## Matched required",
        ", ".join(result.get("matched_required", [])) or "—",
        "",
        "## Missing required",
        ", ".join(result.get("missing_required", [])) or "—",
        "",
        "## Audit findings",
    ]
    for f in result.get("audit_findings", [])[:6]:
        lines.append(f"- [{f.get('severity')}] {f.get('message')}")
    if not result.get("audit_findings"):
        lines.append("- none")
    return "\n".join(lines) + "\n"


def _write_linkedin_drafts(drafts: list[str]) -> None:
    if not drafts:
        return
    out = BASE_DIR / "output" / "outreach" / "linkedin_drafts.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    body = ["# LinkedIn reply drafts (paste manually — no API available)", ""]
    for d in drafts:
        body.append(f"> {d}")
        body.append("")
    out.write_text("\n".join(body), encoding="utf-8")
    log.info("%d LinkedIn draft(s) written to %s", len(drafts), out)


def _write_summary(summary: dict) -> None:
    out = BASE_DIR / "output" / "inbox" / "inbox_screening.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    slim = {k: v for k, v in summary.items() if k != "results"}
    out.write_text(json.dumps({"summary": slim, "results": summary["results"]},
                              indent=2, default=str), encoding="utf-8")
    log.info("inbox screening summary → %s", out)
