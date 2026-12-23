"""Dashboard sign-in."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import server
from auth import Sessions, Users, check_password, hash_password
from conftest import PASSWORD, USER


def test_password_hash_round_trip():
    h = hash_password("correct horse 42")
    assert h.startswith("pbkdf2_sha256$") and "correct horse" not in h
    assert check_password("correct horse 42", h)
    assert not check_password("wrong", h)


@pytest.mark.parametrize("pw", ["short1", "onlyletterslong", "1234567890123"])
def test_weak_passwords_are_refused(tmp_path, pw):
    with pytest.raises(ValueError):
        Users(tmp_path / "u.json").add("a@example.com", pw)


def test_users_file_never_holds_the_password(tmp_path):
    u = Users(tmp_path / "u.json")
    u.add("A@Example.com", "a-good-pass-9", name="A")
    assert "a-good-pass-9" not in (tmp_path / "u.json").read_text()
    assert u.verify("a@example.com", "a-good-pass-9")["email"] == "a@example.com"
    assert u.verify("a@example.com", "nope") is None
    assert u.remove("a@example.com") and not u.exists()


def test_lockout_after_repeated_failures():
    s = Sessions()
    for _ in range(5):
        s.failed("1.2.3.4")
    assert s.locked_out("1.2.3.4") > 0
    assert s.locked_out("5.6.7.8") == 0


def test_api_needs_sign_in(client):
    for path in ("/api/results", "/api/config", "/api/roles", "/api/audit", "/api/alerts"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/analyze").status_code == 401
    assert client.get("/api/health").status_code == 200


def test_api_docs_are_not_public(client):
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code in (404, 405) or "swagger" not in client.get("/docs").text


def test_sign_in_and_out(workspace):
    server.users().add(USER, PASSWORD)
    c = TestClient(server.app)
    assert c.post("/api/login", json={"email": USER, "password": "wrong-pass-1"}).status_code == 401
    r = c.post("/api/login", json={"email": USER, "password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/api/me").json()["email"] == USER
    assert c.get("/api/results").status_code == 200
    c.post("/api/logout")
    assert c.get("/api/results").status_code == 401


def test_too_many_wrong_passwords_locks_the_address(workspace):
    server.users().add(USER, PASSWORD)
    c = TestClient(server.app)
    for _ in range(5):
        c.post("/api/login", json={"email": USER, "password": "wrong-pass-1"})
    r = c.post("/api/login", json={"email": USER, "password": PASSWORD})
    assert r.status_code == 429


def test_sign_ins_are_in_the_activity_log(hr):
    entries = hr.get("/api/audit").json()["entries"]
    assert entries[0]["action"] == "sign_in" and entries[0]["user"] == USER


def test_downloads_limited_to_routed_files(hr_screened, screened):
    assert hr_screened.get("/api/download/.notified_candidates.json").status_code == 403
    assert hr_screened.get("/api/download/shortlist%2F..%2F..%2Fconfig.yaml").status_code == 403
    name = next((screened / "output" / "shortlist").iterdir()).name
    assert hr_screened.get(f"/api/download/shortlist/{name}").status_code == 200
