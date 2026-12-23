"""Ask-back flow for resumes with no detectable target role.

When a candidate doesn't mention which opening they're applying for:
  1. The agent emails them back listing the live openings, asking them to
     reply with the exact role name (must match the job portal).
  2. Their reply is parsed; the role must match a live opening exactly
     (slug or title). Fuzzy/unknown answers get one clarification round.
  3. Once matched, the CV is bound to that role and re-screened against
     that posting's rubric on the next run.

State persists in .pending_roles.json so the conversation survives restarts:
    {file_hash: {email, asked_at, file, subject, ask_count}}
"""
from __future__ import annotations

import json
import logging
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from email_bridge import load_email_config, _provider_for

log = logging.getLogger("resume-agent")

PENDING_NAME = ".pending_roles.json"
MAX_ASKS = 2          # never spam: at most 2 ask-backs per candidate


class PendingRoles:
    def __init__(self, root: Path) -> None:
        self.path = root / PENDING_NAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._data: dict = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, FileNotFoundError):
            self._data = {}

    def get(self, content_hash: str) -> Optional[dict]:
        return self._data.get(content_hash)

    def set_asked(self, content_hash: str, entry: dict) -> None:
        self._data[content_hash] = entry
        self._save()

    def resolve(self, content_hash: str) -> Optional[dict]:
        """Remove + return a pending entry once the role is answered."""
        entry = self._data.pop(content_hash, None)
        if entry:
            self._save()
        return entry

    def all_pending(self) -> dict:
        return dict(self._data)

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
        except OSError as exc:
            log.warning("could not save pending roles: %s", exc)


# --------------------------------------------------------------- ask email
def role_question(candidate_name: str, jobs: list[dict], file_ref: str,
                  custom: Optional[dict] = None, automatic: bool = False) -> dict:
    """The "which position?" email, from the editable template."""
    import email_templates as et

    values = {"first_name": et.first_name({"name": candidate_name}),
              "cv_file": file_ref or "your CV",
              "open_roles": "\n".join(f"  • {j['title']}" for j in jobs)}
    return et.render("ask_role", values, custom, automatic=automatic)


def send_role_question(candidate_email: str, candidate_name: str,
                       jobs: list[dict], file_ref: str, automatic: bool = True,
                       custom: Optional[dict] = None) -> dict:
    """Email the candidate: 'which role are you applying for?' + valid names.

    Sent from the CV inbox, so the reply lands where the agent reads it.
    """
    cfg = load_email_config()
    out = cfg.get("cv_inbox") or cfg["hr_outbox"]
    _, smtp_host, smtp_port = _provider_for(out["email"])

    mail = role_question(candidate_name, jobs, file_ref, custom, automatic)
    msg = EmailMessage()
    msg["Subject"] = mail["subject"]
    msg["From"] = out["email"]
    msg["To"] = candidate_email
    msg.set_content(mail["body"])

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
    except Exception as exc:  # noqa: BLE001
        log.error("role-question email failed to %s: %s", candidate_email, exc)
        return {"sent": False, "error": str(exc)}

    log.info("asked %s which role they're applying for (%d openings listed)",
             candidate_email, len(jobs))
    return {"sent": True, "to": candidate_email}


# ------------------------------------------------------------ reply parsing
_ROLE_WORD = r"[a-z0-9&+\- ]"
_QUOTE_START = re.compile(
    r"^(on .{3,200}wrote:?|-{2,} ?original message ?-{2,}|from: .+|sent from my .+|"
    r"_{5,}|-----+)\s*$", re.I)


def strip_quoted(text: str) -> str:
    """Only what the candidate wrote: drop the quoted copy of our question.

    Our question lists every open role, so reading the quote would match a
    role the candidate never chose.
    """
    out = []
    for line in (text or "").splitlines():
        t = line.strip()
        if t.startswith(">") or _QUOTE_START.match(t):
            if t.startswith(">"):
                continue
            break
        out.append(line)
    return "\n".join(out).strip()


def _plain_body(msg) -> str:
    plain, html = "", ""
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html") or part.get_filename():
            continue
        try:
            text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8",
                                                         errors="replace")
        except Exception:  # noqa: BLE001
            continue
        if ctype == "text/plain":
            plain += text
        else:
            html += text
    if plain:
        return plain
    # html-only reply: drop quoted blocks, then tags
    html = re.sub(r"(?is)<blockquote.*", "", html)
    html = re.sub(r'(?is)<div class="gmail_quote.*', "", html)
    html = re.sub(r"(?is)<(br|/p|/div)[^>]*>", "\n", html)
    return re.sub(r"<[^>]+>", " ", html)


def find_role_reply(candidate_email: str, since_ts: float = 0.0) -> Optional[dict]:
    """The candidate's latest reply to the role question, or None.

    Looks in the CV inbox for mail from them since we asked, without marking
    anything read. Returns {subject, body, message_id} with quotes removed.
    """
    import imaplib
    from email import policy
    from email.parser import BytesParser
    from email.utils import parsedate_to_datetime
    from email_bridge import _decode_hdr

    addr = (candidate_email or "").strip()
    if not re.fullmatch(r"[^@\s\"()]+@[^@\s\"()]+", addr):
        return None
    cfg = load_email_config()
    box = cfg["cv_inbox"]
    imap_host, _, _ = _provider_for(box["email"])
    since = since_ts or (time.time() - 14 * 86400)
    mail = imaplib.IMAP4_SSL(imap_host)
    try:
        mail.login(box["email"], box["password"])
        mail.select("INBOX", readonly=True)
        day = time.strftime("%d-%b-%Y", time.gmtime(since - 86400))
        _, data = mail.uid("search", None, f'(FROM "{addr}" SINCE {day})')
        best = None
        for uid in (data[0] or b"").split()[-10:]:
            _, md = mail.uid("fetch", uid, "(BODY.PEEK[])")
            raw = next((x[1] for x in md or [] if isinstance(x, tuple)), None)
            if not raw:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            subj = _decode_hdr(msg.get("subject", ""))
            if "which position" not in subj.lower():
                continue
            try:
                sent_at = parsedate_to_datetime(msg.get("date")).timestamp()
            except Exception:  # noqa: BLE001
                sent_at = 0.0
            if sent_at and sent_at < since:
                continue        # an answer to an earlier question
            body = strip_quoted(_plain_body(msg))
            if body and (best is None or sent_at >= best["at"]):
                best = {"subject": subj, "body": body[:3000], "at": sent_at,
                        "message_id": str(msg.get("message-id", uid.decode()))}
        return best
    finally:
        try:
            mail.logout()
        except Exception:  # noqa: BLE001
            pass


def parse_role_from_reply(reply_text: str, jobs: list[dict]) -> dict:
    """Extract the role from a candidate's reply. Must match a live opening.

    Returns {status: matched|no_match|empty, slug?, title?, evidence}
    """
    text = strip_quoted(reply_text)
    if not text:
        return {"status": "empty"}

    lowered = text.lower()

    def norm(s: str) -> str:
        return " ".join(re.sub(r"[^a-z0-9+ ]", " ", s.lower()).split())

    # 1) exact slug mention (e.g. "kernel_engineer_fm")
    for job in jobs:
        if job["slug"].lower() in lowered:
            return {"status": "matched", "slug": job["slug"],
                    "title": job["title"], "evidence": job["slug"]}

    # 2) exact full-title mention (normalized)
    for job in jobs:
        if norm(job["title"]) in norm(lowered):
            return {"status": "matched", "slug": job["slug"],
                    "title": job["title"], "evidence": job["title"]}

    # 3) distinctive keyword overlap — count how many title words appear
    best: tuple[int, Optional[dict], list] = (0, None, [])
    for job in jobs:
        key_words = [w for w in norm(job["title"]).split()
                     if len(w) >= 3 and w not in ("engineer", "scientist", "foundation", "models", "solutions")]
        hits = [w for w in key_words if w in norm(lowered)]
        if len(hits) > best[0]:
            best = (len(hits), job, hits)
    # a single rare keyword (kernel, curator, pretraining, cybersecurity…)
    # is distinctive enough to bind; common pairs need 2+
    if best[1] and best[0] >= 2:
        return {"status": "matched", "slug": best[1]["slug"],
                "title": best[1]["title"],
                "evidence": f"keyword overlap with '{best[1]['title']}'"}
    if best[1] and best[0] == 1 and best[2][0] in (
            "kernel", "curator", "pretraining", "cybersecurity", "partnerships",
            "hpc", "backend", "platform"):
        return {"status": "matched", "slug": best[1]["slug"],
                "title": best[1]["title"],
                "evidence": f"distinctive keyword '{best[2][0]}'"}

    return {"status": "no_match"}
