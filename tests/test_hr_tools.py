"""Stages, export, the activity log with undo, alerts and data retention."""
from __future__ import annotations

import csv
import io
import os
import time

from openpyxl import load_workbook

import alerts
import retention
import server
import stages


def _id(file):
    return next(r["id"] for r in server.state.last_results if r["file"] == file)


def _results(c):
    return {r["file"]: r for r in c.get("/api/results").json()["results"]}


# ------------------------------------------------------------------- stages
def test_set_stage_and_undo(hr_screened):
    cid = _id("Arjun_Nair_Resume.pdf")
    assert _results(hr_screened)["Arjun_Nair_Resume.pdf"]["stage"] == "screening"
    r = hr_screened.post(f"/api/candidates/{cid}/stage", json={"stage": "offer"})
    assert r.json() == {"stage": "offer", "previous": "screening"}
    assert _results(hr_screened)["Arjun_Nair_Resume.pdf"]["stage"] == "offer"
    entry = hr_screened.get("/api/audit").json()["entries"][0]
    assert entry["action"] == "stage" and entry["can_undo"]
    assert hr_screened.post(f"/api/audit/{entry['id']}/undo").status_code == 200
    assert _results(hr_screened)["Arjun_Nair_Resume.pdf"]["stage"] == "screening"
    # an undo can't be repeated
    assert hr_screened.post(f"/api/audit/{entry['id']}/undo").status_code == 400


def test_unknown_stage_refused(hr_screened):
    r = hr_screened.post(f"/api/candidates/{_id('Arjun_Nair_Resume.pdf')}/stage", json={"stage": "maybe"})
    assert r.status_code == 400


# ------------------------------------------------------------------- export
def test_export_csv_of_the_given_rows(hr_screened):
    ids = [_id("Priya_Sharma_Resume.pdf"), _id("Rohit_Verma_CV.docx")]
    r = hr_screened.post("/api/export", json={"ids": ids, "format": "csv"})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0][:3] == ["Name", "Email", "Phone"]
    assert {row[0] for row in rows[1:]} == {"Priya Sharma", "Rohit Verma"}
    assert hr_screened.get("/api/audit").json()["entries"][0]["action"] == "export"


def test_export_excel(hr_screened):
    r = hr_screened.post("/api/export", json={"ids": [_id("Priya_Sharma_Resume.pdf")], "format": "xlsx"})
    ws = load_workbook(io.BytesIO(r.content)).active
    assert ws["A1"].value == "Name" and ws["A2"].value == "Priya Sharma"


def test_export_blocks_spreadsheet_formulas():
    assert server._cell("=HYPERLINK(\"http://x\")").startswith("'=")
    assert server._cell("+91 98765 43210") == "'+91 98765 43210"
    assert server._cell(["a", "b"]) == "a, b"


# ---------------------------------------------------------- undo other changes
def test_role_change_can_be_undone(hr_screened, screened):
    assert hr_screened.post("/api/candidates/Sameer_Khan_Resume.docx/role",
                            json={"slug": "kernel_engineer_fm"}).status_code == 200
    from roles import RoleAssignments
    assert RoleAssignments(screened / "output").get("Sameer_Khan_Resume.docx") == "kernel_engineer_fm"
    entry = hr_screened.get("/api/audit").json()["entries"][0]
    assert hr_screened.post(f"/api/audit/{entry['id']}/undo").status_code == 200
    assert RoleAssignments(screened / "output").get("Sameer_Khan_Resume.docx") is None


def test_rubric_edit_can_be_undone(hr_screened):
    before = hr_screened.get("/api/roles/kernel_engineer_fm").json()["min_years_experience"]
    hr_screened.put("/api/roles/kernel_engineer_fm", json={"min_years_experience": 9})
    assert hr_screened.get("/api/roles/kernel_engineer_fm").json()["min_years_experience"] == 9
    entry = hr_screened.get("/api/audit").json()["entries"][0]
    assert "min_years_experience" in entry["summary"]
    hr_screened.post(f"/api/audit/{entry['id']}/undo")
    assert hr_screened.get("/api/roles/kernel_engineer_fm").json()["min_years_experience"] == before


def test_deleted_cv_goes_to_trash_and_can_be_restored(hr_screened, screened):
    src = screened / "input" / "Kavya_Iyer_CV.docx"
    received = src.stat().st_mtime
    assert hr_screened.delete("/api/resumes/Kavya_Iyer_CV.docx").status_code == 200
    assert not src.exists() and "Kavya_Iyer_CV.docx" not in _results(hr_screened)
    entry = hr_screened.get("/api/audit").json()["entries"][0]
    assert hr_screened.post(f"/api/audit/{entry['id']}/undo").status_code == 200
    assert src.exists() and abs(src.stat().st_mtime - received) < 2


def test_emails_cannot_be_undone(hr_screened, fake_mail):
    hr_screened.post(f"/api/candidates/{_id('Priya_Sharma_Resume.pdf')}/email",
                     json={"kind": "advance", "subject": "s", "body": "b"})
    entry = hr_screened.get("/api/audit").json()["entries"][0]
    assert entry["action"] == "email" and not entry["can_undo"]


# ------------------------------------------------------------------- alerts
def test_alerts_count_repeats_and_can_be_dismissed(workspace):
    root = workspace / "output"
    alerts.raise_alert(root, "inbox", "Couldn't read the CV inbox", key="inbox")
    alerts.raise_alert(root, "inbox", "Couldn't read the CV inbox", key="inbox")
    [a] = alerts.list_alerts(root)
    assert a["count"] == 2
    assert alerts.dismiss(root, a["id"], "hr")
    assert alerts.list_alerts(root) == []
    alerts.raise_alert(root, "inbox", "again", key="inbox")
    assert len(alerts.list_alerts(root)) == 1          # a new problem shows again


def test_bounce_alerts_only_once_even_after_dismissal(workspace):
    root = workspace / "output"
    alerts.raise_alert(root, "bounce", "bounced", key="bounce:<m1>", once=True)
    alerts.dismiss(root, alerts.list_alerts(root)[0]["id"], "hr")
    alerts.raise_alert(root, "bounce", "bounced", key="bounce:<m1>", once=True)
    assert alerts.list_alerts(root) == []


def test_fixed_problem_clears_its_alert(workspace):
    root = workspace / "output"
    alerts.raise_alert(root, "llm", "AI judge stopped", key="llm")
    alerts.clear(root, "llm")
    assert alerts.list_alerts(root) == []


def test_unreadable_inbox_raises_an_alert(screened, fake_mail):
    import screening_agent as sa

    cfg = server.load_config()
    ctx = sa.RunContext(cfg, server.resolve_paths(cfg))
    out = sa.t_fetch_email_cvs(ctx)
    assert out.get("error")
    assert [a for a in alerts.list_alerts(screened / "output") if a["source"] == "inbox"]


# ---------------------------------------------------------------- retention
def _age(path, days):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_only_old_cvs_outside_active_stages_are_due(screened):
    inp, root = screened / "input", screened / "output"
    _age(inp / "Rohit_Verma_CV.docx", 200)
    _age(inp / "Arjun_Nair_Resume.pdf", 200)
    stages.set_stage(root, "email:arjun.nair@example.com", "interview", "hr")
    due = retention.due(server.load_config(), inp, root, server.state.last_results)
    assert [d["file"] for d in due] == ["Rohit_Verma_CV.docx"]


def test_retention_delete_removes_everything_about_the_cv(hr_screened, screened, fake_mail):
    inp, root = screened / "input", screened / "output"
    hr_screened.post(f"/api/candidates/{_id('Rohit_Verma_CV.docx')}/email",
                     json={"kind": "reject", "subject": "s", "body": "b"})
    _age(inp / "Rohit_Verma_CV.docx", 200)
    assert hr_screened.post("/api/retention/delete",
                            json={"files": ["Rohit_Verma_CV.docx"]}).status_code == 400  # no confirm
    r = hr_screened.post("/api/retention/delete",
                         json={"files": ["Rohit_Verma_CV.docx", "Priya_Sharma_Resume.pdf"],
                               "confirm": "DELETE"})
    assert r.status_code == 200 and r.json()["deleted"] == ["Rohit_Verma_CV.docx"]  # Priya isn't due
    assert not (inp / "Rohit_Verma_CV.docx").exists()
    assert not retention.routed_copies(root, "Rohit_Verma_CV.docx")
    assert "rohit" not in (root / ".notified_candidates.json").read_text().lower()
    assert "Rohit" not in (root / ".audit_log.jsonl").read_text()
    assert "Rohit_Verma_CV.docx" not in _results(hr_screened)
    assert (inp / "Priya_Sharma_Resume.pdf").exists()


def test_old_trash_is_emptied(workspace):
    root = workspace / "output"
    cv = workspace / "input" / "x.txt"
    cv.write_text("cv")
    name = retention.to_trash(root, cv)
    assert retention.empty_trash(root, 30) == 0
    _age(root / ".trash" / name, 31)
    assert retention.empty_trash(root, 30) == 1
