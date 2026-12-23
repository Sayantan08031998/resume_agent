"""Activity log: who did what and when, and what can be undone.

Append-only JSON lines in output/.audit_log.jsonl. An undo is itself a new
entry ({"action": "undo", "of": <id>}), so the log is never rewritten except
when old CVs are deleted for data retention (their names are redacted).
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

AUDIT_NAME = ".audit_log.jsonl"
_lock = threading.Lock()


def _path(root: Path) -> Path:
    return Path(root) / AUDIT_NAME


def record(root: Path, user: str, action: str, target: str, summary: str,
           undo: Optional[dict] = None, of: str = "") -> dict:
    """Add an entry. `undo` holds what is needed to reverse it (None = can't be undone)."""
    entry = {"id": time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3),
             "at": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user or "system",
             "action": action, "target": target, "summary": summary}
    if undo is not None:
        entry["undo"] = undo
    if of:
        entry["of"] = of
    with _lock:
        _path(root).parent.mkdir(parents=True, exist_ok=True)
        with _path(root).open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _read(root: Path) -> list[dict]:
    try:
        lines = _path(root).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def entries(root: Path, limit: int = 300) -> list[dict]:
    """Newest first. Each entry says whether it can still be undone."""
    rows = _read(root)
    undone = {e["of"]: e for e in rows if e.get("action") == "undo"}
    out = []
    for e in reversed(rows):
        e = dict(e)
        if e["id"] in undone:
            u = undone[e["id"]]
            e["undone"] = {"at": u["at"], "user": u["user"]}
        e["can_undo"] = bool(e.get("undo")) and "undone" not in e
        e.pop("undo", None)
        out.append(e)
        if len(out) >= limit:
            break
    return out


def get(root: Path, entry_id: str) -> Optional[dict]:
    rows = _read(root)
    if any(e.get("action") == "undo" and e.get("of") == entry_id for e in rows):
        return None
    return next((e for e in rows if e.get("id") == entry_id), None)


def mark_undone(root: Path, entry: dict, user: str) -> dict:
    return record(root, user, "undo", entry["target"], f"undid: {entry['summary']}",
                  of=entry["id"])


def redact(root: Path, file_names: set[str], names: set[str]) -> int:
    """Replace deleted candidates' file names and names in the log. Returns entries changed."""
    if not file_names and not names:
        return 0
    words = sorted({w for w in file_names | names if w}, key=len, reverse=True)
    changed = 0
    with _lock:
        rows = _read(root)
        for e in rows:
            before = json.dumps(e, ensure_ascii=False)
            text = before
            for w in words:
                text = text.replace(json.dumps(w, ensure_ascii=False)[1:-1], "[deleted CV]")
            if text != before:
                e.clear()
                e.update(json.loads(text))
                e.pop("undo", None)
                changed += 1
        if changed:
            _path(root).write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in rows),
                                   encoding="utf-8")
    return changed
