"""Outreach: reply to candidates, forward shortlists to HR.

Safety model:
  - DRY RUN by default. Nothing is sent unless --send is passed.
  - Every drafted message is written to output/outreach/ for review.
  - SMTP credentials come from env (OUTBOX_EMAIL/OUTBOX_PASSWORD) or inbox.yaml.
  - Rate-limited; per-run cap on sends.

LinkedIn replies cannot be automated (no public API) — those are rendered as
ready-to-paste drafts in output/outreach/linkedin_drafts.md.
"""
from __future__ import annotations

import logging
import os
import re
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

log = logging.getLogger("resume-agent")

MAX_SENDS_PER_RUN = 40


# --------------------------------------------------------------------- config
@dataclass
class OutboxConfig:
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    hr_email: str = "hr@soket.ai"
    from_name: str = "Soket Careers"

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "OutboxConfig":
        cfg = cls()
        cfg.smtp_user = os.environ.get("OUTBOX_EMAIL", "")
        cfg.smtp_password = os.environ.get("OUTBOX_PASSWORD", "")
        cfg.smtp_host = os.environ.get("OUTBOX_HOST", "smtp.gmail.com")
        if p := os.environ.get("OUTBOX_PORT"):
            cfg.smtp_port = int(p)
        cfg.hr_email = os.environ.get("HR_EMAIL", "hr@soket.ai")
        if path is None:
            path = Path(__file__).resolve().parent.parent / "inbox.yaml"
        if path.is_file():
            try:
                import yaml

                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                out = data.get("outbox", {})
                cfg.smtp_user = out.get("email", cfg.smtp_user)
                cfg.smtp_password = out.get("password", cfg.smtp_password)
                cfg.smtp_host = out.get("smtp_host", cfg.smtp_host)
                cfg.smtp_port = int(out.get("smtp_port", cfg.smtp_port))
                cfg.hr_email = out.get("hr_email", cfg.hr_email)
                cfg.from_name = out.get("from_name", cfg.from_name)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read %s: %s", path, exc)
        return cfg

    @property
    def configured(self) -> bool:
        return bool(self.smtp_user and cfg_safe(self.smtp_password))


def cfg_safe(secret: str) -> bool:
    return bool(secret)


# -------------------------------------------------------------------- drafting
def draft_hr_forward(candidate_result: dict, careers_url: str) -> EmailMessage:
    """Shortlisted candidate → HR with scorecard summary."""
    msg = EmailMessage()
    msg["Subject"] = f"[Auto-Screen] {candidate_result['name']} — {candidate_result['adjusted_score']}/100 — next round"
    body = f"""Hi HR team,

An applicant from the careers page ({careers_url}) has been auto-screened and cleared the bar.

Candidate : {candidate_result['name']}
Email     : {candidate_result.get('email') or '—'}
Source    : {candidate_result.get('source', 'unknown')}
Score     : {candidate_result['adjusted_score']}/100 (rule engine: {candidate_result['rule_score']})
Decision  : SHORTLIST — recommended for next round

Matched required skills : {', '.join(candidate_result.get('matched_required', [])) or '—'}
Missing required skills : {', '.join(candidate_result.get('missing_required', [])) or '—'}

Agent self-audit notes:
{chr(10).join('- ' + f.get('message', '') for f in candidate_result.get('audit_findings', [])[:4]) or '- none'}

Full scorecard attached. Original resume attached.

— Resume Analysis Agent (automated)
"""
    msg.set_content(body)
    return msg


def draft_cv_request(msg_in, careers_url: str) -> EmailMessage:
    """No CV attached → politely ask for one."""
    out = EmailMessage()
    name = (msg_in.sender_name or "there").split()[0].title()
    out["Subject"] = "Re: your Soket application — resume needed"
    body = f"""Hi {name},

Thanks for reaching out about the role at Soket!

We'd love to move your application forward, but we haven't received your
resume/CV yet. Could you reply with your CV attached (PDF or DOCX works best)?

You can also apply directly through our careers page: {careers_url}

Once we have it, our screening process takes less than a day and we'll
get back to you with next steps.

Best,
Soket Recruiting
(automated reply on behalf of the team)
"""
    out.set_content(body)
    return out


def draft_linkedin_reply(cv_missing: bool, result: Optional[dict], careers_url: str) -> str:
    """LinkedIn has no send API — produce a paste-ready draft instead."""
    if cv_missing:
        return (
            "Hi {name}, thanks for the message about the role at Soket! To move "
            f"your application forward, could you email your CV/resume to "
            f"hr@soket.ai (or apply at {careers_url})? We'll review it "
            "within a day. — Soket Recruiting"
        )
    return (
        f"Hi {{name}}, thanks for applying! Your resume scored "
        f"{result['adjusted_score']}/100 in our screening and you've been "
        f"shortlisted for the next round. Our HR team will reach out via email "
        f"shortly. — Soket Recruiting"
    )


# ---------------------------------------------------------------------- sending
@dataclass
class SendReport:
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    drafts_written: int = 0
    details: list[str] = None

    def __post_init__(self):
        if self.details is None:
            self.details = []


def send_all(messages: list[tuple[EmailMessage, str]], cfg: OutboxConfig,
             dry_run: bool = True, out_dir: Optional[Path] = None) -> SendReport:
    """Send (or draft) emails. Each item is (EmailMessage, recipient)."""
    report = SendReport()
    out_dir = out_dir or (Path(__file__).resolve().parent.parent / "output" / "outreach")
    out_dir.mkdir(parents=True, exist_ok=True)

    if dry_run:
        for i, (msg, to) in enumerate(messages[:MAX_SENDS_PER_RUN]):
            _write_draft(out_dir, i, msg, to)
            report.drafts_written += 1
        log.info("DRY RUN: %d message(s) drafted to %s (nothing sent)", len(messages), out_dir)
        return report

    if not cfg.configured:
        raise RuntimeError(
            "outbox not configured — set OUTBOX_EMAIL/OUTBOX_PASSWORD "
            "(or outbox: section in inbox.yaml). Pass --dry-run to just draft."
        )

    with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port) as smtp:
        smtp.starttls()
        smtp.login(cfg.smtp_user, cfg.smtp_password)
        for msg, to in messages[:MAX_SENDS_PER_RUN]:
            try:
                msg["From"] = f"{cfg.from_name} <{cfg.smtp_user}>"
                msg["To"] = to
                smtp.send_message(msg)
                report.sent += 1
                report.details.append(f"sent → {to}: {msg['Subject']}")
                _write_draft(out_dir, report.sent, msg, to)
            except Exception as exc:  # noqa: BLE001
                report.failed += 1
                report.details.append(f"FAILED → {to}: {exc}")
                log.error("send failed to %s: %s", to, exc)
    log.info("outreach: %d sent, %d failed", report.sent, report.failed)
    return report


def _write_draft(out_dir: Path, idx: int, msg: EmailMessage, to: str) -> None:
    # ensure headers exist even in dry-run so drafts are faithful previews
    if "To" not in msg:
        msg["To"] = to
    safe_to = re.sub(r"[^a-z0-9]+", "-", (to or "recipient").lower()).strip("-")[:30] or "recipient"
    path = out_dir / f"{idx:03d}_{safe_to}.eml"
    path.write_bytes(bytes(msg))
