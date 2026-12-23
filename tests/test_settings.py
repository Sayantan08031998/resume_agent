"""Settings tab: email templates, the daily digest, accounts and clean-up.

All data is fictional; SMTP and IMAP are fakes.
"""
from __future__ import annotations

import json
import re
import time

import pytest
import yaml

import digest
import server
from conftest import PASSWORD, USER
from role_askback import PendingRoles

HELD = "Sameer_Khan_Resume.docx"


def _id(file):
    return next(r["id"] for r in server.state.last_results if r["file"] == file)


def _wait_for(mail, n=1):
    for _ in range(100):
        if len(mail) >= n:
            return
        time.sleep(0.02)


def _set_cfg(ws, section, value):
    cfg = yaml.safe_load((ws / "config.yaml").read_text())
    cfg[section] = {**(cfg.get(section) or {}), **value}
    (ws / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))


# ------------------------------------------------------------ email templates
def test_default_templates_listed(hr):
    d = hr.get("/api/email-templates").json()
    assert set(d["templates"]) == {"reject", "advance", "ask_role"}
    assert not d["templates"]["reject"]["custom"]
    assert "{first_name}" in d["templates"]["reject"]["body"]


def test_custom_rejection_is_used(hr_screened, fake_mail):
    r = hr_screened.put("/api/email-templates", json={
        "kind": "reject", "subject": "About the {role} role",
        "body": "Dear {first_name},\nWe went with other candidates.\nHR"})
    assert r.status_code == 200, r.text
    p = hr_screened.get(f"/api/candidates/{_id('Rohit_Verma_CV.docx')}/email?kind=reject").json()
    assert p["subject"].startswith("About the ") and p["body"].startswith("Dear Rohit,")
    bulk = hr_screened.get("/api/emails/bulk?kind=reject").json()
    assert bulk["body"].startswith("Dear {first_name},")      # filled per person on send


def test_template_rejects_unknown_placeholders(hr):
    r = hr.put("/api/email-templates", json={"kind": "reject", "subject": "Hi", "body": "Score: {score}"})
    assert r.status_code == 400 and "{score}" in r.json()["detail"]
    r = hr.put("/api/email-templates", json={"kind": "ask_role", "subject": "Which role?", "body": "Hi {first_name}"})
    assert r.status_code == 400 and "open_roles" in r.json()["detail"]


def test_template_reset_and_undo(hr):
    hr.put("/api/email-templates", json={"kind": "advance", "subject": "Next: {role}", "body": "Hi {first_name}"})
    assert hr.get("/api/email-templates").json()["templates"]["advance"]["custom"]
    entry = hr.get("/api/audit").json()["entries"][0]
    assert hr.post(f"/api/audit/{entry['id']}/undo").status_code == 200
    assert not hr.get("/api/email-templates").json()["templates"]["advance"]["custom"]


def test_custom_role_question_is_sent(hr_screened, fake_mail):
    hr_screened.put("/api/email-templates", json={
        "kind": "ask_role", "subject": "Quick question, {first_name}",
        "body": "Which of these is yours?\n{open_roles}"})
    assert hr_screened.post(f"/api/candidates/{_id(HELD)}/ask-role").status_code == 200
    assert fake_mail[0]["subject"] == "Quick question, Sameer"
    assert "Kernel Engineer - Foundation Models" in fake_mail[0]["body"]


def test_template_preview(hr):
    p = hr.post("/api/email-templates/preview", json={
        "kind": "advance", "subject": "Next: {role}", "body": "Hi {first_name}\n{scheduling}"}).json()
    assert p["body"].startswith("Hi Priya") and "calendly" in p["body"]


# ------------------------------------------------------------ daily digest
def test_digest_sections(screened):
    rows = server._with_notices(server.state.last_results)
    cfg = server.load_config()
    d = digest.build(cfg, server.output_root(), server.input_dir(cfg), rows)
    s = d["sections"]
    assert any(x["file"] == HELD for x in s["need_role"])
    assert s["not_emailed"]          # the shortlisted fixture CVs
    assert d["subject"].startswith("Hiring digest:")


def test_digest_lists_stale_stages(hr_screened, screened):
    cid = _id("Priya_Sharma_Resume.pdf")
    assert hr_screened.post(f"/api/candidates/{cid}/stage", json={"stage": "interview"}).status_code == 200
    path = screened / "output" / ".stages.json"
    data = json.loads(path.read_text())
    for v in data.values():
        v["at"] = "2026-01-01 10:00:00"
    path.write_text(json.dumps(data))
    body = hr_screened.get("/api/digest").json()["preview"]["body"]
    assert "Interview for" in body and "Priya" in body


def test_digest_send_now_and_once_a_day(hr_screened, fake_mail, screened):
    r = hr_screened.post("/api/digest/send")
    assert r.status_code == 200, r.text
    assert fake_mail[-1]["to"] == "hr.team.test@gmail.com"
    assert fake_mail[-1]["subject"].startswith("Hiring digest")
    cfg = server.load_config()
    assert not digest.due(cfg, server.output_root())     # already sent today


def test_digest_settings_validated(hr):
    assert hr.put("/api/digest", json={"to": "not-an-address"}).status_code == 400
    r = hr.put("/api/digest", json={"enabled": False, "hour": 30, "to": "a@x.com, b@y.com"})
    assert r.status_code == 200
    st = r.json()["settings"]
    assert st["enabled"] is False and st["hour"] == 23


# ------------------------------------------------------------ accounts
def test_cli_accounts_are_admins(hr):
    assert hr.get("/api/me").json()["admin"] is True
    assert hr.get("/api/users").json()["users"][0]["email"] == USER


def test_add_with_password_and_non_admin_is_refused(hr, workspace):
    from fastapi.testclient import TestClient

    r = hr.post("/api/users", json={"email": "new.hr@example.com", "name": "New HR",
                                    "password": "another-pass-9"})
    assert r.status_code == 200, r.text
    other = TestClient(server.app)
    assert other.post("/api/login", json={"email": "new.hr@example.com", "password": "another-pass-9"}).status_code == 200
    assert other.get("/api/me").json()["admin"] is False
    assert other.get("/api/users").status_code == 403
    assert other.post("/api/users", json={"email": "x@example.com", "password": "another-pass-9"}).status_code == 403
    assert other.get("/api/results").status_code == 200     # still a normal HR user


def test_invite_sets_password_from_link(hr, fake_mail, workspace):
    from fastapi.testclient import TestClient

    _set_cfg(workspace, "server", {"public_url": "https://hr.example.test"})
    r = hr.post("/api/users", json={"email": "invitee@example.com", "name": "Neha Kapoor"})
    assert r.status_code == 200 and r.json()["invited"]
    _wait_for(fake_mail)
    assert fake_mail[0]["to"] == "invitee@example.com" and "Hi Neha," in fake_mail[0]["body"]
    token = re.search(r"#reset=(\S+)", fake_mail[0]["body"]).group(1)
    anon = TestClient(server.app)
    # no password works before they choose one
    assert anon.post("/api/login", json={"email": "invitee@example.com", "password": "!invited"}).status_code == 401
    assert anon.post("/api/password/reset", json={"token": token, "password": "chosen-pass-7"}).status_code == 200
    assert anon.post("/api/login", json={"email": "invitee@example.com", "password": "chosen-pass-7"}).status_code == 200
    assert not [u for u in hr.get("/api/users").json()["users"] if u["invited"]]


def test_invite_needs_email(hr):
    r = hr.post("/api/users", json={"email": "invitee@example.com"})
    assert r.status_code == 400 and "password" in r.json()["detail"]


def test_remove_and_admin_rules(hr):
    hr.post("/api/users", json={"email": "two@example.com", "password": "another-pass-9"})
    assert hr.delete(f"/api/users/{USER}").status_code == 400                 # not yourself
    assert hr.put(f"/api/users/{USER}", json={"admin": False}).status_code == 400   # last admin
    assert hr.put("/api/users/two@example.com", json={"admin": True}).status_code == 200
    assert hr.delete("/api/users/two@example.com").status_code == 200
    assert [u["email"] for u in hr.get("/api/users").json()["users"]] == [USER]


# ------------------------------------------------------------ clean-up
def test_cleanup_finds_and_removes_leftovers(hr_screened, screened):
    out = screened / "output"
    PendingRoles(out).set_asked("deadbeef", {"email": "", "file": "Invoice_Cafe_123.pdf",
                                             "ask_count": 1, "asked_at": "2026-12-09 18:55:20", "sent": False})
    (screened / "input" / "Invoice_March.txt").write_text(
        "INVOICE No. 4411\nBill to: Example Cafe Pvt Ltd\nGSTIN 22AAAAA0000A1Z5\n"
        "Item  Qty  Rate  Amount\nCoffee beans 10 500 5000\nSubtotal 5000\nTotal amount 5900\n"
        "Amount due within 15 days. Payment terms: net 15.\n")
    d = hr_screened.get("/api/cleanup").json()
    assert [q["id"] for q in d["questions"]] == ["deadbeef"]
    assert [(f["file"], f["verdict"]) for f in d["not_cvs"]] == [("Invoice_March.txt", "not_cv")]

    r = hr_screened.post("/api/cleanup", json={"questions": ["deadbeef"], "files": ["Invoice_March.txt",
                                                                                     "Priya_Sharma_Resume.pdf"]})
    assert r.status_code == 200
    assert r.json() == {"questions_removed": 1, "files_trashed": ["Invoice_March.txt"]}
    assert not (screened / "input" / "Invoice_March.txt").exists()
    assert (screened / "input" / "Priya_Sharma_Resume.pdf").exists()        # not offered, not touched
    assert not PendingRoles(out).all_pending()
    # the file can be restored from the Activity tab
    entry = next(e for e in hr_screened.get("/api/audit").json()["entries"] if e["action"] == "delete")
    assert entry["can_undo"]


def test_unreadable_file_is_offered_unticked(hr_screened, screened):
    (screened / "input" / "Locked_Statement.pdf").write_bytes(b"%PDF-1.7 not really a pdf")
    d = hr_screened.get("/api/cleanup").json()
    f = next(x for x in d["not_cvs"] if x["file"] == "Locked_Statement.pdf")
    assert f["verdict"] == "unreadable"


def test_live_question_is_not_stale(hr_screened, fake_mail):
    assert hr_screened.post(f"/api/candidates/{_id(HELD)}/ask-role").status_code == 200
    assert hr_screened.get("/api/cleanup").json()["questions"] == []
