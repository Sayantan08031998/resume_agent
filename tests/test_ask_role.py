"""Asking a held candidate which role they want, and "already emailed" per CV.

All CVs are fictional; SMTP and IMAP are fakes.
"""
from __future__ import annotations

import json

import pytest

import screening_agent
import server
from role_askback import PendingRoles, parse_role_from_reply, strip_quoted

HELD = "Sameer_Khan_Resume.docx"
JOBS = [{"slug": "kernel_engineer_fm", "title": "Kernel Engineer - Foundation Models"},
        {"slug": "hpc_infra", "title": "HPC Infrastructure Engineer"}]


def _row(file):
    return next(r for r in server.state.last_results if r["file"] == file)


# ------------------------------------------------------------ reply reading
def test_quoted_question_is_ignored():
    reply = ("I'd like the HPC Infrastructure Engineer role please.\n\n"
             "On Mon, 21 Dec 2026 at 10:00, Careers <cv@x.com> wrote:\n"
             "> Currently open positions:\n> • Kernel Engineer - Foundation Models\n")
    assert strip_quoted(reply).startswith("I'd like the HPC")
    assert parse_role_from_reply(reply, JOBS)["slug"] == "hpc_infra"


def test_reply_naming_no_role_does_not_match_from_the_quote():
    reply = ("Any role is fine, thanks!\n\n> Currently open positions:\n"
             "> • Kernel Engineer - Foundation Models\n> • HPC Infrastructure Engineer\n")
    assert parse_role_from_reply(reply, JOBS)["status"] == "no_match"


# ------------------------------------------------------------ the button
def test_held_row_offers_ask(hr_screened):
    row = next(r for r in hr_screened.get("/api/results").json()["results"] if r["file"] == HELD)
    assert row["decision"] == "ON_HOLD" and row["content_hash"] and not row.get("asked_role")


def test_ask_role_sends_from_cv_inbox_and_waits(hr_screened, fake_mail, screened):
    cid = _row(HELD)["id"]
    r = hr_screened.post(f"/api/candidates/{cid}/ask-role")
    assert r.status_code == 200, r.text
    assert len(fake_mail) == 1 and fake_mail[0]["to"] == "sameer.khan@example.com"
    assert "Which position" in fake_mail[0]["subject"]
    assert "Kernel Engineer - Foundation Models" in fake_mail[0]["body"]
    assert "sent automatically" not in fake_mail[0]["body"]
    pend = PendingRoles(screened / "output").all_pending()
    (entry,) = pend.values()
    assert entry["ask_count"] == 1 and entry["by"] == "hr.tester@example.com"
    row = next(x for x in hr_screened.get("/api/results").json()["results"] if x["file"] == HELD)
    assert row["hold_kind"] == "ask_sent" and row["asked_role"]["count"] == 1
    acts = hr_screened.get("/api/audit").json()
    assert any("which role" in (e.get("summary") or "") for e in acts.get("entries", acts))


def test_ask_role_at_most_twice(hr_screened, fake_mail):
    cid = _row(HELD)["id"]
    assert hr_screened.post(f"/api/candidates/{cid}/ask-role").status_code == 200
    assert hr_screened.post(f"/api/candidates/{cid}/ask-role").status_code == 200
    r = hr_screened.post(f"/api/candidates/{cid}/ask-role")
    assert r.status_code == 409 and len(fake_mail) == 2


def test_ask_role_only_for_held_cvs(hr_screened, fake_mail):
    cid = _row("Priya_Sharma_Resume.pdf")["id"]
    assert hr_screened.post(f"/api/candidates/{cid}/ask-role").status_code == 400
    assert not fake_mail


# ------------------------------------------------------------ the agent reads the reply
def _rerun(hr):
    r = hr.post("/api/analyze")
    assert r.status_code == 200, r.text
    return next(x for x in hr.get("/api/results").json()["results"] if x["file"] == HELD)


@pytest.fixture
def asked(hr_screened, fake_mail):
    assert hr_screened.post(f"/api/candidates/{_row(HELD)['id']}/ask-role").status_code == 200
    return hr_screened


def test_no_reply_keeps_waiting(asked, monkeypatch):
    monkeypatch.setattr(screening_agent, "_find_role_reply", lambda *a: None)
    row = _rerun(asked)
    assert row["decision"] == "ON_HOLD" and row["hold_kind"] == "ask_sent"
    assert "waiting for their reply" in row["note"]


def test_reply_with_a_role_screens_the_cv(asked, monkeypatch, screened):
    monkeypatch.setattr(screening_agent, "_find_role_reply", lambda *a: {
        "subject": "Re: Which position are you applying for?", "message_id": "m1",
        "body": "Hello, I am applying for HPC Infrastructure Engineer.\n\n> Kernel Engineer"})
    row = _rerun(asked)
    assert row["decision"] in ("SHORTLIST", "REJECT")
    assert row["target_role"] == "HPC Infrastructure Engineer"
    assert not PendingRoles(screened / "output").all_pending()


def test_unclear_reply_goes_back_to_hr(asked, monkeypatch):
    monkeypatch.setattr(screening_agent, "_find_role_reply", lambda *a: {
        "subject": "Re: Which position are you applying for?", "message_id": "m2",
        "body": "Whatever you think fits me best."})
    row = _rerun(asked)
    assert row["decision"] == "ON_HOLD" and row["hold_kind"] == "needs_role"
    assert "Whatever you think" in row["note"]


# ------------------------------------------------------------ "already emailed" goes by CV
def _write_ledger(ws, entry):
    (ws / "output" / ".notified_candidates.json").write_text(json.dumps(entry))


def test_email_for_an_earlier_cv_does_not_block(hr_screened, fake_mail, screened):
    _write_ledger(screened, {"email:rohit.verma@example.com": {
        "decision": "REJECT", "file": "Rohit_old_CV.pdf", "at": "2026-12-10 13:11:05"}})
    cid = _row("Rohit_Verma_CV.docx")["id"]
    row = next(x for x in hr_screened.get("/api/results").json()["results"] if x["id"] == cid)
    assert "emailed" not in row and row["emailed_before"]["file"] == "Rohit_old_CV.pdf"
    p = hr_screened.get(f"/api/candidates/{cid}/email?kind=reject").json()
    assert p["already"] is None and any("earlier CV" in w for w in p["warnings"])
    body = {"kind": "reject", "subject": "Your application", "body": "Hi"}
    assert hr_screened.post(f"/api/candidates/{cid}/email", json=body).status_code == 200
    # now this CV was emailed: a second send needs confirmation
    assert hr_screened.post(f"/api/candidates/{cid}/email", json=body).status_code == 409


def test_email_for_this_cv_still_blocks(hr_screened, fake_mail, screened):
    _write_ledger(screened, {"email:rohit.verma@example.com": {
        "decision": "REJECT", "file": "Rohit_Verma_CV.docx", "at": "2026-12-10 13:11:05"}})
    cid = _row("Rohit_Verma_CV.docx")["id"]
    body = {"kind": "reject", "subject": "Your application", "body": "Hi"}
    assert hr_screened.post(f"/api/candidates/{cid}/email", json=body).status_code == 409
    assert not fake_mail


def test_bulk_includes_new_cv_with_a_note(hr_screened, fake_mail, screened):
    _write_ledger(screened, {"email:rohit.verma@example.com": {
        "decision": "REJECT", "file": "Rohit_old_CV.pdf", "at": "2026-12-10 13:11:05"}})
    p = hr_screened.get("/api/emails/bulk?kind=reject").json()
    rohit = next(x for x in p["recipients"] if x["email"] == "rohit.verma@example.com")
    assert "earlier CV" in rohit["note"]
