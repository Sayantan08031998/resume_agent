"""The daily digest email to HR.

What needs attention, in one email each morning:
  - CVs that arrived in the last day, and how they were screened
  - candidates asked which role they want, still waiting for a reply
  - CVs on hold that need HR to pick a role
  - shortlisted candidates nobody has emailed yet
  - candidates at Interview or Offer for longer than `stale_days`
  - problems the dashboard is showing (alerts)

Settings (config.yaml):
    digest:
      enabled: true
      hour: 9            # sent once a day, at or after this hour (server's local time)
      stale_days: 7      # "at a stage too long" after this many days
      to: ''             # empty = email_config.json's hr_outbox.to
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

import alerts
import stages
from role_askback import PendingRoles

STATE_NAME = ".digest.json"
DAY = 86400


def settings(cfg: dict) -> dict:
    d = (cfg or {}).get("digest") or {}

    def num(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(d.get(key, default))))
        except (TypeError, ValueError):
            return default
    return {"enabled": bool(d.get("enabled", True)), "hour": num("hour", 9, 0, 23),
            "stale_days": num("stale_days", 7, 1, 365), "to": str(d.get("to") or "").strip()}


def _ts(text: str) -> float:
    try:
        return time.mktime(time.strptime(text or "", "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


def _days(ts: float, now: float) -> int:
    return int((now - ts) // DAY) if ts else 0


def build(cfg: dict, root: Path, input_dir: Path, rows: list[dict],
          public_url: str = "", now: Optional[float] = None) -> dict:
    """The digest's sections and the email text. Nothing is sent here."""
    now = now or time.time()
    st = settings(cfg)
    root, input_dir = Path(root), Path(input_dir)

    new = []
    for r in rows:
        f = input_dir / r.get("file", "")
        try:
            arrived = f.stat().st_mtime
        except OSError:
            continue
        if arrived >= now - DAY:
            new.append({"name": r.get("name") or r.get("file"), "file": r.get("file"),
                        "decision": r.get("decision"), "role": r.get("target_role") or "",
                        "score": r.get("adjusted_score")})

    by_file = {r.get("file"): r for r in rows}
    waiting = []
    for p in PendingRoles(root).all_pending().values():
        row = by_file.get(p.get("file"))
        if p.get("sent") and row and row.get("decision") == "ON_HOLD" \
                and row.get("hold_kind") == "ask_sent":
            waiting.append({"name": row.get("name") or p["file"], "email": p.get("email", ""),
                            "asked_at": p.get("asked_at", ""),
                            "days": _days(_ts(p.get("asked_at")), now)})
    waiting.sort(key=lambda x: -x["days"])

    need_role = [{"name": r.get("name") or r.get("file"), "file": r.get("file")}
                 for r in rows if r.get("decision") == "ON_HOLD" and r.get("hold_kind") == "needs_role"]

    from screening_agent import _load_notices, notice_for_cv
    notices = _load_notices(root)
    all_st = stages.all_stages(root)
    not_emailed = []
    for r in rows:
        if r.get("decision") != "SHORTLIST":
            continue
        key = stages.candidate_key(r)
        this, _ = notice_for_cv(notices, key, r.get("file", ""))
        stage = all_st.get(key, {}).get("stage", "screening") if key else "screening"
        if not this and stage == "screening":
            not_emailed.append({"name": r.get("name") or r.get("file"),
                                "role": r.get("target_role") or "", "score": r.get("adjusted_score")})

    names = {stages.candidate_key(r): r.get("name") for r in rows}
    stuck = []
    for key, s in all_st.items():
        if s.get("stage") in ("interview", "offer"):
            days = _days(_ts(s.get("at")), now)
            if days >= st["stale_days"]:
                stuck.append({"name": names.get(key) or key.split(":", 1)[-1],
                              "stage": stages.STAGES[s["stage"]], "days": days})
    stuck.sort(key=lambda x: -x["days"])

    problems = [a["message"] for a in alerts.list_alerts(root)]

    sections = {"new": new, "waiting": waiting, "need_role": need_role,
                "not_emailed": not_emailed, "stuck": stuck, "alerts": problems}
    empty = not any(sections.values())
    return {"sections": sections, "empty": empty,
            **_text(sections, st, public_url, now)}


def _text(s: dict, st: dict, public_url: str, now: float) -> dict:
    day = time.strftime("%a %d %b %Y", time.localtime(now))
    out = [f"Hiring digest for {day}", ""]

    def block(title, items, line):
        if items:
            out.append(f"{title} ({len(items)})")
            out.extend("  - " + line(x) for x in items[:25])
            if len(items) > 25:
                out.append(f"  … and {len(items) - 25} more")
            out.append("")

    def scored(x):
        d = {"SHORTLIST": "shortlisted", "REJECT": "rejected", "ON_HOLD": "on hold",
             "ERROR": "could not be read"}.get(x["decision"], x["decision"] or "")
        role = f" for {x['role']}" if x.get("role") else ""
        score = f" ({x['score']})" if x.get("score") is not None else ""
        return f"{x['name']}: {d}{role}{score}"

    block("New CVs in the last day", s["new"], scored)
    block("Shortlisted, not emailed yet", s["not_emailed"],
          lambda x: f"{x['name']}, {x['role']}" + (f" ({x['score']})" if x.get("score") is not None else ""))
    block("Waiting for a reply to \"which role?\"", s["waiting"],
          lambda x: f"{x['name']}: asked {x['days']} day(s) ago")
    block("On hold: pick a role", s["need_role"], lambda x: x["name"])
    block(f"At a stage for {st['stale_days']}+ days", s["stuck"],
          lambda x: f"{x['name']}: {x['stage']} for {x['days']} days")
    block("Problems the dashboard is showing", s["alerts"], lambda x: x)
    if len(out) == 2:
        out.append("Nothing needs attention today.")
        out.append("")
    if public_url:
        out.append(f"Open the dashboard: {public_url}/")
    out.append("(You get this email once a day. Turn it off in the dashboard's Settings tab.)")

    counts = [f"{len(s['new'])} new"]
    if s["waiting"] or s["need_role"]:
        counts.append(f"{len(s['waiting']) + len(s['need_role'])} without a role")
    if s["stuck"]:
        counts.append(f"{len(s['stuck'])} waiting at a stage")
    return {"subject": "Hiring digest: " + ", ".join(counts), "body": "\n".join(out) + "\n"}


# ---------------------------------------------------------------- schedule
def last_sent(root: Path) -> str:
    try:
        return json.loads((Path(root) / STATE_NAME).read_text(encoding="utf-8")).get("date", "")
    except (OSError, json.JSONDecodeError, AttributeError):
        return ""


def mark_sent(root: Path, to: str, by: str) -> None:
    (Path(root) / STATE_NAME).write_text(json.dumps({
        "date": time.strftime("%Y-%m-%d"), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "to": to, "by": by}), encoding="utf-8")


def due(cfg: dict, root: Path, now: Optional[float] = None) -> bool:
    st = settings(cfg)
    lt = time.localtime(now or time.time())
    return st["enabled"] and lt.tm_hour >= st["hour"] and last_sent(root) != time.strftime("%Y-%m-%d", lt)
