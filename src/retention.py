"""Delete old CVs and everything kept about them (data retention).

India's DPDP Act expects personal data to be deleted once its purpose is
served. A CV is due for deletion when it arrived more than
retention.delete_after_days ago and the candidate is not in an active stage
(interview, offer, hired). Deleted CVs are gone for good; they do not go to
the trash.

Deleting a CV from the dashboard moves it to output/.trash/ so it can be
undone; the trash is emptied after retention.trash_days.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path

import audit
import stages
from dedup import DuplicateRegistry
from parser import SUPPORTED_EXTENSIONS, clean_filename

log = logging.getLogger("resume-agent.retention")
TRASH_DIR = ".trash"

# JSON files keyed by CV file name
_BY_FILE = (".role_assignments.json", ".held_cvs.json", ".duplicates.json")


def settings(cfg: dict) -> dict:
    r = cfg.get("retention", {}) or {}
    return {"delete_after_days": int(r.get("delete_after_days", 180) or 0),
            "auto_delete": bool(r.get("auto_delete", False)),
            "trash_days": int(r.get("trash_days", 30) or 30)}


def routed_copies(root: Path, file_name: str) -> list[Path]:
    """PASS_/FAIL_ copies of a CV and their scorecards in shortlist/ and rejected/."""
    stem = Path(clean_filename(file_name)).stem
    out = []
    for sub in ("shortlist", "rejected"):
        folder = Path(root) / sub
        if folder.is_dir():
            for f in folder.iterdir():
                # routed copies are named PASS_092.6_<file> / FAIL_044.5_<file>
                if f.is_file() and f.name.split("_", 2)[-1].rsplit(".", 1)[0].replace(
                        ".scorecard", "") == stem:
                    out.append(f)
    return out


def due(cfg: dict, input_dir: Path, root: Path, rows: list[dict]) -> list[dict]:
    """CVs that are due for deletion, oldest first."""
    days = settings(cfg)["delete_after_days"]
    if days <= 0 or not Path(input_dir).is_dir():
        return []
    cutoff = time.time() - days * 86400
    by_file = {r.get("file"): r for r in rows}
    all_st = stages.all_stages(root)
    out = []
    for f in Path(input_dir).iterdir():
        if not f.is_file() or f.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        received = f.stat().st_mtime
        if received > cutoff:
            continue
        row = by_file.get(f.name, {})
        stage = all_st.get(stages.candidate_key(row), {}).get("stage", "screening")
        if stage in stages.ACTIVE:
            continue
        out.append({"file": f.name, "name": row.get("name", ""), "stage": stage,
                    "received": time.strftime("%Y-%m-%d", time.localtime(received)),
                    "age_days": int((time.time() - received) // 86400)})
    return sorted(out, key=lambda x: -x["age_days"])


def _drop_keys(path: Path, keep) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    new = {k: v for k, v in data.items() if keep(k, v)}
    if len(new) != len(data):
        path.write_text(json.dumps(new, indent=1), encoding="utf-8")


def delete_cvs(input_dir: Path, root: Path, rows: list[dict], files: list[str]) -> dict:
    """Permanently delete these CVs and every record kept about them."""
    root = Path(root)
    by_file = {r.get("file"): r for r in rows}
    files = [Path(f).name for f in files]
    keys = {stages.candidate_key(by_file.get(f, {})) for f in files} - {""}
    names = {by_file.get(f, {}).get("name", "") for f in files} - {"", "Unknown"}
    removed = []
    registry = DuplicateRegistry(root)
    for name in files:
        src = Path(input_dir) / name
        if src.is_file():
            src.unlink()
            removed.append(f"input/{name}")
        for f in routed_copies(root, name):
            f.unlink()
            removed.append(f"{f.parent.name}/{f.name}")
        draft = root / "drafts" / f"ask_role_{Path(name).stem}.txt"
        if draft.is_file():
            draft.unlink()
            removed.append(f"drafts/{draft.name}")
        registry.forget_file(name)
    gone = set(files)
    for fname in _BY_FILE:
        _drop_keys(root / fname, lambda k, v: k not in gone)
    _drop_keys(root / ".pending_roles.json",
               lambda k, v: not (isinstance(v, dict) and v.get("file") in gone))
    _drop_keys(root / ".notified_candidates.json", lambda k, v: k not in keys)
    stages.forget(root, keys)
    redacted = audit.redact(root, gone, names)
    log.info("retention: deleted %d CV(s), %d file(s), redacted %d log entries",
             len(files), len(removed), redacted)
    return {"deleted": files, "removed_files": removed, "redacted_log_entries": redacted}


def to_trash(root: Path, src: Path) -> str:
    """Move a CV to output/.trash/; returns its name there.

    The name keeps the CV's arrival time so a restored CV keeps its age;
    the trash copy itself is dated now, so emptying the trash counts from today.
    """
    trash = Path(root) / TRASH_DIR
    trash.mkdir(parents=True, exist_ok=True)
    received = int(src.stat().st_mtime)
    dest = trash / f"{time.strftime('%Y%m%d%H%M%S')}_{received}_{src.name}"
    shutil.move(str(src), dest)
    os.utime(dest, None)
    return dest.name


def from_trash(root: Path, trashed: str, input_dir: Path) -> Path:
    src = Path(root) / TRASH_DIR / Path(trashed).name
    if not src.is_file():
        raise FileNotFoundError("the CV is no longer in the trash")
    _, received, original = src.name.split("_", 2)
    dest = Path(input_dir) / original
    if dest.exists():
        raise FileExistsError(f"a CV named {dest.name} is already in input/")
    shutil.move(str(src), dest)
    os.utime(dest, (int(received), int(received)))
    return dest


def empty_trash(root: Path, trash_days: int) -> int:
    trash = Path(root) / TRASH_DIR
    if not trash.is_dir():
        return 0
    cutoff = time.time() - trash_days * 86400
    n = 0
    for f in trash.iterdir():
        if f.is_file() and f.stat().st_mtime < cutoff:
            f.unlink()
            n += 1
    return n
