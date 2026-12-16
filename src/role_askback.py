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
def send_role_question(candidate_email: str, candidate_name: str,
                       jobs: list[dict], file_ref: str) -> dict:
    """Email the candidate: 'which role are you applying for?' + valid names."""
    cfg = load_email_config()
    out = cfg["hr_outbox"]          # ask from the same account HR uses
    _, smtp_host, smtp_port = _provider_for(out["email"])

    lines = "\n".join(f"  • {j['title']}" for j in jobs)
    msg = EmailMessage()
    msg["Subject"] = "Which position are you applying for? — Soket AI Careers"
    msg["From"] = out["email"]
    msg["To"] = candidate_email
    msg.set_content(
        f"Hi {candidate_name or 'there'},\n\n"
        f"Thank you for sending us your resume{f' ({file_ref})' if file_ref else ''}.\n\n"
        f"We couldn't tell from your resume which position you're applying for.\n"
        f"Could you reply to this email with the exact name of the role?\n\n"
        f"Currently open positions:\n\n{lines}\n\n"
        f"Please use the exact role name as listed above so we can route your\n"
        f"application to the right team.\n\n"
        f"Thanks,\nThe Soket AI Recruiting Team\n"
        f"(this message was sent automatically)"
    )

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


def parse_role_from_reply(reply_text: str, jobs: list[dict]) -> dict:
    """Extract the role from a candidate's reply. Must match a live opening.

    Returns {status: matched|no_match|empty, slug?, title?, evidence}
    """
    text = (reply_text or "").strip()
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
