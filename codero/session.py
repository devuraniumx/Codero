"""Session persistence — plain JSON files, no database, no bloat."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import sessions_dir as _sessions_dir


def new_session_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def save_session(cfg, history: list[dict], meta: dict | None = None) -> Path:
    directory = _sessions_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    session_id = (meta or {}).get("id") or new_session_id()
    payload = {
        "id": session_id,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "meta": meta or {},
        "history": history,
    }
    path = directory / f"{session_id}.json"
    path.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return path


def load_session(cfg, session_id: str) -> dict:
    directory = _sessions_dir(cfg)
    candidates = [directory / f"{session_id}.json"]
    candidates += sorted(directory.glob(f"{session_id}*.json"))
    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"no session matching {session_id!r}")


def delete_session(cfg, session_id: str) -> bool:
    """Delete a saved session (by exact id or unique prefix)."""
    directory = _sessions_dir(cfg)
    candidates = [directory / f"{session_id}.json"]
    candidates += sorted(directory.glob(f"{session_id}*.json"))
    for path in candidates:
        if path.is_file():
            try:
                path.unlink()
                return True
            except OSError:
                return False
    return False


def list_sessions(cfg) -> list[dict]:
    directory = _sessions_dir(cfg)
    if not directory.is_dir():
        return []
    sessions = []
    for path in sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            sessions.append({
                "id": data.get("id", path.stem),
                "saved_at": data.get("saved_at", ""),
                "messages": len(data.get("history", [])),
                "path": str(path),
            })
        except (OSError, json.JSONDecodeError):
            continue
    return sessions
