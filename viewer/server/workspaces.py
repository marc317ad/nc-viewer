"""Named workspaces: the viewer's state (layout, files, bands, composites,
stretches, views, toggles) saved as one JSON file per name, so a session can
be reopened as it was left.

The server only stores and lists them. What a workspace holds is the
browser's business (``serializeWorkspace`` / ``parseWorkspace`` in
``static/state.js``); here it is any JSON object up to ``MAX_BYTES``.
Files are written atomically (temp file + replace) as UTF-8 with LF.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import List, Optional

#: Upper bound for one saved workspace (a four-pane workspace is ~3 KB).
MAX_BYTES = 256 * 1024

# Letters, digits, space and a few safe punctuation marks: the name is the file
# name, so no path separators, no leading dot, nothing Windows refuses.
_NAME_RE = re.compile(r"^[\w][\w .,()+\-]{0,79}$", re.UNICODE)
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def clean_name(name: str) -> str:
    """The stored form of a workspace name; ValueError when it cannot be a file name."""
    n = (name or "").strip()
    if n.endswith("."):
        raise ValueError("a workspace name cannot end with a dot")
    if not _NAME_RE.match(n) or n.lower() in _RESERVED:
        raise ValueError(
            "workspace name: 1-80 characters, letters, digits, space and . , ( ) + - _ ; "
            "it must start with a letter, digit or _"
        )
    return n


class WorkspaceStore:
    """One ``<name>.json`` per workspace in ``directory`` (created on the first save)."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def _path(self, name: str) -> Path:
        return self.directory / f"{clean_name(name)}.json"

    def list(self) -> List[dict]:
        """Saved workspaces, newest first: name, saved_at and a short summary."""
        out = []
        if not self.directory.is_dir():
            return out
        for p in self.directory.glob("*.json"):
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # half-written or hand-broken file: not listed
            if not isinstance(doc, dict) or not isinstance(doc.get("workspace"), dict):
                continue
            out.append(self._summary(doc, p.stem))
        out.sort(key=lambda d: d.get("saved_at") or 0, reverse=True)
        return out

    @staticmethod
    def _summary(doc: dict, stem: str) -> dict:
        ws = doc["workspace"]
        panes = [p for p in ws.get("panes", []) if isinstance(p, dict) and p.get("fileId")]
        return {
            "name": doc.get("name") or stem,
            "saved_at": doc.get("saved_at"),
            "layout": ws.get("layout"),
            "files": [p.get("name") or p.get("path") or p.get("fileId") for p in panes],
        }

    def get(self, name: str) -> Optional[dict]:
        p = self._path(name)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def put(self, name: str, workspace: dict) -> dict:
        if not isinstance(workspace, dict):
            raise ValueError("workspace must be a JSON object")
        n = clean_name(name)
        doc = {"name": n, "saved_at": time.time(), "workspace": workspace}
        text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
        if len(text.encode("utf-8")) > MAX_BYTES:
            raise ValueError(f"workspace is larger than {MAX_BYTES // 1024} KB")
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".ws-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.replace(tmp, self._path(n))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return self._summary(doc, n)

    def delete(self, name: str) -> bool:
        p = self._path(name)
        if not p.is_file():
            return False
        p.unlink()
        return True
