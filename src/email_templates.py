"""Editable wording of the emails sent to candidates.

HR edits them in the dashboard (Settings tab); they are saved under
`email_templates` in config.yaml. Anything left empty uses the default below.

Placeholders are written like {first_name}. Only the names in PLACEHOLDERS are
allowed; they are filled by plain text replacement, never by str.format, so a
template can't reach into Python objects.
"""
from __future__ import annotations

import re
from typing import Optional

KINDS = {
    "reject": "Rejection",
    "advance": "Next stage",
    "ask_role": "Which role? (CV names no role)",
}

PLACEHOLDERS = {
    "reject": {
        "first_name": "the candidate's first name",
        "role": "the role they applied for",
    },
    "advance": {
        "first_name": "the candidate's first name",
        "role": "the role they applied for",
        "scheduling": "a link to book a time if the role has one, otherwise "
                      "\"we'll contact you to schedule\"",
    },
    "ask_role": {
        "first_name": "the candidate's first name",
        "cv_file": "the CV's file name",
        "open_roles": "the list of open roles, one per line",
    },
}

DEFAULTS = {
    "reject": {
        "subject": "Update on your application — {role}",
        "body": (
            "Hi {first_name},\n\n"
            "Thank you for applying for the {role} position at Soket AI and for the time "
            "you put into your application.\n\n"
            "After careful review, we have decided not to move forward with your candidacy "
            "for this role at this time. This was a competitive process with many strong "
            "applicants, and unfortunately we cannot offer everyone a next round.\n\n"
            "We genuinely appreciate your interest in Soket AI and would encourage you to "
            "keep an eye on our careers page and apply for future openings that match your "
            "background: https://soket.ai/careers\n\n"
            "We wish you all the best in your search.\n\n"
            "Warm regards,\nThe Soket AI Recruiting Team\n"
        ),
    },
    "advance": {
        "subject": "Next steps for your application — {role}",
        "body": (
            "Hi {first_name},\n\n"
            "Thank you for applying for the {role} position at Soket AI.\n\n"
            "We enjoyed reading your application and are happy to let you know that you "
            "have moved to the next stage of our hiring process.\n\n"
            "{scheduling}\n\n"
            "We look forward to speaking with you.\n\n"
            "Warm regards,\nThe Soket AI Recruiting Team\n"
        ),
    },
    "ask_role": {
        "subject": "Which position are you applying for? — Soket AI Careers",
        "body": (
            "Hi {first_name},\n\n"
            "Thank you for sending us your resume ({cv_file}).\n\n"
            "We couldn't tell from your resume which position you're applying for.\n"
            "Could you reply to this email with the exact name of the role?\n\n"
            "Currently open positions:\n\n{open_roles}\n\n"
            "Please use the exact role name as listed above so we can route your\n"
            "application to the right team.\n\n"
            "Thanks,\nThe Soket AI Recruiting Team\n"
        ),
    },
}

SCHEDULING_LINK = ("Please pick a time for your next conversation with us here:\n{url}\n\n"
                   "If none of the times work for you, just reply to this email.")
SCHEDULING_NO_LINK = ("A member of our team will contact you shortly to schedule the next step. "
                      "If there are dates or times that do not work for you, just reply to "
                      "this email.")
AUTOMATIC_NOTE = "(this message was sent automatically)\n"

_PH = re.compile(r"\{([A-Za-z_]+)\}")
MAX_SUBJECT, MAX_BODY = 300, 20000


def templates(custom: Optional[dict]) -> dict:
    """Every template: the saved wording where there is one, else the default."""
    custom = custom if isinstance(custom, dict) else {}
    out = {}
    for kind, default in DEFAULTS.items():
        saved = custom.get(kind) if isinstance(custom.get(kind), dict) else {}
        out[kind] = {
            "subject": saved.get("subject") or default["subject"],
            "body": saved.get("body") or default["body"],
            "custom": bool(saved.get("subject") or saved.get("body")),
        }
    return out


def problem(kind: str, subject: str, body: str) -> Optional[str]:
    """Why this template can't be saved, or None."""
    if kind not in KINDS:
        return f"unknown email '{kind}'"
    if not subject.strip() or not body.strip():
        return "the subject and the message can't be empty"
    if len(subject) > MAX_SUBJECT or len(body) > MAX_BODY:
        return "the subject or the message is too long"
    if "\n" in subject:
        return "the subject must be one line"
    allowed = PLACEHOLDERS[kind]
    for name in _PH.findall(subject + body):
        if name not in allowed:
            return (f"{{{name}}} isn't a placeholder this email knows; use "
                    + ", ".join(f"{{{p}}}" for p in allowed))
    if kind == "ask_role" and "{open_roles}" not in body:
        return "the message must include {open_roles}, or candidates can't tell which roles exist"
    return None


def fill(text: str, values: dict) -> str:
    """Replace known {placeholders}; leave anything else as it is."""
    return _PH.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)


def render(kind: str, values: dict, custom: Optional[dict] = None,
           automatic: bool = False) -> dict:
    t = templates(custom)[kind]
    body = fill(t["body"], values).rstrip() + "\n"
    if automatic:
        body += AUTOMATIC_NOTE
    return {"subject": " ".join(fill(t["subject"], values).split()), "body": body}


def first_name(candidate: dict) -> str:
    if candidate.get("first_name"):
        return candidate["first_name"]
    name = (candidate.get("name") or "").strip()
    return name.split()[0].title() if name and name != "Unknown" else "there"


def scheduling(booking_url: str) -> str:
    return SCHEDULING_LINK.format(url=booking_url) if booking_url else SCHEDULING_NO_LINK
