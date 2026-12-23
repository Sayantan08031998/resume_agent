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
            if len(payload) < 200:   # the CV content check handles the rest
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


INBOX_LOG_NAME = ".inbox_log.json"
SEEN_NAME = ".email_seen_uids.json"
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024


def _attachment_text(fname: str, payload: bytes) -> str:
    """Text of an attachment, read from a temporary copy ("" if unreadable)."""
    import tempfile

    from parser import extract_text

    suffix = Path(fname).suffix.lower()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"attachment{suffix}"
        path.write_bytes(payload)
        try:
            return extract_text(path)
        except Exception:  # noqa: BLE001 — unreadable means "unsure", not a crash
            return ""


def _role_words() -> list[str]:
    try:
        from roles import open_roles
        out = []
        for r in open_roles().values():
            out.append(r["title"].lower())
            out.extend(r.get("signals", []))
        return sorted(set(out), key=len, reverse=True)
    except Exception:  # noqa: BLE001
        return []


def _append_inbox_log(log_path: Optional[Path], entries: list[dict]) -> None:
    if not log_path or not entries:
        return
    try:
        old = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else []
    except (OSError, json.JSONDecodeError):
        old = []
    try:
        log_path.write_text(json.dumps((old + entries)[-300:], indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("could not write inbox log: %s", exc)


def _save_attachment(dest_dir: Path, fname: str, payload: bytes, uid: str) -> str:
    suffix = Path(fname).suffix.lower()
    safe = re.sub(r"[^\w.\-]", "_", fname) or f"resume_{uid}{suffix}"
    target = dest_dir / safe
    if target.exists() and target.read_bytes() != payload:
        n = 2
        while (dest_dir / f"{Path(safe).stem}_{n}{suffix}").exists():
            n += 1
        target = dest_dir / f"{Path(safe).stem}_{n}{suffix}"
    target.write_bytes(payload)
    return target.name


def judge_message(msg, uid: str, own: set[str], options: dict,
                  role_words: Optional[list[str]] = None) -> dict:
    """Decide what to do with one email. Pure: reads nothing from the network.

    Returns {"uid", "from", "subject", "at", "verdict", "reasons",
             "attachments": [{"name", "action", "why", "payload"?}]}.
    verdict: "saved" (some attachment is a CV), "review" (a close call held
    for HR), "skipped" (nothing to screen) or "no_attachment".
    """
    from mail_filter import (decide, email_signals, is_trusted, looks_like_cv,
                             sender_block)

    sender = _decode_hdr(msg.get("from", ""))
    subject = _decode_hdr(msg.get("subject", ""))
    entry = {"uid": uid, "from": sender[:120], "subject": subject[:200],
             "at": msg.get("date", ""), "attachments": [], "reasons": []}
    parts = []
    for part in msg.iter_attachments():
        fname = _decode_hdr(part.get_filename() or "")
        if fname:
            parts.append((fname, part))
    if not any(Path(f).suffix.lower() in SUPPORTED_EXTENSIONS for f, _ in parts):
        entry["verdict"] = "no_attachment"
        return entry
    blocked = sender_block(sender, own, options.get("ignore_senders") or [])
    if blocked:
        entry.update(verdict="skipped", reasons=[blocked])
        return entry
    body = ""
    try:
        b = msg.get_body(preferencelist=("plain", "html"))
        body = b.get_content() if b else ""
    except Exception:  # noqa: BLE001
        pass
    headers = {k.lower(): str(v) for k, v in msg.items()
               if k.lower() in ("list-id", "list-unsubscribe", "precedence", "auto-submitted", "from")}
    pos, neg = email_signals(subject, body, [f for f, _ in parts],
                             role_words if role_words is not None else _role_words(), headers)
    trusted = is_trusted(sender, options.get("trusted_senders") or [])
    for fname, part in parts:
        suffix = Path(fname).suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            entry["attachments"].append({"name": fname, "action": "skip",
                                         "why": f"{suffix or 'no'} file type is not read"})
            continue
        if _is_noise_attachment(fname, part):
            entry["attachments"].append({"name": fname, "action": "skip",
                                         "why": "a system or portal file, not a CV"})
            continue
        payload = part.get_payload(decode=True) or b""
        if not payload:
            continue
        if len(payload) > MAX_ATTACHMENT_BYTES:
            entry["attachments"].append({"name": fname, "action": "skip", "why": "larger than 15 MB"})
            continue
        cv = looks_like_cv(_attachment_text(fname, payload))
        action, why = decide(cv, pos, neg, trusted)
        entry["attachments"].append({"name": fname, "action": action, "why": why,
                                     "payload": payload})
    actions = {a["action"] for a in entry["attachments"]}
    entry["verdict"] = "saved" if "save" in actions else "review" if "review" in actions else "skipped"
    entry["reasons"] = pos + neg
    return entry


def fetch_email_cvs(dest_dir: Path, since_hours: int = 24 * 30,
                    subject_filter: Optional[str] = None,
                    mark_seen: bool = True, limit: int = 100,
                    log_path: Optional[Path] = None, options: Optional[dict] = None) -> dict:
    """Save the CVs from new emails in the CV inbox into dest_dir.

    Every unread email from the last since_hours is looked at once (tracked by
    its permanent IMAP UID). Only attachments that pass mail_filter are saved;
    emails that gave a CV are marked read, the rest stay unread for people.
    Decisions go to log_path. Returns {"fetched", "skipped", "review",
    "errors", "subjects"}.
    """
    cfg = load_email_config()
    box = cfg["cv_inbox"]
    imap_host, _, _ = _provider_for(box["email"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    options = options or {}
    own = {box["email"].lower(), cfg["hr_outbox"]["email"].lower()}

    fetched, skipped, review, errors, logged = [], [], [], [], []
    subjects_out: dict[str, str] = {}   # saved file -> email subject it came with
    seen_marker = (log_path.parent if log_path else dest_dir.parent) / SEEN_NAME
    seen: dict = {}
    try:
        raw = json.loads(seen_marker.read_text()) if seen_marker.is_file() else {}
        seen = raw if isinstance(raw, dict) and "uids" in raw else {}
    except (json.JSONDecodeError, OSError):
        seen = {}
    since_date = time.strftime("%d-%b-%Y", time.gmtime(time.time() - since_hours * 3600))
    role_words = _role_words()
    no_attachment = 0

    mail = imaplib.IMAP4_SSL(imap_host)
    try:
        mail.login(box["email"], box["password"])
        typ, sel = mail.select("INBOX")
        validity = ""
        try:
            validity = mail.response("UIDVALIDITY")[1][0].decode()
        except Exception:  # noqa: BLE001
            pass
        if seen.get("validity") != validity:     # mailbox was rebuilt: UIDs mean new things
            seen = {"validity": validity, "uids": {}}
        typ, data = mail.uid("search", None, f"(SINCE {since_date} UNSEEN)")
        if typ != "OK":
            raise EmailConfigError(f"IMAP search failed: {typ}")
        new_uids = [u.decode() for u in data[0].split() if u.decode() not in seen["uids"]]
        log.info("cv inbox: %d new unread email(s) since %s", len(new_uids), since_date)
        if len(new_uids) > limit:
            log.info("cv inbox: looking at the oldest %d now, the rest on the next run", limit)
        for uid in new_uids[:limit]:
            typ, msg_data = mail.uid("fetch", uid, "(BODY.PEEK[])")
            raw_msg = next((p[1] for p in msg_data or [] if isinstance(p, tuple)), None)
            if typ != "OK" or raw_msg is None:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(raw_msg)
            if subject_filter and subject_filter.lower() not in _decode_hdr(
                    msg.get("subject", "")).lower():
                continue
            entry = judge_message(msg, uid, own, options, role_words)
            seen["uids"][uid] = entry["verdict"]
            if entry["verdict"] == "no_attachment":
                no_attachment += 1
                continue
            for a in entry["attachments"]:
                payload = a.pop("payload", None)
                if a["action"] == "save" and payload:
                    name = _save_attachment(dest_dir, a["name"], payload, uid)
                    a["saved_as"] = name
                    fetched.append(name)
                    subjects_out[name] = entry["subject"]   # role signal for matching
                    log.info("saved CV %r from %r: %s", name, entry["subject"][:60], a["why"])
                elif a["action"] == "review":
                    review.append(a["name"])
                    log.info("held %r for HR review: %s", a["name"], a["why"])
                else:
                    skipped.append(a["name"])
                    log.info("skipped %r: %s", a["name"], a["why"])
            if entry["verdict"] == "skipped" and not entry["attachments"]:
                log.info("skipped email %r: %s", entry["subject"][:60], "; ".join(entry["reasons"]))
            if entry["verdict"] == "saved" and mark_seen:
                mail.uid("store", uid, "+FLAGS", "\\Seen")
            entry["checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            logged.append(entry)
    except (imaplib.IMAP4.error, OSError) as exc:
        errors.append(f"IMAP auth/connection error: {exc}")
        log.error("IMAP failed: %s (check password / app-password / IMAP enabled)", exc)
    finally:
        try:
            mail.logout()
        except Exception:  # noqa: BLE001
            pass

    # keep the most recent 5000 UIDs: enough to never look at an email twice
    if len(seen.get("uids", {})) > 5000:
        keep = sorted(seen["uids"], key=int)[-5000:]
        seen["uids"] = {u: seen["uids"][u] for u in keep}
    try:
        seen_marker.write_text(json.dumps(seen))
    except OSError:
        pass
    _append_inbox_log(log_path, logged)
    if no_attachment:
        log.info("cv inbox: %d email(s) had no attachment and were left alone", no_attachment)
    return {"fetched": fetched, "skipped": skipped, "review": review, "errors": errors,
            "subjects": subjects_out, "no_attachment": no_attachment}


def fetch_by_uid(uid: str, dest_dir: Path, log_path: Optional[Path] = None) -> list[str]:
    """HR says "screen it anyway": save every readable attachment of one email."""
    cfg = load_email_config()
    box = cfg["cv_inbox"]
    imap_host, _, _ = _provider_for(box["email"])
    if not re.fullmatch(r"\d+", uid):
        raise ValueError("bad email id")
    saved = []
    mail = imaplib.IMAP4_SSL(imap_host)
    try:
        mail.login(box["email"], box["password"])
        mail.select("INBOX")
        typ, msg_data = mail.uid("fetch", uid, "(BODY.PEEK[])")
        raw_msg = next((p[1] for p in msg_data or [] if isinstance(p, tuple)), None)
        if typ != "OK" or raw_msg is None:
            raise FileNotFoundError("that email is no longer in the inbox")
        msg = BytesParser(policy=policy.default).parsebytes(raw_msg)
        for part in msg.iter_attachments():
            fname = _decode_hdr(part.get_filename() or "")
            payload = part.get_payload(decode=True) or b""
            if Path(fname).suffix.lower() in SUPPORTED_EXTENSIONS and payload \
                    and len(payload) <= MAX_ATTACHMENT_BYTES:
                saved.append(_save_attachment(dest_dir, fname, payload, uid))
        if saved:
            mail.uid("store", uid, "+FLAGS", "\\Seen")
    finally:
        try:
            mail.logout()
        except Exception:  # noqa: BLE001
            pass
    if log_path and log_path.is_file():
        try:
            entries = json.loads(log_path.read_text(encoding="utf-8"))
            for e in entries:
                if e.get("uid") == uid:
                    e["verdict"] = "saved"
                    e["accepted_by_hr"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    for a in e.get("attachments", []):
                        if a["name"] in saved or a["action"] != "skip":
                            a["action"] = "save"
            log_path.write_text(json.dumps(entries, indent=1), encoding="utf-8")
        except (OSError, json.JSONDecodeError):
            pass
    return saved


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

    def _row(i: int, c: dict, show_role: bool) -> str:
        return (f"{i}. {c['name']} — score {c.get('score', '?')}/100"
                + (f" ({c['email']})" if c.get("email") else "")
                + (f"\n   Applied for: {c['target_role']}" if show_role and c.get("target_role") else "")
                + (f"\n   Matched: {', '.join(c['matched_required'])}" if c.get("matched_required") else ""))

    by_role: dict[str, list[dict]] = {}
    for c in shortlisted:
        by_role.setdefault(c.get("target_role") or "Unassigned role", []).append(c)
    if len(by_role) > 1:
        # several roles: one section per role, best score first
        rows = "\n\n".join(
            f"{role} ({len(cands)})\n" + "\n".join(
                _row(i, c, False) for i, c in enumerate(
                    sorted(cands, key=lambda c: -(c.get("score") or 0)), 1))
            for role, cands in sorted(by_role.items()))
    else:
        rows = "\n".join(_row(i, c, True) for i, c in enumerate(shortlisted, 1))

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
CANDIDATE_EMAIL_KINDS = ("reject", "advance")


def email_ready() -> tuple[bool, str]:
    """(True, "") when email_config.json can send mail, else (False, why not)."""
    if not CREDS_PATH.exists():
        return False, "email is not set up (no email_config.json)"
    try:
        cfg = load_email_config()
        _provider_for(cfg["hr_outbox"]["email"])
        if not cfg["hr_outbox"].get("password"):
            return False, "hr_outbox has no password in email_config.json"
    except Exception as exc:  # noqa: BLE001 — bad config is reported, not raised
        return False, f"email_config.json problem: {exc}"
    return True, ""


def candidate_email(kind: str, candidate: dict, role: str,
                    automatic: bool = False, booking_url: str = "") -> dict:
    """Default subject and body for a candidate status email.

    kind: "reject" (not moving forward) or "advance" (moved to the next stage).
    Never reveals scores or skill-level feedback, only the decision.
    """
    if kind not in CANDIDATE_EMAIL_KINDS:
        raise ValueError(f"unknown email kind '{kind}'")
    name = candidate.get("first_name") or (candidate.get("name") or "there").split()[0].title()
    if kind == "reject":
        subject = f"Update on your application — {role}"
        body = (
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
        )
    else:
        subject = f"Next steps for your application — {role}"
        body = (
            f"Hi {name},\n\n"
            f"Thank you for applying for the {role} position at Soket AI.\n\n"
            f"We enjoyed reading your application and are happy to let you know "
            f"that you have moved to the next stage of our hiring process.\n\n"
            + (f"Please pick a time for your next conversation with us here:\n"
               f"{booking_url}\n\n"
               f"If none of the times work for you, just reply to this email.\n\n"
               if booking_url else
               f"A member of our team will contact you shortly to schedule the next "
               f"step. If there are dates or times that do not work for you, just "
               f"reply to this email.\n\n") +
            f"We look forward to speaking with you.\n\n"
            f"Warm regards,\nThe Soket AI Recruiting Team\n"
        )
    if automatic:
        body += "(this message was sent automatically)\n"
    return {"subject": subject, "body": body}


def send_candidate_email(to_addr: str, subject: str, body: str,
                         dry_run: bool = False) -> dict:
    """Send one plain-text email to a candidate from hr_outbox."""
    return send_candidate_emails([(to_addr, subject, body)], dry_run=dry_run)[0]


def send_candidate_emails(messages: list[tuple[str, str, str]],
                          dry_run: bool = False) -> list[dict]:
    """Send several (to, subject, body) emails over one connection.

    Returns one result per message, in order. A failure on one message does
    not stop the rest; a failed connection or login fails them all.
    """
    results: list[Optional[dict]] = [None] * len(messages)
    todo = []
    for i, (to_addr, subject, body) in enumerate(messages):
        to_addr = (to_addr or "").strip()
        if not to_addr:
            results[i] = {"sent": False, "reason": "no email address on resume"}
        elif dry_run:
            log.info("DRY-RUN candidate email: would send '%s' to %s", subject, to_addr)
            results[i] = {"sent": False, "dry_run": True, "to": to_addr, "subject": subject}
        else:
            todo.append((i, to_addr, subject, body))
    if not todo:
        return results  # type: ignore[return-value]

    cfg = load_email_config()
    out = cfg["hr_outbox"]
    _, smtp_host, smtp_port = _provider_for(out["email"])
    ctx = ssl.create_default_context()
    try:
        if smtp_port == 465:
            conn = smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=30)
        else:
            conn = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
        with conn as s:
            if smtp_port != 465:
                s.starttls(context=ctx)
            s.login(out["email"], out["password"])
            for i, to_addr, subject, body in todo:
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = out["email"]
                msg["To"] = to_addr
                msg.set_content(body)
                try:
                    s.send_message(msg)
                    results[i] = {"sent": True, "to": to_addr, "subject": subject}
                    log.info("candidate email sent to %s: %s", to_addr, subject)
                except Exception as exc:  # noqa: BLE001 — keep sending the rest
                    log.error("candidate email failed to %s: %s", to_addr, exc)
                    results[i] = {"sent": False, "to": to_addr, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — reported to the caller, never raised
        log.error("could not send candidate emails: %s", exc)
        for i, to_addr, _subject, _body in todo:
            if results[i] is None:
                results[i] = {"sent": False, "to": to_addr, "error": str(exc)}
    return results  # type: ignore[return-value]


def check_bounces(known_addresses: set[str], since_days: int = 14) -> list[dict]:
    """Find 'could not deliver' replies in the HR outbox for addresses we emailed.

    Reads without marking anything as read. Returns
    [{"to", "reason", "at", "message_id"}]. Raises on connection problems.
    """
    cfg = load_email_config()
    out = cfg["hr_outbox"]
    imap_host, _, _ = _provider_for(out["email"])
    known = {a.strip().lower() for a in known_addresses if a}
    found = []
    since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - since_days * 86400))
    imap = imaplib.IMAP4_SSL(imap_host, 993)
    try:
        imap.login(out["email"], out["password"])
        imap.select("INBOX", readonly=True)
        _, data = imap.search(None, f'(SINCE {since} OR FROM "mailer-daemon" FROM "postmaster")')
        for num in (data[0] or b"").split()[-200:]:
            _, msg_data = imap.fetch(num, "(BODY.PEEK[])")
            raw = next((p[1] for p in msg_data if isinstance(p, tuple)), b"")
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            text = raw.decode("utf-8", errors="replace")
            recips = set()
            for hdr in msg.get_all("X-Failed-Recipients", []) or []:
                recips.update(a.strip().lower() for a in str(hdr).split(","))
            recips.update(m.lower() for m in re.findall(
                r"(?im)^Final-Recipient:\s*rfc822;\s*<?([^>\s]+)>?", text))
            hits = recips & known
            if not hits:   # fall back to any known address in the bounce text
                hits = {a for a in known if a in text.lower()}
            reason = ""
            m = re.search(r"(?im)^Diagnostic-Code:\s*(?:smtp;)?\s*(.+)$", text)
            if m:
                reason = m.group(1).strip()[:200]
            for to in sorted(hits):
                found.append({"to": to, "reason": reason or _decode_hdr(msg.get("Subject", "")),
                              "at": msg.get("Date", ""),
                              "message_id": (msg.get("Message-ID") or f"num-{num.decode()}").strip()})
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    return found


def notify_candidate_rejection(candidate: dict, job_title: str,
                               dry_run: bool = False) -> dict:
    """The automatic 'not moving forward' update (notifications.reject_emails)."""
    if not (candidate.get("email") or "").strip():
        return {"sent": False, "reason": "no email address on resume"}
    role = candidate.get("target_role") or job_title
    mail = candidate_email("reject", candidate, role, automatic=True)
    out = send_candidate_email(candidate["email"], mail["subject"], mail["body"],
                               dry_run=dry_run)
    if out.get("sent"):
        log.info("rejection notice sent (%s)", candidate.get("file", ""))
    return out
