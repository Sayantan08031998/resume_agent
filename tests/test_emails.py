"""HR emails to candidates: one at a time and in bulk. No real email is sent."""
from __future__ import annotations

import json

import server


def _id(file):
    return next(r["id"] for r in server.state.last_results if r["file"] == file)


def _ledger(ws):
    return json.loads((ws / "output" / ".notified_candidates.json").read_text())


def test_preview_warns_before_rejecting_on_a_draft_rubric(hr_screened, fake_mail):
    p = hr_screened.get(f"/api/candidates/{_id('Rohit_Verma_CV.docx')}/email?kind=reject").json()
    assert p["can_send"] and p["to"] == "rohit.verma@example.com"
    assert any("draft rubric" in w for w in p["warnings"])
    assert "Hi Rohit" in p["body"] and "score" not in p["body"].lower()


def test_send_one_rejection(hr_screened, fake_mail, screened):
    cid = _id("Rohit_Verma_CV.docx")
    r = hr_screened.post(f"/api/candidates/{cid}/email",
                         json={"kind": "reject", "subject": "Your application", "body": "Hi Rohit,\nThanks."})
    assert r.status_code == 200, r.text
    assert fake_mail == [{"to": "rohit.verma@example.com", "subject": "Your application",
                          "body": "Hi Rohit,\nThanks.\n"}]
    assert _ledger(screened)["email:rohit.verma@example.com"]["decision"] == "REJECT"
    row = next(x for x in hr_screened.get("/api/results").json()["results"] if x["id"] == cid)
    assert row["emailed"]["decision"] == "REJECT" and row["stage"] == "rejected"


def test_second_email_needs_confirmation(hr_screened, fake_mail):
    cid = _id("Priya_Sharma_Resume.pdf")
    body = {"kind": "advance", "subject": "Next steps", "body": "Hi"}
    assert hr_screened.post(f"/api/candidates/{cid}/email", json=body).status_code == 200
    assert hr_screened.post(f"/api/candidates/{cid}/email", json=body).status_code == 409
    assert hr_screened.post(f"/api/candidates/{cid}/email", json={**body, "resend": True}).status_code == 200
    assert len(fake_mail) == 2


def test_next_stage_email_moves_stage_to_interview(hr_screened, fake_mail):
    cid = _id("Priya_Sharma_Resume.pdf")
    hr_screened.post(f"/api/candidates/{cid}/email", json={"kind": "advance", "subject": "s", "body": "b"})
    row = next(x for x in hr_screened.get("/api/results").json()["results"] if x["id"] == cid)
    assert row["stage"] == "interview"


def test_booking_link_goes_into_next_stage_email(hr_screened, fake_mail):
    hr_screened.put("/api/roles/full_stack_developer", json={"booking_url": "https://cal.example.com/soket"})
    p = hr_screened.get(f"/api/candidates/{_id('Priya_Sharma_Resume.pdf')}/email?kind=advance").json()
    assert "https://cal.example.com/soket" in p["body"]


def test_cannot_email_a_cv_on_hold(hr_screened, fake_mail):
    cid = _id("Sameer_Khan_Resume.docx")
    p = hr_screened.get(f"/api/candidates/{cid}/email?kind=reject").json()
    assert not p["can_send"]
    r = hr_screened.post(f"/api/candidates/{cid}/email", json={"kind": "reject", "subject": "s", "body": "b"})
    assert r.status_code == 400 and not fake_mail


def test_no_email_without_email_config(hr_screened):
    p = hr_screened.get(f"/api/candidates/{_id('Rohit_Verma_CV.docx')}/email?kind=reject").json()
    assert not p["can_send"] and "not set up" in p["blocking"][0]


def test_failed_send_raises_an_alert(hr_screened, fake_mail):
    fake_mail.fail_for.add("rohit.verma@example.com")
    r = hr_screened.post(f"/api/candidates/{_id('Rohit_Verma_CV.docx')}/email",
                         json={"kind": "reject", "subject": "s", "body": "b"})
    assert r.status_code == 502
    alerts = hr_screened.get("/api/alerts").json()["alerts"]
    assert any(a["source"] == "email" for a in alerts)


# --------------------------------------------------------------------- bulk
def test_bulk_preview_lists_who_gets_it_and_who_is_left_out(hr_screened, fake_mail):
    p = hr_screened.get("/api/emails/bulk?kind=advance").json()
    names = {x["name"] for x in p["recipients"]}
    assert {"Priya Sharma", "Arjun Nair", "Kavya Iyer"} <= names
    left_out = {x["name"]: x["reason"] for x in p["skipped"]}
    assert "role needs HR review" in left_out.get("Ananya Das", "")
    assert "{first_name}" in p["body"] and "{role}" in p["body"]


def test_bulk_send_personalises_and_records(hr_screened, fake_mail, screened):
    p = hr_screened.get("/api/emails/bulk?kind=advance&role=kernel_engineer_fm").json()
    assert [x["name"] for x in p["recipients"]] == ["Arjun Nair"]
    r = hr_screened.post("/api/emails/bulk", json={
        "kind": "advance", "role": "kernel_engineer_fm", "ids": [x["id"] for x in p["recipients"]],
        "subject": "Next steps: {role}", "body": "Hi {first_name}, welcome to the {role} process."})
    assert r.json()["sent"] == 1
    assert fake_mail[0]["subject"] == "Next steps: Kernel Engineer - Foundation Models"
    assert fake_mail[0]["body"].startswith("Hi Arjun, welcome to the Kernel Engineer")
    assert "email:arjun.nair@example.com" in _ledger(screened)
    # already emailed now, so a second bulk send leaves them out
    again = hr_screened.get("/api/emails/bulk?kind=advance&role=kernel_engineer_fm").json()
    assert not again["recipients"]
    log = hr_screened.get("/api/audit").json()["entries"]
    assert log[0]["action"] == "bulk_email" and "Arjun Nair" in log[0]["summary"]


def test_bulk_send_only_emails_offered_candidates(hr_screened, fake_mail):
    sameer = _id("Sameer_Khan_Resume.docx")
    r = hr_screened.post("/api/emails/bulk", json={
        "kind": "reject", "role": "", "ids": [sameer], "subject": "s", "body": "b"})
    assert r.json()["sent"] == 0 and not fake_mail


def test_bulk_failures_are_reported(hr_screened, fake_mail):
    fake_mail.fail_for.add("priya.sharma@example.com")
    p = hr_screened.get("/api/emails/bulk?kind=advance").json()
    out = hr_screened.post("/api/emails/bulk", json={
        "kind": "advance", "role": "", "ids": [x["id"] for x in p["recipients"]],
        "subject": "s", "body": "b"}).json()
    assert out["sent"] == len(p["recipients"]) - 1
    assert out["failed"][0]["email"] == "priya.sharma@example.com"
    assert any(a["key"] == "email:bulk" for a in hr_screened.get("/api/alerts").json()["alerts"])


def test_agent_never_auto_rejects_someone_hr_emailed(screened, fake_mail, monkeypatch):
    import screening_agent as sa

    root = screened / "output"
    notices = sa._load_notices(root)
    sa.record_notice(notices, "email:rohit.verma@example.com", "ADVANCE", "Rohit_Verma_CV.docx",
                     "Software Engineer", by="hr.tester@example.com")
    sa._save_notices(root, notices)
    cfg = server.load_config()
    cfg["notifications"]["reject_emails"] = True        # automatic rejections ON
    ctx = sa.RunContext(cfg, server.resolve_paths(cfg))
    rejected = [r for r in server.state.last_results if r["decision"] == "REJECT"]
    monkeypatch.setattr(sa, "_build_results", lambda c: rejected)
    out = sa.t_notify_candidates(ctx)
    assert out["sent"] == 0 and not fake_mail
    assert any("already emailed" in d for d in out["details"])
