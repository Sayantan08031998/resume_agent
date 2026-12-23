"""Problems HR should see on the dashboard, not only in the logs.

Stored in output/.alerts.json. The same problem (same key) is counted, not
repeated, until someone dismisses it.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

ALERTS_NAME = ".alerts.json"
MAX_KEPT = 200
_lock = threading.Lock()
log = logging.getLogger("resume-agent.alerts")


def _load(root: Path) -> list[dict]:
    try:
        data = json.loads((Path(root) / ALERTS_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(root: Path, alerts: list[dict]) -> None:
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
        (Path(root) / ALERTS_NAME).write_text(json.dumps(alerts[-MAX_KEPT:], indent=1),
                                              encoding="utf-8")
    except OSError as exc:
        log.warning("could not save alerts: %s", exc)


def raise_alert(root: Path, source: str, message: str, key: Optional[str] = None,
                level: str = "error", once: bool = False) -> None:
    """source: inbox | llm | email | bounce | retention. Never raises.

    once=True: never raise this key again, even after it was dismissed
    (used for bounces, which are found again on every check).
    """
    try:
        key = key or f"{source}:{message[:80]}"
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with _lock:
            alerts = _load(root)
            if once and any(a["key"] == key for a in alerts):
                return
            for a in alerts:
                if a["key"] == key and not a.get("dismissed"):
                    a.update(message=message, last_at=now, count=a.get("count", 1) + 1)
                    break
            else:
                alerts.append({"id": secrets.token_hex(4), "key": key, "source": source,
                               "level": level, "message": message, "first_at": now,
                               "last_at": now, "count": 1})
            _save(root, alerts)
    except Exception as exc:  # noqa: BLE001 — alerting must never break a run
        log.warning("could not record alert: %s", exc)


def list_alerts(root: Path, include_dismissed: bool = False) -> list[dict]:
    alerts = _load(root)
    if not include_dismissed:
        alerts = [a for a in alerts if not a.get("dismissed")]
    return sorted(alerts, key=lambda a: a["last_at"], reverse=True)


def dismiss(root: Path, alert_id: str, user: str) -> bool:
    with _lock:
        alerts = _load(root)
        for a in alerts:
            if a["id"] == alert_id and not a.get("dismissed"):
                a["dismissed"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user}
                _save(root, alerts)
                return True
    return False


def clear(root: Path, key: str) -> None:
    """The problem behind `key` is gone: dismiss its open alert."""
    try:
        with _lock:
            alerts = _load(root)
            changed = False
            for a in alerts:
                if a["key"] == key and not a.get("dismissed"):
                    a["dismissed"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                      "user": "system (fixed itself)"}
                    changed = True
            if changed:
                _save(root, alerts)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not clear alert: %s", exc)
