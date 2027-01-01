"""Append-only audit / event log.

AI agents are long-running and stateless between calls: the event log is the
shared narrative.  Every tool call is recorded with a compact summary, and
exec sessions append their stdout/stderr artefacts so the next call can inspect
what happened without re-running anything.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .db import Database
from .util import clip, jsonable, now_iso


class EventLog:
    def __init__(self, db: Database) -> None:
        self.db = db

    def emit(
        self,
        kind: str,
        *,
        tool: Optional[str] = None,
        sandbox_id: Optional[str] = None,
        summary: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO events(ts, kind, tool, sandbox_id, summary, data) VALUES(?,?,?,?,?,?)",
            (now_iso(), kind, tool, sandbox_id, clip(summary or "", 300), json.dumps(jsonable(data or {}), ensure_ascii=False)),
        )
        return int(cur.lastrowid or 0)

    def tail(self, *, limit: int = 30, kind: Optional[str] = None, sandbox_id: Optional[str] = None, since_id: int = 0) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        sql = "SELECT * FROM events WHERE id > ?"
        params: List[Any] = [int(since_id)]
        if kind:
            if kind.endswith(".") or "%" in kind:
                sql += " AND kind LIKE ?"
                params.append(kind if "%" in kind else kind + "%")
            else:
                sql += " AND kind = ?"
                params.append(kind)
        if sandbox_id:
            sql += " AND sandbox_id = ?"
            params.append(sandbox_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self.db.query(sql, params)
        out = []
        for r in reversed(rows):
            try:
                data = json.loads(r["data"])
            except Exception:
                data = {}
            out.append(
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "kind": r["kind"],
                    "tool": r["tool"],
                    "sandbox_id": r["sandbox_id"],
                    "summary": r["summary"],
                    "data": data,
                }
            )
        return out
