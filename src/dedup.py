"""Duplicate detection for resumes.

Two layers:
  1. CONTENT hash (sha256 of extracted text) — catches the same resume
     re-sent under a different filename or arriving via a different channel
     (email vs UI upload vs dropped file).
  2. IDENTITY match (name + email from the parsed profile) — catches a
     candidate submitting an updated/edited version of their CV. The newer
     file wins; the older one is superseded, not deleted.

Registry lives in .cv_registry.json next to the output root.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("resume-agent")

REGISTRY_NAME = ".cv_registry.json"


class DuplicateRegistry:
    def __init__(self, root: Path) -> None:
        self.path = root / REGISTRY_NAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict = {"by_hash": {}, "by_identity": {}}
        try:
            if self.path.is_file():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
                self._data.setdefault("by_hash", {})
                self._data.setdefault("by_identity", {})
        except (json.JSONDecodeError, OSError):
            log.warning("cv registry corrupt — starting fresh")
            self._data = {"by_hash": {}, "by_identity": {}}

    # ------------------------------------------------------------------ api
    def check(self, content_hash: str, name: str = "", email: str = "") -> dict:
        """Classify a resume as new / duplicate / superseded-update.

        Returns:
          {status: "new"}
          {status: "duplicate", of: <file>, reason: "identical content"}
          {status: "update", supersedes: <file>, reason: "same candidate, new version"}
        """
        entry = self._data["by_hash"].get(content_hash)
        if entry:
            return {"status": "duplicate", "of": entry["file"],
                    "reason": f"identical content already processed as {entry['file']}"}

        identity = self._identity_key(name, email)
        if identity:
            prior = self._data["by_identity"].get(identity)
            if prior and prior.get("hash") != content_hash:
                return {"status": "update", "supersedes": prior["file"],
                        "reason": f"same candidate ({identity}) with changed content"}

        return {"status": "new"}

    def register(self, content_hash: str, file_name: str, name: str = "",
                 email: str = "", decision: str = "",
                 score: Optional[float] = None,
                 target_role: str = "") -> None:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._data["by_hash"][content_hash] = {
            "file": file_name, "registered": now, "decision": decision,
            "score": score, "target_role": target_role,
        }
        identity = self._identity_key(name, email)
        if identity:
            self._data["by_identity"][identity] = {
                "hash": content_hash, "file": file_name, "registered": now,
            }
        self._save()

    def forget_file(self, file_name: str) -> None:
        """Drop registry entries pointing at a removed file (self-healing)."""
        changed = False
        for key, entry in list(self._data["by_hash"].items()):
            if entry.get("file") == file_name:
                del self._data["by_hash"][key]
                changed = True
        for key, entry in list(self._data["by_identity"].items()):
            if entry.get("file") == file_name:
                del self._data["by_identity"][key]
                changed = True
        if changed:
            self._save()

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _identity_key(name: str, email: str) -> Optional[str]:
        email = (email or "").strip().lower()
        if email:
            return f"email:{email}"
        name = (name or "").strip().lower()
        if name and name != "unknown":
            return f"name:{name}"
        return None

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
        except OSError as exc:
            log.warning("could not save cv registry: %s", exc)


def content_hash_of(text: str) -> str:
    import hashlib

    normalized = " ".join(text.split()).lower()   # whitespace-insensitive
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:40]
