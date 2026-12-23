"""Decide which emails in the CV inbox carry a CV, and which do not.

The CV inbox also gets invoices, newsletters, meeting invites, bounces and
replies. Every email with an attachment goes through three checks:

1. Sender. Bounces (mailer-daemon, postmaster), this agent's own addresses,
   and anyone in inbox.ignore_senders are skipped outright.
2. The attachment itself. Its text must read like a CV: contact details plus
   CV sections (experience, education, skills...) and no invoice or contract
   wording. This is the deciding check.
3. The email. It only settles the close calls (a scanned PDF with no
   readable text, or a short CV): newsletters, mailing lists, automated
   senders and invoice-type subjects are skipped; words like "application",
   "resume" or a role title get it screened; with neither, it is held for HR
   ("review").

The dashboard shows only emails that were screened or held for review.
Skipped emails stay unread in the mailbox and are only noted in
output/.inbox_log.json, for troubleshooting.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# ------------------------------------------------------------------ senders
BOUNCE_SENDERS = ("mailer-daemon", "postmaster", "mail-daemon")
AUTOMATED_HINTS = ("noreply", "no-reply", "donotreply", "do-not-reply", "notifications@",
                   "newsletter", "marketing@", "billing@", "invoice", "accounts@")

# --------------------------------------------------------------- email words
APPLY_WORDS = ("resume", "résumé", "curriculum vitae", " cv", "cv ", "cv_", "cv.", "_cv",
               "application", "applying", "apply", "candidature", "job", "position",
               "opening", "vacancy", "internship", "intern ", "career", "careers",
               "role", "hiring", "referral", "referred", "biodata", "portfolio")
NOT_APPLY_WORDS = ("invoice", "receipt", "payment", "purchase order", "quotation", "quote #",
                   "statement", "bill ", "billing", "order #", "order confirmation",
                   "contract", "agreement", "nda", "proposal", "webinar", "newsletter",
                   "unsubscribe", "meeting", "minutes of", "agenda", "press release",
                   "subscription", "renewal", "tax", "gst")

# ------------------------------------------------------------ document words
CV_SECTIONS = {
    "experience": r"(work|professional|employment|relevant)?\s*(experience|history)",
    "education": r"education|academic|qualifications?",
    "skills": r"(technical\s+)?skills|technologies|tech stack|competencies",
    "projects": r"projects?",
    "summary": r"summary|profile|objective|about me",
    "certifications": r"certifications?|courses|achievements|awards|publications",
}
DOC_NOT_CV = ("invoice", "bill to", "ship to", "amount due", "total amount", "subtotal",
              "gstin", "hsn", "purchase order", "quotation", "payment terms", "remit to",
              "this agreement", "hereinafter", "whereas", "terms and conditions",
              "non-disclosure", "minutes of the meeting", "unsubscribe", "balance due")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"(?:\+?\d[\d\s().-]{8,}\d)")
YEAR_RE = re.compile(r"\b(19[89]\d|20[0-4]\d)\b")


@dataclass
class CvCheck:
    verdict: str                     # "cv" | "not_cv" | "unsure"
    reasons: list[str] = field(default_factory=list)


def looks_like_cv(text: str) -> CvCheck:
    """Does this document read like a CV? Judged on its text only."""
    t = (text or "").lower()
    words = len(t.split())
    if words < 15:
        return CvCheck("unsure", ["almost no readable text (a scanned or image file?)"])
    heads = [name for name, pat in CV_SECTIONS.items()
             if re.search(rf"(^|\n)\s*[#*\-•]*\s*({pat})\s*[:\-–]?\s*($|\n)", t)]
    if len(heads) < 2:   # some CVs run headings into the text
        heads = [name for name, pat in CV_SECTIONS.items() if re.search(rf"\b({pat})\b", t)]
    not_cv = [w for w in DOC_NOT_CV if w in t]
    contact = bool(EMAIL_RE.search(t)) or bool(PHONE_RE.search(t))
    years = len(set(YEAR_RE.findall(t)))
    reasons = []
    if heads:
        reasons.append("CV sections: " + ", ".join(heads))
    if not_cv:
        reasons.append("non-CV wording: " + ", ".join(not_cv[:4]))
    if not contact:
        reasons.append("no email or phone number")

    if len(not_cv) >= 2 and len(heads) < 3:
        return CvCheck("not_cv", reasons)
    if len(heads) >= 3 and contact and years >= 1:
        return CvCheck("cv", reasons)
    if len(heads) >= 2 and contact and not not_cv:
        return CvCheck("cv", reasons)
    if len(heads) <= 1 and (not contact or not_cv):
        return CvCheck("not_cv", reasons or ["no CV sections"])
    return CvCheck("unsure", reasons or ["only some signs of a CV"])


# ------------------------------------------------------------------ the email
def _addr(sender: str) -> str:
    m = EMAIL_RE.search(sender or "")
    return m.group(0).lower() if m else (sender or "").strip().lower()


def sender_block(sender: str, own_addresses: set[str], ignore: list[str]) -> str:
    """Why this sender is skipped outright, or "" when it may send CVs."""
    a = _addr(sender)
    if any(a.startswith(b) for b in BOUNCE_SENDERS):
        return "a bounce or delivery report"
    if a in own_addresses:
        return "sent by this agent's own mailbox"
    for rule in ignore or []:
        rule = str(rule).strip().lower()
        if rule and (a == rule or a.endswith("@" + rule.lstrip("@")) or a.endswith("." + rule.lstrip("@"))):
            return f"sender is on inbox.ignore_senders ({rule})"
    return ""


def is_trusted(sender: str, trusted: list[str]) -> bool:
    a = _addr(sender)
    return any(a == r or a.endswith("@" + r.lstrip("@")) or a.endswith("." + r.lstrip("@"))
               for r in (str(x).strip().lower() for x in trusted or []) if r)


def email_signals(subject: str, body: str, file_names: list[str],
                  role_words: list[str], headers: dict) -> tuple[list[str], list[str]]:
    """(signs it is an application, signs it is not) from the email around the attachment."""
    subj = f" {subject or ''} ".lower()
    text = f" {subject or ''} {(body or '')[:3000]} ".lower()
    names = " ".join(f" {n} " for n in file_names).lower().replace("-", "_")
    pos, neg = [], []
    hits = sorted({w.strip() for w in APPLY_WORDS if w in text})
    if hits:
        pos.append("mentions " + ", ".join(hits[:4]))
    fname_hits = [w for w in ("resume", "cv", "curriculum", "biodata")
                  if re.search(rf"(^|[\s_.]){w}([\s_.]|$)", names)]
    if fname_hits:
        pos.append("file is named like a CV")
    roles = [r for r in role_words if r and r.lower() in text]
    if roles:
        pos.append("names a role: " + roles[0])
    bad = sorted({w.strip() for w in NOT_APPLY_WORDS if w in subj})
    if bad:
        neg.append("subject says " + ", ".join(bad[:3]))
    auto = []
    if headers.get("list-id") or headers.get("list-unsubscribe"):
        auto.append("mailing list")
    if (headers.get("precedence") or "").lower() in ("bulk", "list", "junk"):
        auto.append("bulk mail")
    if (headers.get("auto-submitted") or "no").lower() != "no":
        auto.append("automatic message")
    if any(h in _addr(headers.get("from", "")) for h in AUTOMATED_HINTS):
        auto.append("sent from an automated address")
    if auto:
        neg.append(", ".join(auto))
    return pos, neg


def decide(cv: CvCheck, pos: list[str], neg: list[str], trusted: bool) -> tuple[str, str]:
    """("save" | "review" | "skip", why) for one attachment."""
    if cv.verdict == "cv":
        return "save", "reads like a CV (" + "; ".join(cv.reasons[:2]) + ")"
    if cv.verdict == "not_cv":
        return "skip", "not a CV (" + "; ".join(cv.reasons[:2]) + ")"
    # a close call: let the email decide
    if trusted:
        return "save", "close call, but the sender is on inbox.trusted_senders"
    if neg:   # newsletters, mailing lists, automated mail, invoices: never a candidate's CV
        return "skip", f"close call ({cv.reasons[0]}) and {neg[0]}"
    if pos:
        return "save", f"close call ({cv.reasons[0]}), but the email {pos[0]}"
    return "review", f"close call ({cv.reasons[0]}) and nothing in the email says it is an application"
