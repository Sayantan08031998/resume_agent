"""Which emails in the CV inbox are screened. Uses made-up emails, no mailbox."""
from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest

from email_bridge import judge_message
from mail_filter import looks_like_cv

FIXTURES = Path(__file__).resolve().parent / "fixtures"
OWN = {"cv.inbox.test@gmail.com", "hr.outbox.test@gmail.com"}
ROLES = ["kernel engineer - foundation models", "kernel engineer"]

CV_TEXT = """Meera Pillai
meera.pillai@example.com | +91 98450 12345 | Bengaluru

Summary
Data curator with 5 years of experience building datasets for language models.

Experience
Data Lead, Example Labs (2021 - present)
- Built deduplication and quality filters for 2B tokens of Indic text.

Education
B.Tech, Computer Science, 2019

Skills
Python, SQL, data curation, annotation guidelines, Spark
"""

INVOICE_TEXT = """TAX INVOICE  No. 2026/118
Bill To: Soket AI Labs, Bengaluru     GSTIN: 29ABCDE1234F1Z5
Description                       HSN      Qty     Amount
Cloud GPU hours (December)        998315   1200    4,80,000.00
Subtotal 4,80,000.00   GST 18% 86,400.00   Total amount 5,66,400.00
Amount due within 30 days. Payment terms: net 30. Remit to: Example Cloud Pvt Ltd
""" * 2


def _mail(sender, subject, body="", attachments=(), headers=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, "cv.inbox.test@gmail.com", subject
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body or "Hello")
    for name, data in attachments:
        m.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return m


def _judge(msg, **options):
    return judge_message(msg, "1", OWN, options, ROLES)


# ----------------------------------------------------------- document check
def test_a_cv_reads_like_a_cv():
    assert looks_like_cv(CV_TEXT).verdict == "cv"


def test_an_invoice_is_not_a_cv():
    assert looks_like_cv(INVOICE_TEXT).verdict == "not_cv"


def test_no_text_is_a_close_call():
    assert looks_like_cv("").verdict == "unsure"


@pytest.mark.parametrize("cv", sorted((FIXTURES / "cvs").iterdir()), ids=lambda p: p.name)
def test_every_fixture_cv_is_recognised(cv):
    from parser import extract_text
    assert looks_like_cv(extract_text(cv)).verdict == "cv"


# ------------------------------------------------------------ whole emails
def test_application_with_cv_is_saved():
    e = _judge(_mail("Meera <meera.pillai@example.com>", "Application for AI Data Curator",
                     attachments=[("Meera_Pillai_CV.txt", CV_TEXT.encode())]))
    assert e["verdict"] == "saved"
    assert e["attachments"][0]["action"] == "save"


def test_cv_is_saved_even_with_a_vague_subject():
    e = _judge(_mail("a@example.com", "hello", attachments=[("doc.txt", CV_TEXT.encode())]))
    assert e["verdict"] == "saved"


def test_invoice_pdf_is_skipped():
    e = _judge(_mail("billing@cloud.example.com", "Invoice 2026/118 for December",
                     attachments=[("invoice_118.txt", INVOICE_TEXT.encode())]))
    assert e["verdict"] == "skipped"
    assert "not a CV" in e["attachments"][0]["why"]


def test_email_without_attachment_is_left_alone():
    assert _judge(_mail("a@example.com", "Quick question about the role"))["verdict"] == "no_attachment"


def test_bounces_and_own_mail_are_skipped():
    cv = [("cv.txt", CV_TEXT.encode())]
    assert "bounce" in _judge(_mail("MAILER-DAEMON@gmail.com", "Delivery failed", attachments=cv))["reasons"][0]
    assert "own" in _judge(_mail("hr.outbox.test@gmail.com", "Shortlist", attachments=cv))["reasons"][0]


def test_ignored_senders_are_skipped():
    e = _judge(_mail("x@vendor.example.com", "Docs", attachments=[("cv.txt", CV_TEXT.encode())]),
               ignore_senders=["vendor.example.com"])
    assert e["verdict"] == "skipped"


SCANNED = b"%PDF-1.4 not really readable"


def test_unreadable_attachment_with_application_email_is_saved():
    e = _judge(_mail("a@example.com", "Applying for Kernel Engineer",
                     attachments=[("Resume.pdf", SCANNED)]))
    assert e["verdict"] == "saved"


def test_unreadable_attachment_with_no_context_is_held_for_review():
    e = _judge(_mail("a@example.com", "fwd", attachments=[("scan001.pdf", SCANNED)]))
    assert e["verdict"] == "review"


def test_newsletter_is_skipped_even_when_it_mentions_resumes():
    e = _judge(_mail("news@portal.example.com", "Job alert: resume tips",
                     attachments=[("resume_tips.pdf", SCANNED)],
                     headers={"List-Unsubscribe": "<mailto:u@portal.example.com>"}))
    assert e["verdict"] == "skipped"


def test_invoice_subject_with_unreadable_pdf_is_skipped():
    e = _judge(_mail("a@vendor.example.com", "Invoice for December", attachments=[("scan.pdf", SCANNED)]))
    assert e["verdict"] == "skipped"


def test_dashboard_shows_only_cv_emails(hr, workspace):
    import json
    log = [{"uid": "1", "verdict": "saved", "subject": "Application", "attachments": []},
           {"uid": "2", "verdict": "skipped", "subject": "Newsletter", "attachments": []},
           {"uid": "3", "verdict": "review", "subject": "fwd", "attachments": []}]
    (workspace / "output" / ".inbox_log.json").write_text(json.dumps(log))
    shown = [e["subject"] for e in hr.get("/api/inbox").json()["entries"]]
    assert shown == ["fwd", "Application"]


def test_trusted_portal_close_calls_are_saved():
    e = _judge(_mail("noreply@jobs.example.com", "New applicant", attachments=[("scan.pdf", SCANNED)]),
               trusted_senders=["jobs.example.com"])
    assert e["verdict"] == "saved"
