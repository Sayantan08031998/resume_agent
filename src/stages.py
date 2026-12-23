"""Where each candidate is in hiring after screening.

Stored in output/.stages.json, keyed like the email ledger (email address, or
name when the CV has none), so a re-uploaded CV keeps its stage.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Optional

STAGES_NAME = ".stages.json"
STAGES = {
    "screening": "Screening",
    "interview": "Interview",
    "offer": "Offer",
    "hired": "Hired",
    "rejected": "Rejected",
    "withdrawn": "Withdrawn",
}
ACTIVE = {"interview", "offer", "hired"}   # never deleted for data retention
_lock = threading.Lock()


def candidate_key(candidate: dict) -> str:
    email = (candidate.get("email") or "").strip().lower()
    if email:
        return f"email:{email}"
    name = (candidate.get("name") or "").strip().lower()
    return f"name:{name}" if name and name != "unknown" else ""


def _load(root: Path) -> dict:
    try:
        data = json.loads((Path(root) / STAGES_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save(root: Path, data: dict) -> None:
    Path(root).mkdir(parents=True, exist_ok=True)
    (Path(root) / STAGES_NAME).write_text(json.dumps(data, indent=1), encoding="utf-8")


def all_stages(root: Path) -> dict:
    return _load(root)


def get_stage(root: Path, key: str) -> str:
    return _load(root).get(key, {}).get("stage", "screening") if key else "screening"


def set_stage(root: Path, key: str, stage: str, user: str,
              file_name: str = "") -> Optional[str]:
    """Set a stage; returns the previous one."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage '{stage}'; use one of: {', '.join(STAGES)}")
    if not key:
        raise ValueError("this CV has no email or name to track it by")
    with _lock:
        data = _load(root)
        prev = data.get(key, {}).get("stage", "screening")
        data[key] = {"stage": stage, "file": file_name or data.get(key, {}).get("file", ""),
                     "by": user, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _save(root, data)
    return prev


def forget(root: Path, keys: set[str]) -> None:
    with _lock:
        data = _load(root)
        if any(k in data for k in keys):
            for k in keys:
                data.pop(k, None)
            _save(root, data)
