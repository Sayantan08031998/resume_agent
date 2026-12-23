"""Forgot password: emailed single-use reset links. No real email is sent."""
from __future__ import annotations

import json
import re
import time

import pytest
import yaml

import server
from conftest import PASSWORD, USER

NEW = "brand-new-pass-42"


@pytest.fixture(autouse=True)
def _clean_limits():
    server._reset_requests.clear()
    yield
    server._reset_requests.clear()


def _set_public_url(ws, url):
    cfg = yaml.safe_load((ws / "config.yaml").read_text())
    cfg.setdefault("server", {})["public_url"] = url
    (ws / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))


def _wait_for(mail, n=1):
    for _ in range(100):
        if len(mail) >= n:
            return
        time.sleep(0.02)


def _token(mail):
    m = re.search(r"https://hr\.example\.test/#reset=(\S+)", mail[-1]["body"])
    assert m, mail[-1]["body"]
    return m.group(1)


@pytest.fixture
def ready(hr, fake_mail, workspace):
    _set_public_url(workspace, "https://hr.example.test")
    return hr, fake_mail, workspace


def test_unknown_email_gets_the_same_answer(ready):
    hr, mail, _ = ready
    known = hr.post("/api/password/forgot", json={"email": USER}).json()
    unknown = hr.post("/api/password/forgot", json={"email": "nobody@example.com"}).json()
    assert known == unknown
    _wait_for(mail)
    assert [m["to"] for m in mail] == [USER]


def test_full_reset(ready):
    hr, mail, _ = ready
    from fastapi.testclient import TestClient

    hr.post("/api/password/forgot", json={"email": USER})
    _wait_for(mail)
    token = _token(mail)
    assert "Reset your Resume Agent password" == mail[0]["subject"]

    anon = TestClient(server.app)
    assert anon.post("/api/password/reset/check", json={"token": token}).json()["email"] == USER
    assert anon.post("/api/password/reset", json={"token": token, "password": "short"}).status_code == 400
    r = anon.post("/api/password/reset", json={"token": token, "password": NEW})
    assert r.status_code == 200, r.text

    # old sessions are signed out, old password is gone, the link works once
    assert hr.get("/api/me").status_code == 401
    assert anon.post("/api/login", json={"email": USER, "password": PASSWORD}).status_code == 401
    assert anon.post("/api/login", json={"email": USER, "password": NEW}).status_code == 200
    assert anon.post("/api/password/reset", json={"token": token, "password": NEW}).status_code == 400
    assert server.users().list()[0]["name"] == "HR Tester"   # name kept

    # a confirmation with the email ID and the time, never the password
    _wait_for(mail, 2)
    done = mail[1]
    assert done["to"] == USER and done["subject"] == "Your Resume Agent password was changed"
    assert USER in done["body"] and "https://hr.example.test/" in done["body"]
    assert NEW not in done["body"]


def test_new_link_cancels_the_old_one(ready):
    hr, mail, _ = ready
    hr.post("/api/password/forgot", json={"email": USER}); _wait_for(mail, 1)
    hr.post("/api/password/forgot", json={"email": USER}); _wait_for(mail, 2)
    first = re.search(r"#reset=(\S+)", mail[0]["body"]).group(1)
    assert hr.post("/api/password/reset/check", json={"token": first}).status_code == 400
    assert hr.post("/api/password/reset/check", json={"token": _token(mail)}).status_code == 200


def test_expired_link(ready):
    hr, mail, ws = ready
    hr.post("/api/password/forgot", json={"email": USER}); _wait_for(mail)
    path = ws / "password_resets.json"
    data = json.loads(path.read_text())
    for e in data.values():
        e["expires"] = time.time() - 1
    path.write_text(json.dumps(data))
    assert hr.post("/api/password/reset", json={"token": _token(mail), "password": NEW}).status_code == 400


def test_only_a_hash_of_the_link_is_stored(ready):
    hr, mail, ws = ready
    hr.post("/api/password/forgot", json={"email": USER}); _wait_for(mail)
    assert _token(mail) not in (ws / "password_resets.json").read_text()


def test_link_ignores_a_forged_host(ready):
    hr, mail, _ = ready
    hr.post("/api/password/forgot", json={"email": USER}, headers={"Host": "evil.example"})
    _wait_for(mail)
    assert "evil.example" not in mail[0]["body"] and "https://hr.example.test/#reset=" in mail[0]["body"]


def test_no_public_url_sends_nothing_and_alerts(hr, fake_mail):
    # the test client is not on 127.0.0.1, so without server.public_url no link is sent
    hr.post("/api/password/forgot", json={"email": USER})
    time.sleep(0.2)
    assert not fake_mail
    assert any(a["key"] == "reset-email" for a in hr.get("/api/alerts").json()["alerts"])


def test_rate_limited(ready):
    hr, mail, _ = ready
    codes = [hr.post("/api/password/forgot", json={"email": USER}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
