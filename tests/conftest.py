"""Shared test setup.

Every test runs in its own temporary workspace (config, roles.yaml, input/,
output/, users.json), with the LLM off and no real email: email_config.json
points at a temporary file, and `fake_mail` replaces SMTP and IMAP.
All CVs in tests/fixtures/cvs are fictional.
"""
from __future__ import annotations

import json
import os
import shutil
import smtplib
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

# no LLM in tests: the heuristic reasoner is fast and deterministic
os.environ["LOOP_SKIP_AUTH_JSON"] = "1"
for var in ("OPENAI_API_KEY", "LLM_API_KEY"):
    os.environ.pop(var, None)

import email_bridge  # noqa: E402
import roles as roles_mod  # noqa: E402
import server  # noqa: E402

PASSWORD = "test-pass-123"
USER = "hr.tester@example.com"


def _make_workspace(base: Path) -> dict:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    out = base / "output"
    cfg["paths"] = {"input_dir": str(base / "input"), "output_root": str(out),
                    "shortlist_dir": str(out / "shortlist"), "reject_dir": str(out / "rejected"),
                    "report_file": str(out / "summary_report.md"), "log_file": str(out / "agent.log")}
    cfg.setdefault("notifications", {})["reject_emails"] = False
    cfg.setdefault("server", {})["auto_analyze"] = False
    (base / "input").mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    (base / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    shutil.copy(ROOT / "roles.yaml", base / "roles.yaml")
    return cfg


def _patch(mp: pytest.MonkeyPatch, base: Path) -> None:
    mp.setattr(server, "CONFIG_PATH", base / "config.yaml")
    mp.setattr(roles_mod, "ROLES_PATH", base / "roles.yaml")
    mp.setattr(email_bridge, "CREDS_PATH", base / "email_config.json")
    mp.setenv("RESUME_AGENT_USERS", str(base / "users.json"))


def _reset_server() -> None:
    server.state.last_results = []
    server.state.evaluations = {}
    server.state.last_run_at = None
    server.sessions = server.Sessions()
    server.LOGIN["required"] = True
    server._analysis_state.update(running=False)


@pytest.fixture(scope="session")
def screened_template(tmp_path_factory) -> Path:
    """Run the agent once on the fixture CVs; tests copy the result."""
    from screening_agent import run_agent

    base = tmp_path_factory.mktemp("screened")
    cfg = _make_workspace(base)
    for f in (FIXTURES / "cvs").iterdir():
        shutil.copy(f, base / "input" / f.name)
    with pytest.MonkeyPatch.context() as mp:
        _patch(mp, base)
        _reset_server()
        summary = run_agent(cfg, server.resolve_paths(cfg))
        server._publish_results(summary["results"], summary["trajectory"])
    return base


@pytest.fixture
def workspace(tmp_path, monkeypatch) -> Path:
    """An empty workspace: no CVs, no results."""
    _make_workspace(tmp_path)
    _patch(monkeypatch, tmp_path)
    _reset_server()
    return tmp_path


@pytest.fixture
def screened(tmp_path, monkeypatch, screened_template) -> Path:
    """A workspace where the six fixture CVs have already been screened."""
    for name in ("input", "output"):
        shutil.copytree(screened_template / name, tmp_path / name)
    cfg = _make_workspace(tmp_path)   # rewrites config.yaml with this tmp_path's paths
    _patch(monkeypatch, tmp_path)
    _reset_server()
    # results saved by the template point at its own paths; only ids/files matter here
    server._load_saved_results()
    assert server.state.last_results, "fixture results did not load"
    return tmp_path


@pytest.fixture
def client(workspace):
    from fastapi.testclient import TestClient
    return TestClient(server.app)


def _signed_in_client():
    from fastapi.testclient import TestClient
    server.users().add(USER, PASSWORD, name="HR Tester")
    c = TestClient(server.app)
    r = c.post("/api/login", json={"email": USER, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def hr(workspace):
    """A signed-in dashboard client on an empty workspace."""
    return _signed_in_client()


@pytest.fixture
def hr_screened(screened):
    """A signed-in dashboard client with the fixture CVs screened."""
    return _signed_in_client()


class SentMail(list):
    """Every email 'sent' during a test: dicts with to, subject, body."""


@pytest.fixture
def fake_mail(monkeypatch, tmp_path) -> SentMail:
    """Email is configured, but SMTP is a fake that records instead of sending."""
    (tmp_path / "email_config.json").write_text(json.dumps({
        "cv_inbox": {"email": "cv.inbox.test@gmail.com", "password": "x"},
        "hr_outbox": {"email": "hr.outbox.test@gmail.com", "password": "x",
                      "to": "hr.team.test@gmail.com"}}))
    sent = SentMail()
    fail_for: set[str] = set()
    sent.fail_for = fail_for  # type: ignore[attr-defined]

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, **k): pass
        def login(self, *a): pass

        def send_message(self, msg):
            if msg["To"] in fail_for:
                raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})
            sent.append({"to": msg["To"], "subject": msg["Subject"], "body": msg.get_content()})

    def no_imap(*a, **k):
        raise OSError("IMAP is off in tests")

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(email_bridge.imaplib, "IMAP4_SSL", no_imap)
    return sent
