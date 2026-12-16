"""Inbox connectors: email (IMAP) + LinkedIn messages (data-export HTML/CSV).

Both connectors normalize conversations into a common `Message` shape so the
screening pipeline treats them identically.

Email:
    Real IMAP access. Configure via inbox.yaml or env vars:
        INBOX_EMAIL, INBOX_PASSWORD (app password), INBOX_HOST, INBOX_PORT
    Gmail: imap.gmail.com:993 with an App Password (regular passwords fail).
    Outlook: outlook.office365.com:993.

LinkedIn:
    No public messaging API exists (Partner Program only). This connector
    parses LinkedIn's official data export:
        Settings → Get a copy of your data → Messages → CSV/HTML
    Export lands as messages.csv / messages.html; we extract threads,
    participants, and message bodies from it.
"""
from __future__ import annotations

import csv
import email
import html as html_lib
import imaplib
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from email.header import decode_header
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Optional

log = logging.getLogger("resume-agent")

# --------------------------------------------------------------- common type
@dataclass
class Message:
    source: str                    # "email" | "linkedin"
    thread_id: str                 # conversation identifier
    sender_name: str = ""
    sender_email: str = ""         # empty for LinkedIn
    subject: str = ""
    body_text: str = ""
    received_at: str = ""          # ISO-ish string
    attachments: list[dict] = field(default_factory=list)  # {filename, data}
    raw: dict = field(default_factory=dict)

    @property
    def has_cv(self) -> bool:
        return any(_looks_like_cv(a["filename"]) for a in self.attachments)


CV_EXTENSIONS = {".pdf", ".docx", ".doc", ".md", ".txt"}
CV_NAME_HINTS = ("resume", "cv", "curriculum", "profile")


def _looks_like_cv(filename: str) -> bool:
    name = filename.lower()
    suffix = Path(name).suffix
    if suffix not in CV_EXTENSIONS:
        return False
    # explicit hint in the name → definitely a CV
    if any(h in name for h in CV_NAME_HINTS):
        return True
    # bare PDF/DOCX without a hint is ambiguous at the Message level;
    # thread-level logic (_is_cv_attachment) makes the final call using size
    # and conversation context.
    return False


# ------------------------------------------------------------------- config
@dataclass
class InboxConfig:
    email_user: str = ""
    email_password: str = ""
    imap_host: str = ""
    imap_port: int = 993
    mailbox: str = "INBOX"
    since_days: int = 30            # only scan recent mail
    careers_keywords: tuple = ("career", "job", "position", "apply", "application",
                               "soket", "opening", "role", "hiring")

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "InboxConfig":
        cfg = cls()
        # 1) env vars
        cfg.email_user = os.environ.get("INBOX_EMAIL", "")
        cfg.email_password = os.environ.get("INBOX_PASSWORD", "")
        cfg.imap_host = os.environ.get("INBOX_HOST", "")
        if p := os.environ.get("INBOX_PORT"):
            cfg.imap_port = int(p)
        # 2) inbox.yaml overrides / fills gaps
        if path is None:
            path = Path(__file__).resolve().parent.parent / "inbox.yaml"
        if path.is_file():
            try:
                import yaml

                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                inbox = data.get("inbox", data)
                cfg.email_user = inbox.get("email", cfg.email_user)
                cfg.email_password = inbox.get("password", cfg.email_password)
                cfg.imap_host = inbox.get("imap_host", cfg.imap_host)
                cfg.imap_port = int(inbox.get("imap_port", cfg.imap_port))
                cfg.mailbox = inbox.get("mailbox", cfg.mailbox)
                cfg.since_days = int(inbox.get("since_days", cfg.since_days))
                if kws := inbox.get("careers_keywords"):
                    cfg.careers_keywords = tuple(str(k).lower() for k in kws)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read %s: %s", path, exc)
        # sensible host default from the address
        if cfg.email_user and not cfg.imap_host:
            domain = cfg.email_user.split("@")[-1].lower()
            cfg.imap_host = {
                "gmail.com": "imap.gmail.com",
                "outlook.com": "outlook.office365.com",
                "hotmail.com": "outlook.office365.com",
                "yahoo.com": "imap.mail.yahoo.com",
            }.get(domain, f"imap.{domain}")
        return cfg

    @property
    def configured(self) -> bool:
        return bool(self.email_user and self.email_password)


# --------------------------------------------------------------------- EMAIL
def fetch_email_messages(cfg: InboxConfig, limit: int = 200) -> list[Message]:
    """Fetch recent messages over IMAP; keep career-related ones with bodies."""
    if not cfg.configured:
        raise RuntimeError(
            "email not configured — set INBOX_EMAIL/INBOX_PASSWORD "
            "(or create inbox.yaml). Gmail needs an App Password."
        )
    since = (datetime.now().timetuple()[:3])
    criteria = f'(SINCE "{since[1]}-{since[2]}-{since[0]}")'.encode() \
        if False else f'(SINCE {datetime.now().strftime("%d-%b-%Y")})'.encode()

    msgs: list[Message] = []
    with imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port) as imap:
        imap.login(cfg.email_user, cfg.email_password)
        imap.select(cfg.mailbox, readonly=True)
        typ, data = imap.search(None, criteria)
        if typ != "OK":
            raise RuntimeError(f"IMAP search failed: {typ}")
        ids = data[0].split()[-limit:]
        log.info("IMAP: scanning %d message(s) since %s", len(ids),
                 datetime.now().strftime("%d-%b-%Y"))

        for num in ids:
            try:
                typ, payload = imap.fetch(num, "(RFC822)")
                if typ != "OK" or not payload or payload[0] is None:
                    continue
                msg = email.message_from_bytes(payload[0][1])
                parsed = _parse_email(msg)
                if parsed is not None:
                    msgs.append(parsed)
            except Exception as exc:  # noqa: BLE001 — one bad mail must not kill the run
                log.debug("skipping unreadable message: %s", exc)
    return msgs


def _decode_str(s: Optional[str]) -> str:
    if not s:
        return ""
    out = []
    for part, enc in decode_header(s):
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(part)
    return "".join(out)


def _parse_email(msg: email.message.Message) -> Optional[Message]:
    subject = _decode_str(msg.get("Subject", ""))
    from_addrs = getaddresses([msg.get("From", "")])
    sender_name, sender_email = (from_addrs[0] if from_addrs else ("", ""))
    date_raw = msg.get("Date", "")
    try:
        received = parsedate_to_datetime(date_raw).isoformat() if date_raw else ""
    except (TypeError, ValueError):
        received = ""

    body_text, attachments = _extract_body_and_attachments(msg)
    return Message(
        source="email",
        thread_id=f"email:{sender_email}:{subject[:40]}",
        sender_name=sender_name, sender_email=sender_email,
        subject=subject, body_text=body_text, received_at=received,
        attachments=attachments,
    )


def _extract_body_and_attachments(msg: email.message.Message) -> tuple[str, list[dict]]:
    body_parts: list[str] = []
    attachments: list[dict] = []

    def walk(part: email.message.Message) -> None:
        ctype = part.get_content_type()
        disp = str(part.get("Content-Disposition", "")).lower()
        filename = part.get_filename()
        if filename:
            fname = _decode_str(filename)
            data = part.get_payload(decode=True) or b""
            attachments.append({"filename": fname, "data": data})
            return
        if ctype == "text/plain" and "attachment" not in disp:
            data = part.get_payload(decode=True) or b""
            charset = part.get_content_charset() or "utf-8"
            body_parts.append(data.decode(charset, errors="replace"))
        elif ctype == "text/html" and "attachment" not in disp and not body_parts:
            data = part.get_payload(decode=True) or b""
            charset = part.get_content_charset() or "utf-8"
            body_parts.append(_html_to_text(data.decode(charset, errors="replace")))

    if msg.is_multipart():
        for part in msg.walk():
            walk(part)
    else:
        walk(msg)
    return "\n".join(body_parts).strip(), attachments


def _html_to_text(html: str) -> str:
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


# ------------------------------------------------------------------ LINKEDIN
def parse_linkedin_export(path: Path) -> list[Message]:
    """Parse LinkedIn messages data export (CSV or HTML) into Message objects."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _parse_linkedin_csv(path)
    if suffix in (".html", ".htm"):
        return _parse_linkedin_html(path)
    raise ValueError(f"unsupported LinkedIn export format: {path.name} (need CSV or HTML)")


def _parse_linkedin_csv(path: Path) -> list[Message]:
    msgs: list[Message] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.reader(fh, dialect)
        header = next(reader, None)
        if header:
            header = [h.strip().lower() for h in header]
        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            msgs.append(_row_to_message(row, header or []))
    return msgs


def _row_to_message(row: list[str], header: list[str]) -> Message:
    def col(*names: str) -> str:
        for n in names:
            if n in header:
                idx = header.index(n)
                return row[idx].strip() if idx < len(row) else ""
        return ""

    content = col("content", "message", "body", "text")
    sender = col("from", "sender", "sender name", "from name")
    date = col("date", "timestamp", "sent at")
    thread = col("thread", "conversation", "thread id") or f"li:{sender}"
    return Message(
        source="linkedin",
        thread_id=f"li:{_slug(thread)}",
        sender_name=sender, sender_email="",
        subject=col("subject"),
        body_text=_html_to_text(content) if "<" in content else content,
        received_at=date,
    )


def _parse_linkedin_html(path: Path) -> list[Message]:
    """Extract conversations from LinkedIn's HTML export."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    msgs: list[Message] = []
    # LinkedIn exports wrap each message in blocks with dates + profile links
    # Be tolerant: find participant names near message bodies.
    blocks = re.split(r'<div[^>]+class="[^"]*(?:message|conversation)[^"]*"', raw, flags=re.I)
    for block in blocks[1:]:
        text = _html_to_text(block)
        if len(text.strip()) < 5:
            continue
        name_m = re.search(r'linkedin\.com/in/([a-zA-Z0-9\-_%]+)', block)
        date_m = re.search(
            r'(\d{4}-\d{2}-\d{2}|\w{3}\s+\d{1,2},\s*\d{4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2})',
            text,
        )
        msgs.append(Message(
            source="linkedin",
            thread_id=f"li:{name_m.group(1) if name_m else _slug(text[:30])}",
            sender_name=(name_m.group(1).replace("-", " ").title() if name_m else ""),
            body_text=text[:4000],
            received_at=date_m.group(1) if date_m else "",
        ))
    if not msgs:
        # last resort: treat whole file as one blob and split on visible separators
        text = _html_to_text(raw)
        chunks = re.split(r"\n(?=[A-Z][a-z]+ [A-Z])", text)
        for c in chunks:
            c = c.strip()
            if len(c) > 20:
                msgs.append(Message(source="linkedin", thread_id=f"li:{_slug(c[:30])}",
                                    body_text=c[:4000]))
    return msgs


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "unknown"


# ------------------------------------------------------------------ matching
def is_career_related(msg: Message, cfg: InboxConfig) -> bool:
    """Heuristic: does this message look like a job application to us?"""
    haystack = f"{msg.subject} {msg.body_text}".lower()
    if msg.has_cv:
        return True
    if any(kw in haystack for kw in cfg.careers_keywords):
        return True
    # LinkedIn connect-note applications usually mention the careers page
    if "soket" in haystack or "career" in haystack or "job" in haystack:
        return True
    return False


def dedupe_threads(messages: list[Message]) -> list[list[Message]]:
    """Group messages by thread so one candidate = one conversation."""
    threads: dict[str, list[Message]] = {}
    for m in messages:
        threads.setdefault(m.thread_id, []).append(m)
    return [sorted(v, key=lambda m: m.received_at) for v in threads.values()]
