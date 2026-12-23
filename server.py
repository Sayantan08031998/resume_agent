#!/usr/bin/env python3
"""Resume Analysis Agent — REST API + web dashboard (FastAPI).

Run:
    .venv/bin/python server.py            # http://localhost:8000
    .venv/bin/python server.py --port 9000

Endpoints:
    GET  /                     web dashboard
    GET  /api/health           liveness + version
    GET  /api/config           current job config, weights, thresholds
    PUT  /api/config           update config (job/weights/thresholds/hard_rules)
    GET  /api/skills           canonical skill taxonomy (for autocomplete)
    GET  /api/resumes          list input files
    POST /api/upload           upload resumes (multipart; optional form field role=<slug>)
    DELETE /api/resumes/{name} delete an uploaded resume
    POST /api/analyze          run analysis; returns ranked results
    GET  /api/results          last analysis results (JSON)
    GET  /api/report           summary report markdown
    GET  /api/candidates/{id}  one candidate's full scorecard data
    POST /api/candidates/{file}/role  HR sets the role for a CV ({"slug": ...})
    GET  /api/candidates/{id}/email?kind=reject|advance  preview an email to the candidate
    POST /api/candidates/{id}/email   HR sends it ({kind, subject, body, resend})
    GET  /api/roles            role rubrics (roles.yaml) + careers-page check
    GET  /api/roles/{slug}     one role rubric
    PUT  /api/roles/{slug}     create/update a role rubric
    GET  /api/download/{path}  download a file from output/shortlist, rejected or report
    POST /api/login, /api/logout, GET /api/me   sign-in (every other /api call needs it)
    GET/POST /api/emails/bulk  preview / send one email to many candidates
    POST /api/candidates/{id}/stage   set the hiring stage ({"stage": "interview"})
    POST /api/export           download candidates as CSV or Excel ({ids, format})
    GET  /api/audit            activity log; POST /api/audit/{id}/undo
    GET  /api/alerts           problems to show HR; POST /api/alerts/{id}/dismiss,
                               POST /api/alerts/check-bounces
    GET  /api/retention        CVs due for deletion; POST /api/retention/delete
    GET  /api/inbox            what the inbox filter did with recent emails
    POST /api/inbox/{uid}/accept   screen an email the filter held back
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent / "src"))

import yaml
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import alerts
import audit
import retention
import stages
from auth import (COOKIE_NAME, RESET_MINUTES, SESSION_HOURS, PasswordResets, Sessions, Users,
                  password_problem)
from parser import SUPPORTED_EXTENSIONS, clean_filename
from reporting import generate_visual_report
from router import write_summary_report
from skills_db import TAXONOMY

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
STATIC_DIR = BASE_DIR / "web"
VERSION = "1.1.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("resume-agent.server")

app = FastAPI(title="Resume Analysis Agent", version=VERSION,
              docs_url=None, redoc_url=None, openapi_url=None)

# ------------------------------------------------------------------ login
sessions = Sessions()
LOGIN = {"required": True}          # --no-login turns it off (this computer only)
OPEN_PATHS = {"/api/health", "/api/login", "/api/logout", "/api/me",
              "/api/password/forgot", "/api/password/reset/check", "/api/password/reset"}


def users() -> Users:
    return Users(Path(os.environ.get("RESUME_AGENT_USERS", str(BASE_DIR / "users.json"))))


def resets() -> PasswordResets:
    return PasswordResets(users().path.with_name("password_resets.json"))


def current_user(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return user["email"] if user else "local"


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Every /api/ call needs a signed-in user, except the login calls themselves."""
    request.state.user = sessions.get(request.cookies.get(COOKIE_NAME))
    path = request.url.path
    if LOGIN["required"] and path.startswith("/api/") and path not in OPEN_PATHS \
            and request.state.user is None:
        return JSONResponse({"detail": "please sign in"}, status_code=401)
    return await call_next(request)


@app.post("/api/login")
def login(payload: dict, request: Request, response: Response) -> dict:
    addr = request.client.host if request.client else "?"
    wait = sessions.locked_out(addr)
    if wait:
        raise HTTPException(429, f"too many failed sign-ins; try again in {wait // 60 + 1} min")
    user = users().verify(str(payload.get("email", "")), str(payload.get("password", "")))
    if not user:
        sessions.failed(addr)
        log.warning("failed sign-in for %s from %s", payload.get("email", "?"), addr)
        raise HTTPException(401, "wrong email or password")
    sessions.succeeded(addr)
    token = sessions.create(user)
    response.set_cookie(COOKIE_NAME, token, max_age=SESSION_HOURS * 3600, httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")
    audit.record(output_root(), user["email"], "sign_in", user["email"], "signed in")
    return {"email": user["email"], "name": user["name"]}


@app.post("/api/logout")
def logout(request: Request, response: Response) -> dict:
    sessions.drop(request.cookies.get(COOKIE_NAME))
    response.delete_cookie(COOKIE_NAME)
    return {"status": "signed out"}


# ------------------------------------------------------------ accounts
INVITE_HOURS = 72


def _require_admin(request: Request) -> str:
    user = current_user(request)
    if LOGIN["required"] and not users().is_admin(user):
        raise HTTPException(403, "only admins can manage accounts")
    return user


def _admins_left(store: Users, without: str) -> int:
    return sum(1 for u in store.list() if u["admin"] and u["email"] != without)


def _send_invite(email: str, name: str, by: str, link: str) -> None:
    from email_bridge import send_candidate_email

    hi = f"Hi {name.split()[0]}," if name.strip() else "Hi,"
    body = (f"{hi}\n\n{by} has given you access to the Resume Agent dashboard, where the "
            f"hiring team screens CVs.\n\n  Your email ID (your sign-in):  {email}\n\n"
            f"To choose your password and sign in, open this link within {INVITE_HOURS // 24} "
            f"days:\n\n{link}\n\nThe link works once. If you weren't expecting this, ignore "
            f"this email.\n")
    out = send_candidate_email(email, "You've been given access to the Resume Agent dashboard", body)
    if not out.get("sent"):
        alerts.raise_alert(output_root(), "sign-in", f"The invitation to {email} could not be sent: "
                           f"{out.get('error') or out.get('reason')}", key=f"invite:{email}")


@app.get("/api/users")
def users_list(request: Request) -> dict:
    _require_admin(request)
    return {"users": users().list(), "you": current_user(request)}


@app.post("/api/users")
def users_add(payload: dict, request: Request) -> dict:
    """Add an account. With a password: ready to use. Without: an emailed invitation
    to choose one (needs email set up)."""
    from email_bridge import email_ready

    by = _require_admin(request)
    store = users()
    email = str(payload.get("email", "")).strip().lower()
    name = str(payload.get("name", "")).strip()[:100]
    admin = bool(payload.get("admin", False))
    password = str(payload.get("password", ""))
    if store.has(email):
        raise HTTPException(409, "there is already an account for this email")
    if password:
        try:
            store.add(email, password, name=name, admin=admin, added_by=by)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        how = "with a password set by the admin"
    else:
        ok, why = email_ready()
        base = _public_url(request)
        if not ok:
            raise HTTPException(400, f"email isn't set up, so no invitation can be sent ({why}); "
                                     "set a password for them instead")
        if not base:
            raise HTTPException(400, "set server.public_url in config.yaml so the invitation link "
                                     "points to the dashboard, or set a password for them instead")
        try:
            store.invite(email, name, admin, by)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        link = f"{base}/#reset={resets().create(email, minutes=INVITE_HOURS * 60)}"
        threading.Thread(target=_send_invite, args=(email, name, by, link), daemon=True).start()
        how = "and emailed an invitation"
    audit.record(output_root(), by, "account", email,
                 f"added {'an admin' if admin else 'an'} account for {email} {how}")
    return {"status": "added", "user": store.get(email), "invited": not password}


@app.put("/api/users/{email}")
def users_update(email: str, payload: dict, request: Request) -> dict:
    by = _require_admin(request)
    store = users()
    email = email.strip().lower()
    if not store.has(email):
        raise HTTPException(404, "no such account")
    changes = {}
    if "name" in payload:
        changes["name"] = str(payload["name"])[:100]
    if "admin" in payload:
        changes["admin"] = bool(payload["admin"])
        if not changes["admin"] and _admins_left(store, email) == 0:
            raise HTTPException(400, "there must be at least one admin")
    store.update(email, **changes)
    if "admin" in changes:
        audit.record(output_root(), by, "account", email,
                     f"{'made' if changes['admin'] else 'removed'} {email} {'an admin' if changes['admin'] else 'as admin'}")
    return {"status": "saved", "user": store.get(email)}


@app.delete("/api/users/{email}")
def users_remove(email: str, request: Request) -> dict:
    by = _require_admin(request)
    store = users()
    email = email.strip().lower()
    if email == by:
        raise HTTPException(400, "you can't remove your own account")
    if not store.has(email):
        raise HTTPException(404, "no such account")
    if store.is_admin(email) and _admins_left(store, email) == 0:
        raise HTTPException(400, "there must be at least one admin")
    store.remove(email)
    sessions.drop_user(email)
    audit.record(output_root(), by, "account", email, f"removed the account for {email}")
    return {"status": "removed"}


@app.post("/api/users/{email}/send-reset")
def users_send_reset(email: str, request: Request) -> dict:
    """An admin emails someone a link to choose a new password."""
    from email_bridge import email_ready

    by = _require_admin(request)
    email = email.strip().lower()
    if not users().has(email):
        raise HTTPException(404, "no such account")
    ok, why = email_ready()
    base = _public_url(request)
    if not ok or not base:
        raise HTTPException(400, why if not ok else "set server.public_url in config.yaml first")
    invited = (users().get(email) or {}).get("invited")
    link = f"{base}/#reset={resets().create(email, minutes=INVITE_HOURS * 60 if invited else RESET_MINUTES)}"
    if invited:
        target, args = _send_invite, (email, (users().get(email) or {}).get("name", ""), by, link)
    else:
        target, args = _send_reset_email, (email, link)
    threading.Thread(target=target, args=args, daemon=True).start()
    audit.record(output_root(), by, "account", email,
                 f"sent {email} {'a new invitation' if invited else 'a password-reset link'}")
    return {"status": "sent"}


# ------------------------------------------------------------ email templates
@app.get("/api/email-templates")
def templates_get() -> dict:
    import email_templates as et

    return {"templates": et.templates(load_config().get("email_templates")),
            "kinds": et.KINDS, "placeholders": et.PLACEHOLDERS}


@app.put("/api/email-templates")
def templates_put(payload: dict, request: Request) -> dict:
    """Save one template ({kind, subject, body}), or go back to the default ({kind, reset: true})."""
    import email_templates as et

    kind = str(payload.get("kind", ""))
    if kind not in et.KINDS:
        raise HTTPException(400, f"unknown email '{kind}'")
    cfg = load_config()
    before = {"email_templates": dict(cfg.get("email_templates") or {})}
    saved = dict(cfg.get("email_templates") or {})
    if payload.get("reset"):
        saved.pop(kind, None)
        what = "went back to the default wording"
    else:
        subject = str(payload.get("subject", "")).strip()
        body = str(payload.get("body", "")).replace("\r\n", "\n").strip() + "\n"
        problem = et.problem(kind, subject, body)
        if problem:
            raise HTTPException(400, problem)
        saved[kind] = {"subject": subject, "body": body}
        what = "changed the wording"
    cfg["email_templates"] = saved
    save_config(cfg)
    audit.record(output_root(), current_user(request), "config", "email templates",
                 f"{what} of the '{et.KINDS[kind]}' email", undo={"type": "config", "prev": before})
    return {"status": "saved", "templates": et.templates(saved)}


@app.post("/api/email-templates/preview")
def templates_preview(payload: dict) -> dict:
    """The email as a candidate would get it, with example values."""
    import email_templates as et

    kind = str(payload.get("kind", ""))
    subject = str(payload.get("subject", ""))
    body = str(payload.get("body", ""))
    problem = et.problem(kind, subject, body)
    if problem:
        return {"problem": problem}
    values = {"first_name": "Priya", "role": "Kernel Engineer - Foundation Models",
              "scheduling": et.scheduling("https://calendly.com/your-team/interview"),
              "cv_file": "Priya_Sharma_Resume.pdf",
              "open_roles": "  • Kernel Engineer - Foundation Models\n  • HPC Infrastructure Engineer"}
    return {"subject": " ".join(et.fill(subject, values).split()), "body": et.fill(body, values)}


# ------------------------------------------------------------ daily digest
def _digest_recipients(st: dict) -> list[str]:
    from email_bridge import load_email_config

    raw = st["to"]
    if not raw:
        try:
            raw = load_email_config()["hr_outbox"].get("to", "")
        except Exception:  # noqa: BLE001
            raw = ""
    return [a.strip() for a in str(raw).replace(";", ",").split(",") if "@" in a]


def _digest_build(request: Optional[Request] = None) -> dict:
    import digest

    cfg = load_config()
    base = _public_url(request) if request is not None else \
        str((cfg.get("server") or {}).get("public_url") or "").rstrip("/")
    return digest.build(cfg, output_root(), input_dir(cfg), _with_notices(state.last_results),
                        public_url=base or "")


def _digest_send(by: str, request: Optional[Request] = None) -> dict:
    import digest
    from email_bridge import email_ready, send_candidate_emails

    ok, why = email_ready()
    if not ok:
        raise HTTPException(400, why)
    st = digest.settings(load_config())
    to = _digest_recipients(st)
    if not to:
        raise HTTPException(400, "no one to send it to: set the digest's recipients")
    d = _digest_build(request)
    results = send_candidate_emails([(a, d["subject"], d["body"]) for a in to])
    sent = [a for a, r in zip(to, results) if r.get("sent")]
    if not sent:
        why = results[0].get("error") or results[0].get("reason")
        alerts.raise_alert(output_root(), "email", f"The daily digest could not be sent: {why}", key="digest")
        raise HTTPException(502, f"digest not sent: {why}")
    alerts.clear(output_root(), "digest")
    digest.mark_sent(output_root(), ", ".join(sent), by)
    log.info("daily digest sent to %s", ", ".join(sent))
    return {"status": "sent", "to": sent, "subject": d["subject"]}


@app.get("/api/digest")
def digest_get(request: Request) -> dict:
    import digest

    st = digest.settings(load_config())
    return {"settings": st, "recipients": _digest_recipients(st),
            "last_sent": digest.last_sent(output_root()), "preview": _digest_build(request)}


@app.put("/api/digest")
def digest_put(payload: dict, request: Request) -> dict:
    import digest

    cfg = load_config()
    before = {"digest": dict(cfg.get("digest") or {})}
    new = {**digest.settings(cfg), **{k: payload[k] for k in ("enabled", "hour", "stale_days", "to") if k in payload}}
    for a in [x.strip() for x in str(new["to"]).replace(";", ",").split(",") if x.strip()]:
        if not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", a):
            raise HTTPException(400, f"'{a}' is not an email address")
    cfg["digest"] = digest.settings({"digest": new})
    save_config(cfg)
    audit.record(output_root(), current_user(request), "config", "daily digest",
                 "changed the daily digest settings", undo={"type": "config", "prev": before})
    return {"status": "saved", "settings": cfg["digest"]}


@app.post("/api/digest/send")
def digest_send_now(request: Request) -> dict:
    user = current_user(request)
    out = _digest_send(user, request)
    audit.record(output_root(), user, "email", "daily digest", f"sent the daily digest to {', '.join(out['to'])}")
    return out


def _digest_loop() -> None:
    """Send the digest once a day, at or after digest.hour."""
    import digest
    from email_bridge import email_ready

    while True:
        time.sleep(600)
        try:
            if digest.due(load_config(), output_root()) and email_ready()[0]:
                _digest_send("system (daily digest)")
        except HTTPException as exc:
            log.warning("daily digest not sent: %s", exc.detail)
        except Exception as exc:  # noqa: BLE001 — never kill the thread
            log.warning("daily digest failed: %s", exc)


# ------------------------------------------------------------ clean-up
def _stale_questions(rows: list[dict]) -> list[dict]:
    """"Which role?" questions that no longer lead anywhere."""
    from role_askback import PendingRoles

    by_file = {r.get("file"): r for r in rows}
    inp = input_dir()
    out = []
    for h, p in PendingRoles(output_root()).all_pending().items():
        f = p.get("file", "")
        row = by_file.get(f)
        if not (inp / f).is_file():
            why = "the CV is no longer here"
        elif not p.get("sent"):
            why = "never sent (no email address)"
        elif row and row.get("decision") != "ON_HOLD":
            why = f"already screened ({row.get('decision', '').lower()})"
        elif not row and retention.routed_copies(output_root(), f):
            why = "already screened"
        elif row and row.get("content_hash") and row["content_hash"] != h:
            why = "asked about an older version of this CV"
        else:
            continue
        out.append({"id": h, "file": f, "email": p.get("email", ""), "asked_at": p.get("asked_at", ""),
                    "reason": why})
    return out


def _not_cvs(rows: list[dict]) -> list[dict]:
    """Files in the CV folder that may not be CVs.

    verdict "not_cv": the text clearly isn't a CV (offered ticked);
    "unsure" or "unreadable": HR decides (offered unticked).
    """
    from mail_filter import looks_like_cv
    from parser import extract_text

    by_file = {r.get("file"): r for r in rows}
    out = []
    for f in sorted(input_dir().iterdir()):
        if not f.is_file() or f.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        row = by_file.get(f.name, {})
        if row.get("decision") == "SHORTLIST" or stages.get_stage(output_root(), stages.candidate_key(row)) in stages.ACTIVE:
            continue          # never offer to remove someone HR is moving forward
        try:
            check = looks_like_cv(extract_text(f))
            verdict, reasons = check.verdict, check.reasons
        except Exception:  # noqa: BLE001 — encrypted or damaged files
            verdict, reasons = "unreadable", ["no text could be read (password-protected or damaged?)"]
        if verdict != "cv":
            out.append({"file": f.name, "verdict": verdict, "reasons": reasons,
                        "decision": row.get("decision", ""),
                        "arrived": time.strftime("%Y-%m-%d", time.localtime(f.stat().st_mtime))})
    return out


@app.get("/api/cleanup")
def cleanup_list() -> dict:
    rows = _with_notices(state.last_results)
    return {"questions": _stale_questions(rows), "not_cvs": _not_cvs(rows)}


@app.post("/api/cleanup")
def cleanup_apply(payload: dict, request: Request) -> dict:
    """Remove the chosen stale questions, and move the chosen non-CV files to the trash."""
    from dedup import DuplicateRegistry
    from role_askback import PendingRoles

    if _analysis_state.get("running"):
        raise HTTPException(409, "a screening run is in progress; try again when it finishes")
    user = current_user(request)
    root = output_root()
    rows = _with_notices(state.last_results)
    want_q = set(payload.get("questions") or [])
    want_f = set(payload.get("files") or [])
    stale = {q["id"]: q for q in _stale_questions(rows)}
    pending = PendingRoles(root)
    removed_q = [stale[h] for h in want_q if h in stale and pending.resolve(h)]
    if removed_q:
        audit.record(root, user, "cleanup", f"{len(removed_q)} question(s)",
                     f"removed {len(removed_q)} old \"which role?\" question(s): "
                     + ", ".join(q["file"] for q in removed_q)[:400])
    allowed = {x["file"] for x in _not_cvs(rows)} if want_f else set()
    trashed = []
    registry = DuplicateRegistry(root)
    for name in sorted(want_f & allowed):
        src = input_dir() / name
        moved = retention.to_trash(root, src)
        for f in retention.routed_copies(root, name):
            f.unlink(missing_ok=True)
        registry.forget_file(name)       # a restored file is screened again
        audit.record(root, user, "delete", name, f"moved {name} to the trash (not a CV)",
                     undo={"type": "restore", "trashed": moved})
        trashed.append(name)
    if trashed:
        _publish_results([])
    return {"questions_removed": len(removed_q), "files_trashed": trashed}


# ------------------------------------------------------------ forgot password
_reset_requests: dict[str, list[float]] = {}
_reset_lock = threading.Lock()
FORGOT_GENERIC = ("If an account exists for that email, a reset link is on its way. "
                  f"It works once, for {RESET_MINUTES} minutes. Nothing arrived? "
                  "Ask whoever runs the server.")


def _too_many(key: str, limit: int, window_s: int) -> bool:
    now = time.time()
    with _reset_lock:
        recent = [t for t in _reset_requests.get(key, []) if t > now - window_s]
        too_many = len(recent) >= limit
        if not too_many:
            recent.append(now)
        _reset_requests[key] = recent
    return too_many


def _public_url(request: Request) -> Optional[str]:
    """The dashboard address for links in emails.

    Taken from server.public_url, never from the request's Host header (which
    a stranger could set to their own site), except on this computer.
    """
    url = str((load_config().get("server") or {}).get("public_url") or "").strip().rstrip("/")
    if url:
        return url
    if request.url.hostname in ("127.0.0.1", "localhost", "::1"):
        return str(request.base_url).rstrip("/")
    return None


def _send_reset_email(email: str, link: str) -> None:
    from email_bridge import send_candidate_email

    body = (f"Hi,\n\nSomeone asked to reset the password for your Resume Agent account "
            f"({email}).\n\nTo choose a new password, open this link within {RESET_MINUTES} "
            f"minutes:\n\n{link}\n\nThe link works once. If you didn't ask for this, ignore "
            f"this email: your password stays the same.\n")
    out = send_candidate_email(email, "Reset your Resume Agent password", body)
    if not out.get("sent"):
        log.warning("password-reset email to %s failed: %s", email, out.get("error") or out.get("reason"))
        alerts.raise_alert(output_root(), "sign-in", "A password-reset email could not be sent: "
                           f"{out.get('error') or out.get('reason')}", key="reset-email")


def _send_changed_email(email: str, when: str, base: Optional[str]) -> None:
    from email_bridge import send_candidate_email

    body = (f"Hi,\n\nThe password for your Resume Agent account was changed.\n\n"
            f"  Email ID (your sign-in):  {email}\n"
            f"  Changed at:               {when}\n"
            + (f"  Sign in at:               {base}/\n" if base else "")
            + "\nFor your security, this email does not include the password.\n\n"
            "If you didn't change it, ask whoever runs the dashboard to reset your account "
            "right away.\n")
    out = send_candidate_email(email, "Your Resume Agent password was changed", body)
    if not out.get("sent"):
        log.warning("password-changed email to %s failed: %s", email, out.get("error") or out.get("reason"))


@app.post("/api/password/forgot")
def forgot_password(payload: dict, request: Request) -> dict:
    """Email a reset link. The answer is the same whether or not the account exists."""
    from email_bridge import email_ready

    email = str(payload.get("email", "")).strip().lower()[:200]
    addr = request.client.host if request.client else "?"
    if _too_many(f"ip:{addr}", 5, 900) or _too_many(f"email:{email}", 3, 3600):
        raise HTTPException(429, "too many reset requests; try again later")
    if not email or not users().has(email):
        return {"message": FORGOT_GENERIC}
    ok, why = email_ready()
    base = _public_url(request)
    if not ok or not base:
        problem = why if not ok else ("set server.public_url in config.yaml to the dashboard's "
                                      "address, so reset links point to it")
        log.warning("password reset for %s not sent: %s", email, problem)
        alerts.raise_alert(output_root(), "sign-in", f"Someone asked for a password reset but no "
                           f"link could be sent: {problem}", key="reset-email")
        return {"message": FORGOT_GENERIC}
    link = f"{base}/#reset={resets().create(email)}"
    # send in the background: the reply time must not show whether the account exists
    threading.Thread(target=_send_reset_email, args=(email, link), daemon=True).start()
    audit.record(output_root(), email, "password", email, "asked for a password-reset link")
    return {"message": FORGOT_GENERIC}


@app.post("/api/password/reset/check")
def reset_check(payload: dict) -> dict:
    email = resets().check(str(payload.get("token", "")))
    if not email:
        raise HTTPException(400, "this reset link has expired or was already used; ask for a new one")
    return {"email": email}


@app.post("/api/password/reset")
def reset_password(payload: dict, request: Request) -> dict:
    """Set a new password with a reset link; signs that account out everywhere."""
    addr = request.client.host if request.client else "?"
    if sessions.locked_out(f"reset:{addr}"):
        raise HTTPException(429, "too many attempts; try again later")
    password = str(payload.get("password", ""))
    problem = password_problem(password)
    if problem:
        raise HTTPException(400, problem)
    token = str(payload.get("token", ""))
    email = resets().use(token)
    if not email:
        sessions.failed(f"reset:{addr}")
        raise HTTPException(400, "this reset link has expired or was already used; ask for a new one")
    try:
        users().set_password(email, password)
    except KeyError:
        raise HTTPException(400, "this account no longer exists")
    sessions.drop_user(email)
    audit.record(output_root(), email, "password", email, "reset the password with an emailed link")
    from email_bridge import email_ready
    if email_ready()[0]:
        threading.Thread(target=_send_changed_email, daemon=True,
                         args=(email, time.strftime("%Y-%m-%d %H:%M:%S"), _public_url(request))).start()
    log.info("password reset for %s", email)
    return {"status": "changed", "email": email}


@app.get("/api/me")
def me(request: Request) -> dict:
    if not LOGIN["required"]:
        return {"email": "local", "name": "", "login_required": False}
    if request.state.user is None:
        raise HTTPException(401, "please sign in")
    return {**{k: request.state.user[k] for k in ("email", "name")}, "login_required": True,
            "admin": users().is_admin(request.state.user["email"])}


# ------------------------------------------------------------------ state
class State:
    """In-memory session state for the running server."""

    def __init__(self) -> None:
        self.last_results: list[dict] = []
        self.last_run_at: Optional[str] = None
        self.evaluations: dict[str, dict] = {}   # candidate_id -> payload


state = State()
RESULTS_NAME = ".last_results.json"


def _publish_results(results: list[dict], trajectory: Optional[dict] = None) -> None:
    """Merge one run's results into what the dashboard shows, and save them.

    A run only returns the CVs it screened (already-processed CVs are skipped
    as duplicates), so a run after a single upload must ADD that CV to the
    table, not replace the table. CVs no longer in input/ are dropped.
    """
    merged = {r["file"]: r for r in state.last_results}
    for r in results:
        merged[r["file"]] = r
    present = {p.name for p in discover(input_dir())}
    rows = [r for f, r in merged.items() if f in present]
    rows.sort(key=lambda r: (r.get("adjusted_score") is not None, r.get("adjusted_score") or 0),
              reverse=True)
    state.last_results = rows
    state.evaluations = {r["id"]: r for r in rows}
    state.last_run_at = _now()
    if trajectory is not None:
        state.trajectory = trajectory
    try:
        path = output_root() / RESULTS_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"ran_at": state.last_run_at, "results": rows},
                                   default=str), encoding="utf-8")
    except OSError as exc:
        log.warning("could not save results: %s", exc)
    _write_reports(rows)


def _load_saved_results() -> None:
    """Show the last results again after a server restart."""
    try:
        data = json.loads((output_root() / RESULTS_NAME).read_text(encoding="utf-8"))
        state.last_results = data.get("results", [])
        state.evaluations = {r["id"]: r for r in state.last_results}
        state.last_run_at = data.get("ran_at")
    except (OSError, json.JSONDecodeError, KeyError):
        pass


# --------------------------------------------------------------- helpers
def load_config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    for key in ("paths", "weights", "thresholds", "hard_rules", "job", "output"):
        cfg.setdefault(key, {})
    return cfg


def save_config(cfg: dict) -> None:
    with CONFIG_PATH.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, allow_unicode=True)


def config_flag(name: str, default: bool = True) -> bool:
    """Read a boolean toggle from config.yaml (server section)."""
    cfg = load_config()
    return bool(cfg.get("server", {}).get(name, default))


def resolve_paths(cfg: dict) -> dict:
    paths = dict(cfg["paths"])
    for key, value in paths.items():
        p = Path(str(value))
        paths[key] = p if p.is_absolute() else (BASE_DIR / p)
    return paths


def input_dir(cfg: Optional[dict] = None) -> Path:
    cfg = cfg or load_config()
    return resolve_paths(cfg)["input_dir"]


def output_root() -> Path:
    return resolve_paths(load_config())["output_root"]


def discover(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [
        p for p in sorted(folder.rglob("*"))
        if p.is_file()
        and p.suffix.lower() in SUPPORTED_EXTENSIONS
        and not p.name.startswith(("~$", ".", "_"))
    ]


def _write_reports(rows: list[dict]) -> None:
    """Rewrite the summary and visual reports from every CV in the results
    table, so the Report tab matches the dashboard (a run only screens new
    CVs). CVs on hold have no score and are left out. Never raises."""
    from types import SimpleNamespace as NS

    from roles import open_roles

    scored = [r for r in rows if r.get("adjusted_score") is not None]
    if not scored:
        return
    cfg = load_config()
    evals = []
    for r in scored:
        b = r.get("breakdown") or {}
        evals.append(NS(
            candidate=NS(name=r["name"], email=r.get("email", ""), phone=r.get("phone", ""),
                         location="", total_experience_years=r.get("experience_years", 0),
                         max_job_title=r.get("max_job_title", ""), fields_of_study=[],
                         skills=r.get("skills", [])),
            score=NS(skills_score=b.get("skills", 0), experience_score=b.get("experience", 0),
                     education_score=b.get("education", 0), keyword_score=b.get("keywords", 0),
                     quality_score=b.get("quality", 0)),
            total_score=r["adjusted_score"], decision=r["decision"], reasons=r.get("reasons", []),
            matched_required=r.get("matched_required", []),
            missing_required=r.get("missing_required", []),
            matched_preferred=r.get("matched_preferred", []),
            target_role=r.get("target_role") or "",
        ))
    if open_roles():
        used = sorted({e.target_role for e in evals if e.target_role})
        job = {"title": used[0] if len(used) == 1 else f"{len(used)} roles", "department": "",
               "roles": used, "multi_role": True}
    else:
        job = cfg["job"]
    paths = resolve_paths(cfg)
    try:
        write_summary_report(evals, job, paths["report_file"])  # type: ignore[arg-type]
        generate_visual_report(evals, job, paths["output_root"] / "report",  # type: ignore[arg-type]
                               cutoff=float(cfg["thresholds"].get("shortlist_score", 60)))
    except Exception as exc:  # noqa: BLE001 — reporting must never break the dashboard
        log.error("report rewrite failed: %s", exc)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- routes
@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "version": VERSION, "time": _now()}


@app.get("/api/config")
def get_config() -> dict:
    return load_config()


@app.put("/api/config")
def update_config(payload: dict, request: Request) -> dict:
    """Merge-update top-level config sections (job/weights/thresholds/hard_rules/output)."""
    cfg = load_config()
    allowed = {"job", "weights", "thresholds", "hard_rules", "output", "notifications", "retention", "inbox"}
    for key, value in payload.items():
        if key not in allowed:
            raise HTTPException(400, f"cannot update '{key}' via API; allowed: {sorted(allowed)}")
        if not isinstance(value, dict):
            raise HTTPException(400, f"'{key}' must be an object")
        cfg[key] = {**cfg.get(key, {}), **value}
    before = {k: load_config().get(k, {}) for k in payload}
    save_config(cfg)
    audit.record(output_root(), current_user(request), "config", "config.yaml",
                 f"changed settings: {', '.join(payload)}", undo={"type": "config", "prev": before})
    log.info("config updated (sections: %s)", ", ".join(payload))
    return {"status": "saved", "config": cfg}


@app.get("/api/skills")
def skills_catalog() -> dict:
    """Canonical skills grouped by category — powers frontend autocomplete."""
    by_cat: dict[str, list[str]] = {}
    for canonical, (_aliases, category) in TAXONOMY.items():
        by_cat.setdefault(category, []).append(canonical)
    return {"count": len(TAXONOMY), "categories": by_cat}


@app.get("/api/resumes")
def list_resumes() -> dict:
    folder = input_dir()
    files = discover(folder)
    outcomes = _registry_outcomes()
    return {
        "count": len(files),
        "resumes": [
            {
                "name": f.name,
                "size_kb": round(f.stat().st_size / 1024, 1),
                "decision": outcomes.get(f.name, {}).get("decision"),
                "score": outcomes.get(f.name, {}).get("score"),
                "target_role": outcomes.get(f.name, {}).get("target_role"),
                "duplicate_of": outcomes.get(f.name, {}).get("duplicate_of"),
            }
            for f in files
        ],
    }


def _registry_outcomes() -> dict[str, dict]:
    """file → {decision, score, target_role} from the dedup registry + last run."""
    out: dict[str, dict] = {}
    try:
        reg_path = output_root() / ".cv_registry.json"
        if reg_path.is_file():
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            # map by stored file name
            for entry in data.get("by_hash", {}).values():
                out[entry["file"]] = {
                    "decision": entry.get("decision"),
                    "score": entry.get("score"),
                    "target_role": entry.get("target_role"),
                }
        dup_path = output_root() / ".duplicates.json"
        if dup_path.is_file():
            for f, of in json.loads(dup_path.read_text(encoding="utf-8")).items():
                out[f] = {"decision": "DUPLICATE", "score": None, "target_role": None, "duplicate_of": of}
        # overlay richer info (scores, roles) from the last analysis results
        for r in state.last_results:
            if r.get("file") in out or r.get("file"):
                out[r["file"]] = {
                    "decision": r.get("decision"),
                    "score": r.get("adjusted_score", r.get("score")),
                    "target_role": r.get("target_role"),
                }
    except Exception:  # noqa: BLE001 — display-only, never break listing
        pass
    return out


@app.post("/api/upload")
async def upload(request: Request, files: list[UploadFile] = File(...),
                 role: str = Form("")) -> dict:
    """Save uploaded CVs to input/ and screen them in the background.

    role (optional): the role slug HR is uploading these CVs for. Manual
    uploads have no email subject, so without it the role must come from the
    CV text or file name; with it, every uploaded CV is scored for that role.
    """
    from roles import RoleAssignments, open_roles

    role = (role or "").strip()
    roles = open_roles()
    if role and role not in roles:
        raise HTTPException(400, f"'{role}' is not an open role; choose one of: {', '.join(roles)}")
    folder = input_dir()
    folder.mkdir(parents=True, exist_ok=True)
    saved, rejected, renamed = [], [], []
    for f in files:
        suffix = Path(f.filename or "").suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            rejected.append({"name": f.filename, "reason": f"unsupported type '{suffix}'"})
            continue
        data = await f.read()
        if len(data) > 15 * 1024 * 1024:
            rejected.append({"name": f.filename, "reason": "file too large (>15MB)"})
            continue
        dest = folder / Path(f.filename).name  # basename only — no traversal
        if dest.is_file() and dest.read_bytes() != data:
            # a different CV with the same name (e.g. "Resume.pdf"): keep both
            n = 2
            while (folder / f"{dest.stem}_{n}{dest.suffix}").exists():
                n += 1
            renamed.append({"from": dest.name, "to": f"{dest.stem}_{n}{dest.suffix}"})
            dest = folder / f"{dest.stem}_{n}{dest.suffix}"
        dest.write_bytes(data)
        saved.append(dest.name)
        if role:
            RoleAssignments(output_root()).set(dest.name, role)
        log.info("uploaded %s (%.1f KB)%s", dest.name, len(data) / 1024,
                 f" for role {role}" if role else "")

    if saved:
        audit.record(output_root(), current_user(request), "upload", ", ".join(saved[:10]),
                     f"uploaded {len(saved)} CV(s)" + (f" for {roles[role]['title']}" if role else ""))

    # ── async pipeline: screen the new uploads in the background ──────────
    analysis = None
    if saved and config_flag("auto_analyze", True):
        analysis = trigger_background_analysis(
            reason=f"{len(saved)} upload(s): {', '.join(saved[:3])}")
    return {"saved": saved, "rejected": rejected, "renamed": renamed,
            "role": roles[role]["title"] if role else None, "analysis": analysis}


# ─────────────────────────── background analysis ───────────────────────────
_analysis_lock = threading.Lock()
_analysis_state: dict = {"running": False, "started_at": None, "reason": "",
                         "finished_at": None, "summary": None, "error": None}


def trigger_background_analysis(reason: str = "manual") -> Optional[dict]:
    """Run the full agent once in a daemon thread; returns run info.

    Safe to call repeatedly — concurrent triggers collapse into one run.
    """
    with _analysis_lock:
        if _analysis_state["running"]:
            # files uploaded mid-run were not in that run's file list:
            # run once more when it finishes so they are screened too
            _analysis_state["rerun"] = True
            log.info("analysis already running (%s) — will run again after it", _analysis_state["reason"])
            return {"status": "queued"}
        _analysis_state.update(running=True, started_at=time.time(), rerun=False,
                               reason=reason, finished_at=None, summary=None, error=None)

    def _run():
        try:
            sys.path.insert(0, str(Path(__file__).parent / "src"))
            from screening_agent import run_agent
            cfg = load_config()
            paths = resolve_paths(cfg)
            summary = run_agent(cfg, paths)
            with _analysis_lock:
                again = _analysis_state.pop("rerun", False)
            if again:
                log.info("running again for files uploaded during the last run")
                first = summary.get("results", [])
                summary = run_agent(load_config(), paths)
                seen = {r["file"] for r in summary.get("results", [])}
                summary["results"] = [r for r in first if r["file"] not in seen] + summary["results"]
            results = summary.get("results", [])
            # publish to the dashboard so /api/results reflects this run
            _publish_results(results, summary.get("trajectory", {}))
            with _analysis_lock:
                _analysis_state.update(
                    running=False, finished_at=time.time(), summary={
                        "processed": len(results),
                        "shortlisted": sum(1 for r in results
                                           if r.get("decision") == "SHORTLIST"),
                        "rejected": sum(1 for r in results
                                        if r.get("decision") == "REJECT"),
                    })
            log.info("background analysis done (%s)", reason)
        except Exception as exc:  # noqa: BLE001 — surface, never crash the server
            log.error("background analysis failed: %s", exc)
            alerts.raise_alert(output_root(), "run", f"A screening run failed: {exc}", key="run")
            with _analysis_lock:
                _analysis_state.update(running=False, error=str(exc),
                                       finished_at=time.time())

    threading.Thread(target=_run, name="auto-analyze", daemon=True).start()
    return {"status": "started", "reason": reason}


@app.get("/api/analysis-status")
def analysis_status() -> dict:
    """Poll this from the UI to know when an auto-triggered run finishes."""
    with _analysis_lock:
        s = dict(_analysis_state)
    if s.get("started_at"):
        s["elapsed_s"] = round((s.get("finished_at") or time.time()) - s["started_at"], 1)
    return s


@app.delete("/api/resumes/{name}")
def delete_resume(name: str, request: Request) -> dict:
    """Move a CV to the trash (undo from the Activity tab; emptied after trash_days)."""
    target = (input_dir() / name).resolve()
    if input_dir().resolve() not in target.parents or not target.is_file():
        raise HTTPException(404, "resume not found")
    trashed = retention.to_trash(output_root(), target)
    _publish_results([])          # drops the deleted CV from the results table
    audit.record(output_root(), current_user(request), "delete", name, f"deleted {name}",
                 undo={"type": "restore", "trashed": trashed})
    return {"status": "deleted", "name": name}


# ------------------------------------------------------------------ roles
@app.get("/api/roles")
def roles_list(refresh: bool = False) -> dict:
    """Role rubrics from roles.yaml, plus how they compare to the careers page.

    mode is "multi_role" when roles.yaml has open roles, else "single_job"
    (every CV is scored against config.yaml's job).
    """
    from roles import careers_check, load_roles, unknown_skills

    roles = load_roles()
    open_count = sum(1 for r in roles.values() if r["status"] != "closed")
    return {
        "mode": "multi_role" if open_count else "single_job",
        "roles": [{**r, "unknown_skills": unknown_skills(r)} for r in roles.values()],
        "careers": careers_check(roles, output_root(), refresh=refresh) if roles else None,
    }


@app.get("/api/roles/{slug}")
def role_get(slug: str) -> dict:
    from roles import load_roles

    roles = load_roles()
    if slug not in roles:
        raise HTTPException(404, f"no role '{slug}' in roles.yaml")
    return roles[slug]


@app.put("/api/roles/{slug}")
def role_put(slug: str, payload: dict, request: Request) -> dict:
    """Create or update one role's rubric (written to roles.yaml)."""
    import roles as roles_mod

    before = None
    try:
        raw = yaml.safe_load(roles_mod.ROLES_PATH.read_text(encoding="utf-8")) or {}
        before = (raw.get("roles") or {}).get(slug)
    except OSError:
        pass
    try:
        role = roles_mod.save_role(slug, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    changed = sorted(k for k in payload if (before or {}).get(k) != payload[k])
    audit.record(output_root(), current_user(request), "rubric", slug,
                 f"{'edited' if before else 'created'} the rubric for {role['title']}"
                 + (f" ({', '.join(changed)})" if changed and before else ""),
                 undo={"type": "rubric", "slug": slug, "prev": before} if before else None)
    return {"status": "saved", "role": role}


def _apply_role(file_name: str, slug: Optional[str]) -> list[str]:
    """Set (or with None, clear) HR's role for a CV and clear its earlier result,
    so the next run screens it again. Returns the output files removed."""
    from dedup import DuplicateRegistry
    from roles import RoleAssignments

    root = output_root()
    RoleAssignments(root).set(file_name, slug)
    DuplicateRegistry(root).forget_file(file_name)
    removed = []
    for f in retention.routed_copies(root, file_name):
        f.unlink()
        removed.append(f"{f.parent.name}/{f.name}")
    return removed


@app.post("/api/candidates/{file_name}/role")
def assign_role(file_name: str, payload: dict, request: Request) -> dict:
    """HR picks the role for a CV. It is scored against that role on the next run."""
    from roles import RoleAssignments, open_roles

    slug = str(payload.get("slug", "")).strip()
    roles = open_roles()
    if slug not in roles:
        raise HTTPException(400, f"'{slug}' is not an open role; choose one of: {', '.join(roles)}")
    src = (input_dir() / file_name).resolve()
    if input_dir().resolve() not in src.parents or not src.is_file():
        raise HTTPException(404, "resume not found in input/")

    prev = RoleAssignments(output_root()).get(src.name)
    removed = _apply_role(src.name, slug)
    audit.record(output_root(), current_user(request), "role", src.name,
                 f"set the role of {src.name} to {roles[slug]['title']}",
                 undo={"type": "role", "file": src.name, "prev": prev})
    log.info("role for %s set to %s by HR (removed %d earlier output file(s))",
             src.name, slug, len(removed))
    return {"status": "assigned", "file": src.name, "slug": slug, "title": roles[slug]["title"],
            "removed": removed, "note": "run the analysis again to score it against this role"}


# ------------------------------------------------- HR emails to candidates
_email_lock = threading.Lock()
EMAIL_KINDS = {"reject": "REJECT", "advance": "ADVANCE"}


def _row_by_id(cid: str) -> dict:
    row = next((r for r in state.last_results if r.get("id") == cid), None)
    if row is None:
        raise HTTPException(404, "candidate not found; run the analysis again")
    return row


def _with_notices(rows: list[dict]) -> list[dict]:
    """Add 'emailed' ({decision, at, by, role}) and 'stage' to each row."""
    from screening_agent import _load_notices, notice_for_cv

    root = output_root()
    notices = _load_notices(root)
    all_st = stages.all_stages(root)
    out = []
    for r in rows:
        key = stages.candidate_key(r) if r.get("decision") != "ERROR" else ""
        this, earlier = notice_for_cv(notices, key, r.get("file", ""))
        extra = {"stage": all_st.get(key, {}).get("stage", "screening") if key else "screening"}
        if this:
            extra["emailed"] = _notice_view(this)
        if earlier:
            extra["emailed_before"] = _notice_view(earlier)
        out.append({**r, **extra})
    return out


def _notice_view(entry: dict) -> dict:
    return {k: entry.get(k) for k in ("decision", "at", "by", "role", "file")}


def _earlier_warning(earlier: Optional[dict]) -> Optional[str]:
    if not earlier:
        return None
    what = {"ADVANCE": "a next-stage email", "REJECT": "a rejection"}.get(earlier.get("decision"), "an email")
    return (f"this person was sent {what} on {(earlier.get('at') or '?')[:10]} for an earlier CV "
            f"({earlier.get('file') or 'unknown file'})")


def _booking_url(row: dict) -> str:
    from roles import load_roles

    role = load_roles().get(row.get("target_slug") or "", {})
    return (role.get("booking_url") or
            load_config().get("notifications", {}).get("interview_booking_url") or "")


def _after_email(row: dict, kind: str, user: str) -> None:
    """Move the candidate's stage on after an email: next stage → interview, reject → rejected."""
    key = stages.candidate_key(row)
    if not key:
        return
    current = stages.get_stage(output_root(), key)
    new = "interview" if kind == "advance" else "rejected"
    if current == "screening" or (kind == "reject" and current != "rejected"):
        stages.set_stage(output_root(), key, new, user, row.get("file", ""))


def _email_problems(row: dict, kind: str) -> tuple[list[str], list[str]]:
    """(blocking problems, warnings) for emailing this candidate."""
    from email_bridge import email_ready

    blocking, warnings = [], []
    ok, why = email_ready()
    if not ok:
        blocking.append(why)
    if not (row.get("email") or "").strip():
        blocking.append("no email address was found on this CV")
    if row.get("decision") in ("ON_HOLD", "ERROR"):
        blocking.append("this CV has no role yet; set its role and run the analysis first")
    if row.get("needs_review"):
        warnings.append(f"the role needs HR review: {row.get('review_reason', '')}".rstrip(": "))
    if kind == "reject" and row.get("decision") == "SHORTLIST":
        warnings.append("the agent shortlisted this candidate")
    if kind == "advance" and row.get("decision") == "REJECT":
        warnings.append("the agent rejected this candidate")
    if kind == "reject" and row.get("rubric_status") == "draft":
        warnings.append("this CV was scored against a draft rubric that HR has not approved")
    return blocking, warnings


@app.get("/api/candidates/{cid}/email")
def email_preview(cid: str, kind: str) -> dict:
    """The email HR is about to send: address, subject, body, and anything to check first."""
    from email_bridge import candidate_email
    from screening_agent import _load_notices, _notice_key, notice_for_cv

    if kind not in EMAIL_KINDS:
        raise HTTPException(400, "kind must be 'reject' or 'advance'")
    row = _row_by_id(cid)
    role = row.get("target_role") or load_config().get("job", {}).get("title", "open role")
    blocking, warnings = _email_problems(row, kind)
    prior, earlier = notice_for_cv(_load_notices(output_root()), _notice_key(row), row.get("file", ""))
    if _earlier_warning(earlier):
        warnings = [_earlier_warning(earlier)] + warnings
    return {"kind": kind, "to": row.get("email", ""), "name": row.get("name", ""), "role": role,
            **candidate_email(kind, row, role, booking_url=_booking_url(row),
                              custom=load_config().get("email_templates")),
            "can_send": not blocking, "blocking": blocking, "warnings": warnings,
            "already": {k: prior.get(k) for k in ("decision", "at", "by")} if prior else None}


@app.post("/api/candidates/{cid}/email")
def email_send(cid: str, payload: dict, request: Request) -> dict:
    """HR sends a candidate a rejection or a next-stage email.

    payload: {kind: reject|advance, subject, body, resend: bool}
    A candidate who was already emailed is refused with 409 unless resend is true.
    Works whether or not notifications.reject_emails is on: that setting only
    controls the emails the agent sends by itself.
    """
    from email_bridge import send_candidate_email
    from screening_agent import (_load_notices, _notice_key, _save_notices, notice_for_cv,
                                 record_notice)

    kind = str(payload.get("kind", ""))
    if kind not in EMAIL_KINDS:
        raise HTTPException(400, "kind must be 'reject' or 'advance'")
    subject = str(payload.get("subject", "")).strip()
    body = str(payload.get("body", "")).strip()
    if not subject or not body:
        raise HTTPException(400, "the subject and the message can't be empty")
    if len(subject) > 300 or len(body) > 20000:
        raise HTTPException(400, "the subject or the message is too long")
    row = _row_by_id(cid)
    blocking, _ = _email_problems(row, kind)
    if blocking:
        raise HTTPException(400, "; ".join(blocking))

    root = output_root()
    key = _notice_key(row)
    user = current_user(request)
    if not _email_lock.acquire(timeout=60):
        raise HTTPException(409, "another email is being sent; try again")
    try:
        notices = _load_notices(root)
        prior, _ = notice_for_cv(notices, key, row.get("file", ""))
        if prior and not payload.get("resend"):
            raise HTTPException(409, f"already emailed ({prior.get('decision', '?').lower()}) "
                                     f"on {prior.get('at', '?')}")
        out = send_candidate_email(row["email"], subject, body + "\n")
        if not out.get("sent"):
            why = out.get("error") or out.get("reason", "?")
            alerts.raise_alert(root, "email", f"An email to {row['email']} failed: {why}",
                               key="email:hr-send")
            raise HTTPException(502, f"email not sent: {why}")
        alerts.clear(root, "email:hr-send")
        role = row.get("target_role") or ""
        entry = record_notice(notices, key, EMAIL_KINDS[kind], row.get("file", ""), role, by=user)
        _save_notices(root, notices)
    finally:
        _email_lock.release()
    _after_email(row, kind, user)
    audit.record(root, user, "email", row.get("file", ""),
                 f"sent a {'next-stage' if kind == 'advance' else 'rejection'} email to "
                 f"{row.get('name', '')} ({role or 'no role'})")
    log.info("HR sent a %s email for %s (%s)", kind, row.get("file"), role or "no role")
    return {"status": "sent", "to": row["email"], "subject": subject,
            "emailed": {k: entry.get(k) for k in ("decision", "at", "by", "role")}}


# ------------------------------------------------------------------ inbox
@app.get("/api/inbox")
def inbox_log(limit: int = 100) -> dict:
    """Recent emails that carried a CV: screened, or held for HR to check.

    Skipped emails (newsletters, invoices, bounces...) are never shown here;
    they stay in output/.inbox_log.json for troubleshooting only.
    """
    from email_bridge import INBOX_LOG_NAME, email_ready

    try:
        entries = json.loads((output_root() / INBOX_LOG_NAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        entries = []
    ok, why = email_ready()
    return {"email_ready": ok, "why": why,
            "entries": [e for e in reversed(entries)
                        if e.get("verdict") in ("saved", "review")][:max(1, min(limit, 300))]}


@app.post("/api/inbox/{uid}/accept")
def inbox_accept(uid: str, request: Request) -> dict:
    """HR: this email does have a CV. Save its attachments and screen them."""
    from email_bridge import INBOX_LOG_NAME, fetch_by_uid

    try:
        saved = fetch_by_uid(uid, input_dir(), output_root() / INBOX_LOG_NAME)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"couldn't read the inbox: {exc}")
    if not saved:
        raise HTTPException(400, "that email has no PDF, Word or text attachment")
    audit.record(output_root(), current_user(request), "upload", ", ".join(saved),
                 f"screened {', '.join(saved)} from an email the filter had held back")
    analysis = trigger_background_analysis(reason=f"HR accepted an email: {', '.join(saved)}") \
        if config_flag("auto_analyze", True) else None
    return {"saved": saved, "analysis": analysis}


# ------------------------------------------------------------- bulk email
@app.post("/api/candidates/{cid}/ask-role")
def ask_role(cid: str, request: Request) -> dict:
    """Email a held candidate "which position are you applying for?".

    Sent from the CV inbox, so their reply comes back to the agent: the reply
    check finds it, and the CV is screened against the role they name.
    """
    from email_bridge import email_ready
    from role_askback import MAX_ASKS, PendingRoles, send_role_question
    from roles import open_roles

    row = _row_by_id(cid)
    if row.get("decision") != "ON_HOLD":
        raise HTTPException(400, "only CVs on hold without a role can be asked")
    to = (row.get("email") or "").strip()
    if not to:
        raise HTTPException(400, "there is no email address on this CV")
    h = row.get("content_hash") or ""
    if not h:
        raise HTTPException(400, "analyse the CVs again first, then ask")
    ok, why = email_ready()
    if not ok:
        raise HTTPException(400, why)
    jobs = list(open_roles().values())
    if not jobs:
        raise HTTPException(400, "no roles are open, so there is nothing to ask about")
    root = output_root()
    user = current_user(request)
    if not _email_lock.acquire(timeout=60):
        raise HTTPException(409, "another email is being sent; try again")
    try:
        pending = PendingRoles(root)
        prior = pending.get(h) or {}
        count = int(prior.get("ask_count", 0))
        if count >= MAX_ASKS:
            raise HTTPException(409, f"already asked {count} times; assign a role yourself")
        out = send_role_question(to, row.get("name") if row.get("name") != "Unknown" else "",
                                 jobs, file_ref=row.get("file", ""), automatic=False,
                                 custom=load_config().get("email_templates"))
        if not out.get("sent"):
            alerts.raise_alert(root, "email", f"The role question to {to} failed: {out.get('error')}",
                               key="email:hr-send")
            raise HTTPException(502, f"email not sent: {out.get('error')}")
        alerts.clear(root, "email:hr-send")
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        pending.set_asked(h, {"email": to, "file": row.get("file", ""), "ask_count": count + 1,
                              "asked_at": now, "sent": True, "by": user})
    finally:
        _email_lock.release()
    asked = {"at": now, "by": user, "count": count + 1}
    note = f"asked {to} which role on {now[:10]}; waiting for their reply"
    for r in state.last_results:
        if r.get("id") == cid:
            r.update(hold_kind="ask_sent", note=note, reasons=[note], asked_role=asked)
    audit.record(root, user, "email", row.get("file", ""),
                 f"asked {row.get('name', '')} which role they are applying for")
    log.info("HR asked %s which role (%s)", row.get("file"), user)
    return {"status": "sent", "to": to, "asked_role": asked, "note": note}


REPLY_CHECK_MINUTES = 10


def _reply_watch() -> None:
    """Every few minutes, check for answers to the role question.

    When a candidate who was asked has replied, run the analysis: the agent
    reads the reply and screens the CV against the role they named.
    """
    from email_bridge import email_ready
    from role_askback import PendingRoles, find_role_reply

    seen: set[str] = set()
    while True:
        time.sleep(REPLY_CHECK_MINUTES * 60)
        try:
            if not email_ready()[0]:
                continue
            new = False
            for h, p in PendingRoles(output_root()).all_pending().items():
                if not p.get("sent") or not p.get("email"):
                    continue
                try:
                    since = time.mktime(time.strptime(p.get("asked_at", ""), "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    since = 0.0
                reply = find_role_reply(p["email"], since)
                if reply and reply["message_id"] not in seen:
                    seen.add(reply["message_id"])
                    new = True
            if new:
                log.info("a candidate answered the role question; analysing again")
                trigger_background_analysis("a candidate replied with their role")
        except Exception as exc:  # noqa: BLE001 — never kill the thread
            log.warning("role-reply check failed: %s", exc)


BULK_DECISION = {"reject": "REJECT", "advance": "SHORTLIST"}


def _bulk_split(kind: str, role: str) -> tuple[list[dict], list[dict]]:
    """(who would get the email, who is left out and why) for a bulk send."""
    from email_bridge import email_ready
    from screening_agent import _load_notices, notice_for_cv

    ok, why = email_ready()
    if not ok:
        raise HTTPException(400, why)
    notices = _load_notices(output_root())
    send, skip = [], []
    for r in state.last_results:
        if r.get("decision") != BULK_DECISION[kind]:
            continue
        if role and r.get("target_slug") != role:
            continue
        reason = ""
        prior, earlier = notice_for_cv(notices, stages.candidate_key(r), r.get("file", ""))
        if not (r.get("email") or "").strip():
            reason = "no email address on the CV"
        elif prior:
            reason = f"already emailed on {prior.get('at', '?')[:10]}"
        elif r.get("needs_review"):
            reason = "role needs HR review"
        item = {"id": r["id"], "name": r.get("name", ""), "email": r.get("email", ""),
                "role": r.get("target_role", ""), "score": r.get("adjusted_score")}
        if earlier and not reason:
            item["note"] = _earlier_warning(earlier)
        (skip if reason else send).append({**item, "reason": reason} if reason else item)
    return send, skip


def _fill(template: str, row: dict) -> str:
    first = (row.get("name") or "there").split()[0].title()
    return template.replace("{first_name}", first).replace("{role}", row.get("target_role") or "")


@app.get("/api/emails/bulk")
def bulk_preview(kind: str, role: str = "") -> dict:
    """Who a bulk email would go to, who is left out, and the editable template.

    The template may use {first_name} and {role}; they are filled per candidate.
    """
    from email_bridge import candidate_email
    from roles import load_roles

    if kind not in BULK_DECISION:
        raise HTTPException(400, "kind must be 'reject' or 'advance'")
    send, skip = _bulk_split(kind, role)
    booking = (load_roles().get(role, {}).get("booking_url") if role else "") or \
        load_config().get("notifications", {}).get("interview_booking_url") or ""
    tpl = candidate_email(kind, {"first_name": "{first_name}"}, "{role}", booking_url=booking,
                          custom=load_config().get("email_templates"))
    warnings = []
    if kind == "reject":
        drafts = {r["target_role"] for r in state.last_results
                  if r.get("rubric_status") == "draft" and any(x["id"] == r["id"] for x in send)}
        if drafts:
            warnings.append("these rejections are based on draft rubrics HR has not approved: "
                            + ", ".join(sorted(drafts)))
    return {"kind": kind, "role": role, "recipients": send, "skipped": skip,
            "warnings": warnings, **tpl}


@app.post("/api/emails/bulk")
def bulk_send(payload: dict, request: Request) -> dict:
    """Send the same email to many candidates. payload: {kind, role, ids, subject, body}.

    Only candidates the preview offered are emailed (anyone emailed since is
    skipped). Each gets the template with {first_name} and {role} filled in.
    """
    from email_bridge import send_candidate_emails
    from screening_agent import _load_notices, _save_notices, record_notice

    kind = str(payload.get("kind", ""))
    if kind not in BULK_DECISION:
        raise HTTPException(400, "kind must be 'reject' or 'advance'")
    subject = str(payload.get("subject", "")).strip()
    body = str(payload.get("body", "")).strip()
    if not subject or not body:
        raise HTTPException(400, "the subject and the message can't be empty")
    ids = set(payload.get("ids") or [])
    if not ids:
        raise HTTPException(400, "choose at least one candidate")
    if len(ids) > 500:
        raise HTTPException(400, "send at most 500 emails at a time")
    user = current_user(request)
    root = output_root()
    if not _email_lock.acquire(timeout=60):
        raise HTTPException(409, "another email is being sent; try again")
    try:
        send, _ = _bulk_split(kind, str(payload.get("role", "")))
        rows = {r["id"]: r for r in state.last_results}
        targets = [rows[x["id"]] for x in send if x["id"] in ids]
        results = send_candidate_emails(
            [(r["email"], _fill(subject, r), _fill(body, r) + "\n") for r in targets])
        notices = _load_notices(root)
        sent, failed = [], []
        for r, out in zip(targets, results):
            if out.get("sent"):
                record_notice(notices, stages.candidate_key(r), EMAIL_KINDS[kind],
                              r.get("file", ""), r.get("target_role", ""), by=user)
                sent.append(r)
            else:
                failed.append({"name": r.get("name"), "email": r.get("email"),
                               "error": out.get("error") or out.get("reason", "?")})
        _save_notices(root, notices)
    finally:
        _email_lock.release()
    for r in sent:
        _after_email(r, kind, user)
    if failed:
        alerts.raise_alert(root, "email", f"{len(failed)} of {len(targets)} bulk emails failed: "
                           + "; ".join(f"{f['email']} ({f['error']})" for f in failed[:5]),
                           key="email:bulk")
    label = "next-stage" if kind == "advance" else "rejection"
    audit.record(root, user, "bulk_email", payload.get("role") or "all roles",
                 f"sent {len(sent)} {label} email(s)" + (f", {len(failed)} failed" if failed else "")
                 + ": " + ", ".join(r.get("name", "") for r in sent[:20])
                 + (" …" if len(sent) > 20 else ""))
    log.info("bulk %s email by %s: %d sent, %d failed", kind, user, len(sent), len(failed))
    return {"sent": len(sent), "failed": failed,
            "skipped": len(ids) - len(targets)}


# ----------------------------------------------------------------- stages
@app.post("/api/candidates/{cid}/stage")
def set_candidate_stage(cid: str, payload: dict, request: Request) -> dict:
    row = _row_by_id(cid)
    stage = str(payload.get("stage", ""))
    user = current_user(request)
    key = stages.candidate_key(row)
    try:
        prev = stages.set_stage(output_root(), key, stage, user, row.get("file", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if prev != stage:
        audit.record(output_root(), user, "stage", row.get("file", ""),
                     f"moved {row.get('name', '')} from {stages.STAGES[prev]} to {stages.STAGES[stage]}",
                     undo={"type": "stage", "key": key, "stage": prev, "file": row.get("file", "")})
    return {"stage": stage, "previous": prev}


# ----------------------------------------------------------------- export
EXPORT_COLUMNS = [("Name", "name"), ("Email", "email"), ("Phone", "phone"),
                  ("Role", "target_role"), ("Score", "adjusted_score"), ("Decision", "decision"),
                  ("Stage", "stage"), ("Experience (years)", "experience_years"),
                  ("Matched required skills", "matched_required"),
                  ("Missing required skills", "missing_required"), ("Skills", "skills"),
                  ("Needs review", "needs_review"), ("Emailed", "emailed"), ("CV file", "file")]


def _cell(value) -> str | float | int:
    if isinstance(value, list):
        value = ", ".join(map(str, value))
    elif isinstance(value, dict):
        value = f"{value.get('decision', '').lower()} {value.get('at', '')}".strip()
    elif isinstance(value, bool):
        value = "yes" if value else ""
    elif value is None:
        value = ""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        value = "'" + value      # stop spreadsheets running it as a formula
    return value


@app.post("/api/export")
def export(payload: dict, request: Request):
    """Download the given candidates as CSV or Excel. payload: {ids, format: csv|xlsx}."""
    fmt = str(payload.get("format", "csv"))
    if fmt not in ("csv", "xlsx"):
        raise HTTPException(400, "format must be csv or xlsx")
    wanted = list(payload.get("ids") or [])
    by_id = {r["id"]: r for r in _with_notices(state.last_results)}
    rows = [by_id[i] for i in wanted if i in by_id]
    if not rows:
        raise HTTPException(400, "no candidates to export")
    for r in rows:
        r["stage"] = stages.STAGES.get(r.get("stage", "screening"), r.get("stage"))
    table = [[h for h, _ in EXPORT_COLUMNS]] + [[_cell(r.get(k)) for _, k in EXPORT_COLUMNS]
                                                for r in rows]
    stamp = time.strftime("%Y%m%d-%H%M")
    audit.record(output_root(), current_user(request), "export", f"{len(rows)} candidate(s)",
                 f"exported {len(rows)} candidate(s) as {fmt.upper()}")
    if fmt == "csv":
        buf = io.StringIO()
        csv.writer(buf).writerows(table)
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="candidates-{stamp}.csv"'})
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Candidates"
    for line in table:
        ws.append(line)
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for col, width in zip("ABCDEFGHIJKLMN", (24, 30, 16, 36, 8, 12, 12, 10, 40, 40, 60, 12, 22, 30)):
        ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="candidates-{stamp}.xlsx"'})


# ------------------------------------------------------- activity and undo
@app.get("/api/audit")
def audit_log(limit: int = 300) -> dict:
    return {"entries": audit.entries(output_root(), limit=min(max(limit, 1), 2000))}


@app.post("/api/audit/{entry_id}/undo")
def audit_undo(entry_id: str, request: Request) -> dict:
    from roles import save_role

    root = output_root()
    entry = audit.get(root, entry_id)
    if not entry or not entry.get("undo"):
        raise HTTPException(400, "this can't be undone (or was already undone)")
    u = entry["undo"]
    user = current_user(request)
    try:
        if u["type"] == "stage":
            stages.set_stage(root, u["key"], u["stage"], user, u.get("file", ""))
        elif u["type"] == "role":
            _apply_role(u["file"], u.get("prev"))
            if config_flag("auto_analyze", True):
                trigger_background_analysis(reason=f"undo role change for {u['file']}")
        elif u["type"] == "rubric":
            save_role(u["slug"], u["prev"], replace=True)
        elif u["type"] == "config":
            cfg = load_config()
            cfg.update(u["prev"])
            save_config(cfg)
        elif u["type"] == "restore":
            dest = retention.from_trash(root, u["trashed"], input_dir())
            if config_flag("auto_analyze", True):
                trigger_background_analysis(reason=f"restored {dest.name}")
        else:
            raise HTTPException(400, f"unknown undo type {u['type']}")
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        raise HTTPException(409, str(exc))
    audit.mark_undone(root, entry, user)
    log.info("%s undid: %s", user, entry["summary"])
    return {"status": "undone", "summary": entry["summary"]}


# ----------------------------------------------------------------- alerts
@app.get("/api/alerts")
def alerts_list() -> dict:
    return {"alerts": alerts.list_alerts(output_root())}


@app.post("/api/alerts/{alert_id}/dismiss")
def alerts_dismiss(alert_id: str, request: Request) -> dict:
    if not alerts.dismiss(output_root(), alert_id, current_user(request)):
        raise HTTPException(404, "no such open alert")
    return {"status": "dismissed"}


@app.post("/api/alerts/check-bounces")
def alerts_check_bounces() -> dict:
    """Look in the HR mailbox for emails to candidates that bounced."""
    from email_bridge import check_bounces, email_ready
    from screening_agent import _load_notices

    ok, why = email_ready()
    if not ok:
        raise HTTPException(400, why)
    root = output_root()
    sent_to = {k.split(":", 1)[1] for k in _load_notices(root) if k.startswith("email:")}
    try:
        found = check_bounces(sent_to) if sent_to else []
    except Exception as exc:  # noqa: BLE001
        alerts.raise_alert(root, "bounce", f"Couldn't check the HR mailbox for bounced emails: {exc}",
                           key="bounce-check", level="warn")
        raise HTTPException(502, f"couldn't check the mailbox: {exc}")
    alerts.clear(root, "bounce-check")
    for b in found:
        alerts.raise_alert(root, "bounce", f"An email to {b['to']} bounced: {b['reason']}",
                           key=f"bounce:{b['message_id']}", once=True)
    return {"bounces": len(found)}


# -------------------------------------------------------------- retention
@app.get("/api/retention")
def retention_status() -> dict:
    cfg = load_config()
    return {**retention.settings(cfg),
            "due": retention.due(cfg, input_dir(cfg), output_root(), state.last_results)}


@app.post("/api/retention/delete")
def retention_delete(payload: dict, request: Request) -> dict:
    """Permanently delete CVs that are due. payload: {files, confirm: "DELETE"}."""
    if payload.get("confirm") != "DELETE":
        raise HTTPException(400, 'type DELETE to confirm; this can\'t be undone')
    return _purge([str(f) for f in payload.get("files") or []], current_user(request))


def _purge(files: list[str], user: str) -> dict:
    cfg = load_config()
    root = output_root()
    due = {d["file"] for d in retention.due(cfg, input_dir(cfg), root, state.last_results)}
    files = [f for f in files if f in due]
    if not files:
        raise HTTPException(400, "none of these CVs are due for deletion")
    if _analysis_state.get("running"):
        raise HTTPException(409, "a screening run is in progress; try again when it finishes")
    out = retention.delete_cvs(input_dir(cfg), root, state.last_results, files)
    _publish_results([])
    audit.record(root, user, "retention_delete", f"{len(files)} CV(s)",
                 f"permanently deleted {len(files)} CV(s) older than "
                 f"{retention.settings(cfg)['delete_after_days']} days")
    return out


def _daily_housekeeping() -> None:
    """Empty old trash; delete expired CVs if retention.auto_delete is on."""
    while True:
        try:
            cfg = load_config()
            rs = retention.settings(cfg)
            retention.empty_trash(output_root(), rs["trash_days"])
            if rs["auto_delete"] and rs["delete_after_days"] > 0:
                due = retention.due(cfg, input_dir(cfg), output_root(), state.last_results)
                if due:
                    out = _purge([d["file"] for d in due], "system (auto delete)")
                    log.info("auto delete: %d CV(s) removed", len(out["deleted"]))
        except HTTPException:
            pass
        except Exception as exc:  # noqa: BLE001 — never kill the thread
            alerts.raise_alert(output_root(), "retention", f"Automatic data deletion failed: {exc}",
                               key="retention")
        time.sleep(24 * 3600)


@app.post("/api/analyze")
def run_analysis() -> dict:
    started = time.time()
    from screening_agent import run_agent

    cfg = load_config()
    paths = resolve_paths(cfg)
    if not _analysis_lock.acquire(blocking=False):
        raise HTTPException(409, "an analysis is already running")
    try:
        if _analysis_state["running"]:
            raise HTTPException(409, "an analysis is already running")
        _analysis_state["running"] = True
    finally:
        _analysis_lock.release()
    try:
        summary = run_agent(cfg, paths)
    except RuntimeError as exc:          # e.g. roles.yaml unreadable
        raise HTTPException(500, str(exc))
    finally:
        with _analysis_lock:
            _analysis_state["running"] = False
    results = summary.get("results", [])
    _publish_results(results, summary.get("trajectory", {}))

    n_short = sum(1 for r in results if r["decision"] == "SHORTLIST")
    n_rej = sum(1 for r in results if r["decision"] == "REJECT")
    n_err = sum(1 for r in results if r["decision"] == "ERROR")
    n_hold = sum(1 for r in results if r["decision"] == "ON_HOLD")
    return {
        "processed": len(results),
        "shortlisted": n_short,
        "rejected": n_rej,
        "on_hold": n_hold,
        "errors": n_err,
        "llm_mode": summary.get("llm_mode", False),
        "duration_ms": round((time.time() - started) * 1000, 1),
        "results": _with_notices(state.last_results),
    }


@app.get("/api/trajectory")
def trajectory() -> dict:
    """The agent's audit trail: steps, retries, strategy changes."""
    if not getattr(state, "trajectory", None):
        raise HTTPException(404, "no run yet — call /api/analyze first")
    return state.trajectory


@app.get("/api/results")
def results() -> dict:
    return {"ran_at": state.last_run_at, "results": _with_notices(state.last_results)}


@app.get("/api/candidates/{cid}")
def candidate_detail(cid: str) -> dict:
    if cid not in state.evaluations:
        raise HTTPException(404, "candidate not found (run /api/analyze first)")
    return state.evaluations[cid]


@app.get("/api/report")
def report() -> dict:
    cfg = load_config()
    path = resolve_paths(cfg)["report_file"]
    if not path.is_file():
        raise HTTPException(404, "no report yet — run /api/analyze first")
    return {"markdown": path.read_text(encoding="utf-8")}


@app.get("/api/report/visual")
def visual_report() -> FileResponse:
    """Self-contained HTML report with embedded charts."""
    path = output_root() / "report" / "report.html"
    if not path.is_file():
        raise HTTPException(404, "no visual report yet — run /api/analyze first")
    return FileResponse(path, media_type="text/html")


@app.get("/api/download/{file_path:path}")
def download(file_path: str) -> FileResponse:
    root = output_root().resolve()
    target = (root / file_path).resolve()
    allowed = [(root / sub).resolve() for sub in ("shortlist", "rejected", "report")]
    if not any(a in target.parents for a in allowed):
        raise HTTPException(403, "only files in shortlist/, rejected/ and report/ can be downloaded")
    if not target.is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(target, filename=target.name)


_load_saved_results()

# ------------------------------------------------------------- dashboard
if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="dashboard")
else:  # pragma: no cover
    @app.get("/")
    def fallback_index() -> JSONResponse:
        return JSONResponse({"error": "web/ dashboard not found"}, status_code=500)


if __name__ == "__main__":
    import uvicorn

    ap = argparse.ArgumentParser(description="Resume Analysis Agent server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-login", action="store_true",
                    help="skip sign-in (only allowed with --host 127.0.0.1)")
    args = ap.parse_args()
    if args.no_login:
        if args.host not in ("127.0.0.1", "localhost"):
            sys.exit("--no-login is only allowed when the server listens on 127.0.0.1")
        LOGIN["required"] = False
        log.warning("sign-in is OFF: anyone using this computer can open the dashboard")
    elif not users().exists():
        sys.exit("No dashboard users yet. Add one first:\n"
                 "    .venv/bin/python agent.py user add you@yourcompany.com\n"
                 "(or run with --no-login on this computer only)")
    threading.Thread(target=_daily_housekeeping, name="housekeeping", daemon=True).start()
    threading.Thread(target=_reply_watch, name="reply-watch", daemon=True).start()
    threading.Thread(target=_digest_loop, name="daily-digest", daemon=True).start()
    log.info("dashboard: http://%s:%d  |  docs: http://%s:%d/docs", args.host, args.port, args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
