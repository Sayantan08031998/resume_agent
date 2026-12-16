"""Email + careers-page integration for the screening agent.

New agent capabilities:
  1. fetch_email_cvs   — IMAP: pull resume attachments from the CV inbox
  2. sync_job_page     — scrape the Soket careers page into config.yaml
                         (job requirements, required/preferred skills)
  3. notify_hr         — SMTP: email shortlisted candidates to HR

Credentials live in email_config.json (gitignored), NOT in code.
Gmail requires an App Password (regular passwords are rejected).
"""
from __future__ import annotations

import imaplib
import json
import logging
import re
import smtplib
import ssl
import time
from email import policy
from email.header import decode_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

log = logging.getLogger("resume-agent")

BASE_DIR = Path(__file__).resolve().parent.parent
CREDS_PATH = BASE_DIR / "email_config.json"

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".md", ".markdown", ".txt"}

# IMAP/SMTP hosts by provider (auto-detected from the email address)
PROVIDERS = {
    "gmail.com": ("imap.gmail.com", "smtp.gmail.com", 465),
    "googlemail.com": ("imap.gmail.com", "smtp.gmail.com", 465),
    "soket.ai": ("imap.gmail.com", "smtp.gmail.com", 465),   # Google Workspace
    "outlook.com": ("outlook.office365.com", "smtp-mail.outlook.com", 587),
    "hotmail.com": ("outlook.office365.com", "smtp-mail.outlook.com", 587),
    "yahoo.com": ("imap.mail.yahoo.com", "smtp.mail.yahoo.com", 465),
}


class EmailConfigError(Exception):
    """Raised when email credentials are missing or malformed."""


def load_email_config() -> dict:
    if not CREDS_PATH.is_file():
        raise EmailConfigError(
            f"email config not found at {CREDS_PATH}. Create it from "
            "email_config.example.json — credentials never belong in code."
        )
    cfg = json.loads(CREDS_PATH.read_text(encoding="utf-8"))
    for side in ("cv_inbox", "hr_outbox"):
        block = cfg.get(side) or {}
        if not block.get("email") or not block.get("password"):
            raise EmailConfigError(f"'{side}' needs 'email' and 'password'")
    return cfg


def _provider_for(address: str) -> tuple[str, str, int]:
    domain = address.rsplit("@", 1)[-1].lower()
    if domain not in PROVIDERS:
        raise EmailConfigError(
            f"unknown email provider '{domain}'. Add its IMAP/SMTP hosts to PROVIDERS."
        )
    return PROVIDERS[domain]


def _decode_hdr(value: str) -> str:
    out = []
    for chunk, enc in decode_header(value or ""):
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(chunk)
    return "".join(out)


# ---------------------------------------------------------------- receiving
def peek_new_cvs(since_hours: int = 24 * 30, limit: int = 50) -> dict:
    """Count unseen emails carrying resume attachments — the watch-mode probe.

    Uses BODY.PEEK so nothing is marked read and nothing is saved; it only
    answers "are there new CVs worth running the agent for?"
    """
    cfg = load_email_config()
    box = cfg["cv_inbox"]
    imap_host, _, _ = _provider_for(box["email"])
    since_date = time.strftime("%d-%b-%Y", time.gmtime(time.time() - since_hours * 3600))

    new_cv_emails = 0
    subjects: list[str] = []
    error: Optional[str] = None

    mail = imaplib.IMAP4_SSL(imap_host)
    try:
        mail.login(box["email"], box["password"])
        mail.select("INBOX")
        typ, data = mail.search(None, f"(SINCE {since_date} UNSEEN)")
        if typ != "OK":
            raise EmailConfigError(f"IMAP search failed: {typ}")
        uids = data[0].split()[-limit:]
        for uid in uids:
            # BODY.PEEK[] fetches the message WITHOUT setting \Seen
            typ, msg_data = mail.fetch(uid, "(BODY.PEEK[])")
            if typ != "OK" or not msg_data or msg_data[0] is None:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(msg_data[0][1])
            has_cv = any(
                Path(_decode_hdr(p.get_filename() or "")).suffix.lower() in SUPPORTED_EXTENSIONS
                for p in msg.iter_attachments()
            )
            if has_cv:
                new_cv_emails += 1
                subjects.append(_decode_hdr(msg.get("subject", ""))[:80])
    except (imaplib.IMAP4.error, EmailConfigError) as exc:
        error = str(exc)
    finally:
        try:
            mail.logout()
        except Exception:  # noqa: BLE001
            pass
    return {"new_cv_emails": new_cv_emails, "subjects": subjects, "error": error}


def _is_noise_attachment(fname: str, part) -> bool:
    """Heuristic filter for non-resume attachments (portal sidecars etc.)."""
    lname = fname.lower()
    # known portal/system sidecar patterns
    if re.search(r"(metadata|auto_reply|system|notification|disclaimer)", lname):
        return True
    # tiny text files are almost never resumes (real CVs are KB-sized)
    if lname.endswith(".txt"):
        try:
            payload = part.get_payload(decode=True) or b""
            if len(payload) < 400:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def fetch_email_cvs(dest_dir: Path, since_hours: int = 24 * 30,
                    subject_filter: Optional[str] = None,
                    mark_seen: bool = True, limit: int = 50) -> dict:
    """Download resume attachments from the CV inbox into dest_dir.

    Returns {"fetched": [names], "skipped": [names], "errors": [...]}.
    Only unseen messages with supported attachment types are considered.
    """
    cfg = load_email_config()
    box = cfg["cv_inbox"]
    imap_host, _, _ = _provider_for(box["email"])
    dest_dir.mkdir(parents=True, exist_ok=True)

    fetched, skipped, errors = [], [], []
    subjects_out: dict[str, str] = {}   # saved file -> email subject it came with
    seen_marker = dest_dir.parent / ".email_seen_uids.json"
    # marker maps uid -> [saved filenames]; entries whose files have vanished
    # from disk are dropped so those emails get re-fetched (self-healing)
    seen_uids: dict[str, list[str]] = {}
    if seen_marker.is_file():
        try:
            raw = json.loads(seen_marker.read_text())
            if isinstance(raw, list):          # legacy format: bare uid list
                seen_uids = {u: [] for u in raw}
            elif isinstance(raw, dict):
                seen_uids = {str(k): list(v) for k, v in raw.items()}
        except (json.JSONDecodeError, OSError):
            seen_uids = {}
    # drop stale entries: uid counts as processed only if its file still exists
    seen_uids = {
        uid: files for uid, files in seen_uids.items()
        if any((dest_dir / f).is_file() for f in files)
    }

    since_date = time.strftime("%d-%b-%Y", time.gmtime(time.time() - since_hours * 3600))

    mail = imaplib.IMAP4_SSL(imap_host)
    try:
        mail.login(box["email"], box["password"])
        mail.select("INBOX")
        query = f'(SINCE {since_date} UNSEEN)'
        typ, data = mail.search(None, query)
        if typ != "OK":
            raise EmailConfigError(f"IMAP search failed: {typ}")
        uids = data[0].split()[-limit:]
        log.info("cv inbox: %d unseen message(s) since %s", len(uids), since_date)

        for uid in uids:
            if uid.decode() in seen_uids:
                continue
            typ, msg_data = mail.fetch(uid, "(RFC822)")
            if typ != "OK" or not msg_data or msg_data[0] is None:
                continue
            raw = msg_data[0][1]
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            subject = _decode_hdr(msg.get("subject", ""))

            if subject_filter and subject_filter.lower() not in subject.lower():
                continue

            got_any = False
            for part in msg.iter_attachments():
                fname = part.get_filename() or ""
                fname = _decode_hdr(fname)
                suffix = Path(fname).suffix.lower()
                if suffix not in SUPPORTED_EXTENSIONS:
                    if fname:
                        skipped.append(fname)
                    continue
                # filter out portal/system noise: metadata sidecars, tiny
                # auto-generated txt files that are not real resumes
                if _is_noise_attachment(fname, part):
                    skipped.append(fname)
                    log.info("skipped noise attachment %r from %r", fname, subject[:50])
                    continue
                safe = re.sub(r"[^\w.\-]", "_", fname) or f"resume_{uid.decode()}{suffix}"
                target = dest_dir / safe
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                target.write_bytes(payload)
                fetched.append(safe)
                subjects_out[safe] = subject[:200]   # role signal for job matching
                got_any = True
                log.info("saved attachment %r from email %r", safe, subject[:60])
            if got_any and mark_seen:
                mail.store(uid, "+FLAGS", "\\Seen")
                seen_uids[uid.decode()] = list(fetched)
    except imaplib.IMAP4.error as exc:
        errors.append(f"IMAP auth/connection error: {exc}")
        log.error("IMAP failed: %s (check password / app-password / IMAP enabled)", exc)
    finally:
        try:
            mail.logout()
        except Exception:  # noqa: BLE001
            pass

    try:
        seen_marker.write_text(json.dumps(seen_uids, indent=0))
    except OSError:
        pass
    return {"fetched": fetched, "skipped": skipped, "errors": errors,
            "subjects": subjects_out}


# ------------------------------------------------------------------ sending
def notify_hr(shortlisted: list[dict], job_title: str, report_path: Optional[Path] = None,
              dry_run: bool = False, test_send: bool = False) -> dict:
    """Send HR a summary email listing shortlisted candidates.

    Each entry in `shortlisted`: {name, email, score, matched_required, file}
    Attaches the summary report when report_path is given.

    test_send=True stamps the subject and body with [TEST] so a manual
    delivery check can never be mistaken for a real screening result.
    """
    cfg = load_email_config()
    out = cfg["hr_outbox"]
    _, smtp_host, smtp_port = _provider_for(out["email"])

    # ---- consistency guard: body must agree with the attached report -----
    if report_path and Path(report_path).is_file():
        report_text = Path(report_path).read_text(encoding="utf-8")
        m = re.search(r"Shortlisted \(next round\):\s*\**(\d+)\**", report_text)
        report_count = int(m.group(1)) if m else -1
        if report_count >= 0 and report_count != len(shortlisted):
            return {
                "sent": False,
                "error": (
                    f"refused to send: email lists {len(shortlisted)} shortlisted but the "
                    f"attached report says {report_count} — data mismatch, likely stale or "
                    "fabricated inputs"
                ),
            }

    rows = "\n".join(
        f"{i}. {c['name']} — score {c.get('score', '?')}/100"
        + (f" ({c['email']})" if c.get("email") else "")
        + (f"\n   Applied for: {c['target_role']}" if c.get("target_role") else "")
        + (f"\n   Matched: {', '.join(c['matched_required'])}" if c.get("matched_required") else "")
        for i, c in enumerate(shortlisted, 1)
    )

    tag = "[TEST] " if test_send else ""
    banner = ("\n⚠ TEST MESSAGE — the candidate list below is synthetic delivery-check "
              "data, NOT a real screening result. Disregard for hiring decisions.\n"
              ) if test_send else ""

    msg = EmailMessage()
    msg["Subject"] = f"{tag}[Resume Agent] {len(shortlisted)} shortlisted candidate(s) — {job_title}"
    msg["From"] = out["email"]
    msg["To"] = out.get("to") or out["email"]
    msg.set_content(
        f"Hi,\n\n{banner}"
        f"The resume screening agent has completed a run for '{job_title}'.\n\n"
        f"Shortlisted candidates (next round):\n\n{rows}\n\n"
        f"Full scorecards and routed resumes are in the agent's output folders.\n"
        f"This message was generated automatically — please reply to discuss any candidate.\n"
    )

    if report_path and Path(report_path).is_file():
        msg.add_attachment(
            Path(report_path).read_bytes(),
            maintype="text", subtype="markdown", filename=Path(report_path).name,
        )

    if dry_run:
        log.info("DRY-RUN hr email: would send %s to %s", msg["Subject"], msg["To"])
        return {"sent": False, "dry_run": True, "to": msg["To"], "subject": msg["Subject"]}
    ctx = ssl.create_default_context()
    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx) as s:
                s.login(out["email"], out["password"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port) as s:
                s.starttls(context=ctx)
                s.login(out["email"], out["password"])
                s.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        log.error("SMTP auth failed: %s (Gmail needs an App Password)", exc)
        return {"sent": False, "error": f"auth failed: {exc}"}
    except smtplib.SMTPException as exc:
        log.error("SMTP send failed: %s", exc)
        return {"sent": False, "error": str(exc)}

    log.info("HR notified: %s -> %s", msg["Subject"], msg["To"])
    return {"sent": True, "to": msg["To"], "subject": msg["Subject"]}


# ------------------------------------------------------ candidate status mail
def notify_candidate_rejection(candidate: dict, job_title: str,
                               dry_run: bool = False) -> dict:
    """Send a candidate the (polite) 'not moving forward' update.

    candidate: {name, email, file?, target_role?}
    Never reveals scores or skill-level feedback — only the decision.
    """
    name = (candidate.get("name") or "there").split()[0].title()
    to_addr = (candidate.get("email") or "").strip()
    if not to_addr:
        return {"sent": False, "reason": "no email address on resume"}

    role = candidate.get("target_role") or job_title
    cfg = load_email_config()
    out = cfg["hr_outbox"]
    _, smtp_host, smtp_port = _provider_for(out["email"])

    msg = EmailMessage()
    msg["Subject"] = f"Update on your application — {role}"
    msg["From"] = out["email"]
    msg["To"] = to_addr
    msg.set_content(
        f"Hi {name},\n\n"
        f"Thank you for applying for the {role} position at Soket AI and for "
        f"the time you put into your application.\n\n"
        f"After careful review, we have decided not to move forward with your "
        f"candidacy for this role at this time. This was a competitive process "
        f"with many strong applicants, and unfortunately we cannot offer "
        f"everyone a next round.\n\n"
        f"We genuinely appreciate your interest in Soket AI and would encourage "
        f"you to keep an eye on our careers page and apply for future openings "
        f"that match your background: https://soket.ai/careers\n\n"
        f"We wish you all the best in your search.\n\n"
        f"Warm regards,\nThe Soket AI Recruiting Team\n"
        f"(this message was sent automatically)\n"
    )

    if dry_run:
        log.info("DRY-RUN rejection email: would send '%s' to %s",
                 msg["Subject"], to_addr)
        return {"sent": False, "dry_run": True, "to": to_addr,
                "subject": msg["Subject"]}

    ctx = ssl.create_default_context()
    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=30) as s:
                s.login(out["email"], out["password"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as s:
                s.starttls(context=ctx)
                s.login(out["email"], out["password"])
                s.send_message(msg)
    except Exception as exc:  # noqa: BLE001 — never fatal to the run
        log.error("rejection email failed to %s: %s", to_addr, exc)
        return {"sent": False, "error": str(exc)}

    log.info("rejection notice sent to %s (%s)", to_addr, candidate.get("file", ""))
    return {"sent": True, "to": to_addr, "subject": msg["Subject"]}
