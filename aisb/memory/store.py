"""AI memory store on SQLite: dedupe, TTL, tags, hybrid FTS5 + vector recall,
token-budgeted context packs and JSONL import/export.

Why this shape
--------------
* **Cheap writes**: one row per memory, content-hash dedupe, WAL + NORMAL sync.
* **Chinese + code friendly search**: FTS5 ``trigram`` handles arbitrary
  substrings (CJK has no spaces); a hashing embedder adds fuzzy recall; RRF
  fuses both rankings.
* **Context-aware**: ``context()`` returns a ranked, budgeted block an agent
  can paste straight into a prompt, with stable ids for later ``forget``.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..core.errors import InvalidInput, NotFound
from ..core.util import clip, gen_id, normalize_tags, now_iso, token_estimate
from .embeddings import HashingEmbedder, cosine

KINDS = {"fact", "preference", "episodic", "procedure", "artifact", "note", "entity", "task"}


class MemoryStore:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.embedder = HashingEmbedder(int(ctx.cfg.get("memory.embedding_dim", 256)))

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def _row(r: Any) -> Dict[str, Any]:
        d = dict(r)
        d.pop("embedding", None)
        try:
            d["tags"] = json.loads(d.get("tags") or "[]")
        except Exception:
            d["tags"] = []
        try:
            d["meta"] = json.loads(d.get("meta") or "{}")
        except Exception:
            d["meta"] = {}
        return d

    def _embed(self, text: str, provided: Optional[Sequence[float]] = None) -> bytes:
        if provided is not None:
            return self.embedder.to_bytes([float(x) for x in provided])
        return self.embedder.to_bytes(self.embedder.embed(text))

    def _emit(self, kind: str, summary: str, data: Optional[Dict[str, Any]] = None) -> None:
        try:
            self.ctx.events.emit(kind, tool="memory", summary=summary, data=data or {})
        except Exception:
            pass

    # ---- write -----------------------------------------------------------
    def put(
        self,
        content: str,
        *,
        namespace: str = "default",
        key: Optional[str] = None,
        kind: str = "fact",
        tags: Any = None,
        importance: float = 0.5,
        ttl_seconds: Optional[float] = None,
        source: Optional[str] = None,
        summary: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        dedupe: bool = True,
        embedding: Optional[Sequence[float]] = None,
    ) -> Dict[str, Any]:
        content = (content or "").strip()
        if not content:
            raise InvalidInput("memory content must not be empty")
        namespace = (namespace or "default").strip() or "default"
        if kind not in KINDS:
            raise InvalidInput(f"unknown memory kind: {kind}", hint=f"Use one of: {', '.join(sorted(KINDS))}")
        tag_list = normalize_tags(tags)
        importance = max(0.0, min(1.0, float(importance)))
        now = time.time()
        expires_at = now + float(ttl_seconds) if ttl_seconds else None
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:32]
        summary_text = (summary or clip(content, 140)).strip()
        emb = self._embed(content + " " + " ".join(tag_list), embedding)
        tags_json = json.dumps(tag_list, ensure_ascii=False)
        meta_json = json.dumps(meta or {}, ensure_ascii=False, default=str)

        existing = None
        if key:
            existing = self.db.one("SELECT * FROM memories WHERE namespace=? AND key=?", (namespace, key))
        elif dedupe:
            existing = self.db.one(
                "SELECT * FROM memories WHERE namespace=? AND content_hash=? AND (expires_at IS NULL OR expires_at > ?) ORDER BY updated_at DESC LIMIT 1",
                (namespace, content_hash, now),
            )
        if existing:
            merged_tags = sorted(set(json.loads(existing["tags"] or "[]")) | set(tag_list))
            new_imp = max(float(existing["importance"]), importance)
            new_exp = max([x for x in (existing["expires_at"], expires_at) if x is not None], default=None)
            self.db.execute(
                """UPDATE memories SET content=?, summary=?, kind=?, tags=?, importance=?, source=?, content_hash=?, meta=?, updated_at=?, expires_at=?, embedding=? WHERE id=?""",
                (content, summary_text, kind, json.dumps(merged_tags, ensure_ascii=False), new_imp, source or existing["source"], content_hash, meta_json, now, new_exp, emb, existing["id"]),
            )
            action = "updated"
            mid = existing["id"]
        else:
            mid = gen_id("mem")
            self.db.execute(
                """INSERT INTO memories(id, namespace, key, kind, content, summary, tags, importance, source, content_hash, meta, created_at, updated_at, expires_at, access_count, last_accessed, embedding)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,NULL,?)""",
                (mid, namespace, key, kind, content, summary_text, tags_json, importance, source, content_hash, meta_json, now, now, expires_at, emb),
            )
            action = "created"
        row = self._row(self.db.one("SELECT * FROM memories WHERE id=?", (mid,)))
        row["action"] = action
        self._emit("memory." + action, f"{action} memory {mid} in {namespace}: {clip(content, 80)}", {"id": mid, "namespace": namespace, "key": key})
        return row

    # ---- read ------------------------------------------------------------
    def get(self, id: Optional[str] = None, *, namespace: str = "default", key: Optional[str] = None, touch: bool = True) -> Dict[str, Any]:
        if id:
            row = self.db.one("SELECT * FROM memories WHERE id=?", (id,))
        elif key:
            row = self.db.one("SELECT * FROM memories WHERE namespace=? AND key=?", (namespace, key))
        else:
            raise InvalidInput("get requires id or (namespace, key)")
        if not row:
            raise NotFound("memory not found", details={"id": id, "namespace": namespace, "key": key})
        if touch:
            self.db.execute("UPDATE memories SET access_count=access_count+1, last_accessed=? WHERE id=?", (time.time(), row["id"]))
            row = self.db.one("SELECT * FROM memories WHERE id=?", (row["id"],))
        return self._row(row)

    def _filters(self, namespace: Optional[str], tags: Optional[List[str]], kind: Optional[str], include_expired: bool) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if namespace:
            clauses.append("m.namespace = ?")
            params.append(namespace)
        if kind:
            clauses.append("m.kind = ?")
            params.append(kind)
        for t in tags or []:
            clauses.append("m.tags LIKE ?")
            params.append(f'%"{t}"%')
        if not include_expired:
            clauses.append("(m.expires_at IS NULL OR m.expires_at > ?)")
            params.append(time.time())
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def _fts(self, query: str, where: str, params: List[Any], limit: int, include_expired: bool) -> List[Tuple[str, float]]:
        q = (query or "").strip()
        if not q:
            return []
        fts_query = None
        tokenizer = getattr(self.db, "fts_tokenizer", "unicode61")
        if tokenizer == "trigram":
            if len(re.sub(r"\s+", "", q)) >= 3:
                fts_query = '"' + q.replace('"', '""') + '"'
        else:
            words = [w.replace('"', "") for w in q.split() if w]
            if words:
                fts_query = " OR ".join('"%s"' % w for w in words)
        if not fts_query:
            return []
        sql = (
            "SELECT m.id AS id, bm25(memories_fts, 4.0, 1.5, 1.0) AS rank FROM memories_fts "
            "JOIN memories m ON m.rowid = memories_fts.rowid " + (where or "") + (" AND " if where else " WHERE ")
            + "memories_fts MATCH ? ORDER BY rank LIMIT ?"
        )
        try:
            rows = self.db.query(sql, [*params, fts_query, limit])
        except Exception:
            return []
        return [(r["id"], -float(r["rank"])) for r in rows]

    def _like(self, query: str, where: str, params: List[Any], limit: int) -> List[Tuple[str, float]]:
        q = (query or "").strip()
        if not q:
            return []
        like = f"%{q}%"
        sql = "SELECT m.id AS id, (CASE WHEN m.content LIKE ? THEN 2.0 ELSE 0 END + CASE WHEN m.summary LIKE ? THEN 1.0 ELSE 0 END + m.importance) AS score FROM memories m " + (
            where + " AND " if where else " WHERE "
        ) + "(m.content LIKE ? OR m.summary LIKE ? OR m.tags LIKE ?) ORDER BY score DESC, m.updated_at DESC LIMIT ?"
        rows = self.db.query(sql, [like, like, *params, like, like, like, int(limit)])
        return [(r["id"], float(r["score"])) for r in rows]

    def _vector(self, query: str, where: str, params: List[Any], limit: int) -> List[Tuple[str, float]]:
        qv = self.embedder.embed(query)
        q_nnz = sum(1 for x in qv if x)
        if not q_nnz:
            return []
        # A short query (e.g. "9911") produces a very sparse hashing vector, so a
        # single colliding bucket can inflate cosine similarity. Require at least
        # two shared buckets (or all of the query buckets when the query has only
        # one) in addition to the cosine floor.
        min_shared = min(2, q_nnz)
        sql = "SELECT m.id, m.embedding FROM memories m " + (where or "") + " LIMIT 5000"
        rows = self.db.query(sql, params)
        scored: List[Tuple[str, float]] = []
        for r in rows:
            vec = self.embedder.from_bytes(r["embedding"])
            if vec:
                s = cosine(qv, vec)
                if s >= 0.15:
                    shared = sum(1 for a, b in zip(qv, vec) if a and b)
                    if shared >= min_shared:
                        scored.append((r["id"], s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:limit]

    def search(
        self,
        query: str,
        *,
        namespace: Optional[str] = None,
        tags: Any = None,
        kind: Optional[str] = None,
        limit: int = 10,
        mode: str = "hybrid",
        include_expired: bool = False,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit), 100))
        tag_list = normalize_tags(tags) if tags else None
        where, params = self._filters(namespace, tag_list, kind, include_expired)
        if mode not in ("hybrid", "fts", "vector", "recent"):
            raise InvalidInput(f"unknown search mode: {mode}", hint="Use hybrid, fts, vector or recent.")
        if mode == "recent":
            rows = self.db.query("SELECT m.id FROM memories m " + (where or "") + " ORDER BY m.updated_at DESC LIMIT ?", [*params, limit])
            ids = [r["id"] for r in rows]
            matched: Dict[str, List[str]] = {i: ["recent"] for i in ids}
            scores = {i: 0.0 for i in ids}
        else:
            pool = max(limit * 4, 20)
            fts_hits: List[Tuple[str, float]] = []
            vec_hits: List[Tuple[str, float]] = []
            if mode in ("hybrid", "fts"):
                fts_hits = self._fts(query, where, params, pool, include_expired)
                if not fts_hits:
                    fts_hits = self._like(query, where, params, pool)
            if mode in ("hybrid", "vector"):
                vec_hits = self._vector(query, where, params, pool)
            if mode == "fts" and not fts_hits:
                fts_hits = self._like(query, where, params, pool)
            merged: Dict[str, float] = {}
            matched = {}
            for rank, (mid, sc) in enumerate(fts_hits):
                merged[mid] = merged.get(mid, 0.0) + 1.0 / (60 + rank + 1) + 0.02 * max(0.0, min(1.0, sc))
                matched.setdefault(mid, []).append("fts")
            for rank, (mid, sc) in enumerate(vec_hits):
                merged[mid] = merged.get(mid, 0.0) + 1.0 / (60 + rank + 1) + 0.02 * max(0.0, sc)
                matched.setdefault(mid, []).append("vector")
            scores = merged
            ids = sorted(merged, key=lambda i: merged[i], reverse=True)[:limit]
        out_items: List[Dict[str, Any]] = []
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = self.db.query(f"SELECT * FROM memories WHERE id IN ({placeholders})", ids)
            by_id = {r["id"]: r for r in rows}
            now = time.time()
            for mid in ids:
                r = by_id.get(mid)
                if not r:
                    continue
                d = self._row(r)
                d["score"] = round(float(scores.get(mid, 0.0)), 5)
                d["matched_by"] = matched.get(mid, [])
                d["expired"] = bool(r["expires_at"] and r["expires_at"] <= now)
                out_items.append(d)
            self.db.execute(
                "UPDATE memories SET access_count=access_count+1, last_accessed=? WHERE id IN (%s)" % placeholders,
                [now, *ids],
            )
        return {"query": query, "mode": mode, "namespace": namespace, "count": len(out_items), "items": out_items, "total_scanned": len(ids)}

    def list(self, *, namespace: Optional[str] = None, limit: int = 50, offset: int = 0, kind: Optional[str] = None, tag: Optional[str] = None) -> Dict[str, Any]:
        limit = max(1, min(int(limit), 500))
        where, params = self._filters(namespace, [tag] if tag else None, kind, True)
        total = self.db.scalar("SELECT count(*) FROM memories m " + (where or ""), params, 0)
        rows = self.db.query("SELECT m.id FROM memories m " + (where or "") + " ORDER BY m.updated_at DESC LIMIT ? OFFSET ?", [*params, limit, max(0, int(offset))])
        ids = [r["id"] for r in rows]
        items: List[Dict[str, Any]] = []
        if ids:
            ph = ",".join("?" for _ in ids)
            rows = self.db.query(f"SELECT * FROM memories WHERE id IN ({ph})", ids)
            by_id = {r["id"]: r for r in rows}
            items = [self._row(by_id[i]) for i in ids if i in by_id]
        return {"count": len(items), "total": total, "offset": offset, "items": items}

    # ---- delete / maintenance -------------------------------------------
    def forget(self, *, id: Optional[str] = None, ids: Optional[List[str]] = None, namespace: str = "default", key: Optional[str] = None) -> Dict[str, Any]:
        targets: List[str] = []
        if id:
            targets.append(id)
        if ids:
            targets.extend([str(i) for i in ids])
        if not targets and key:
            row = self.db.one("SELECT id FROM memories WHERE namespace=? AND key=?", (namespace, key))
            if row:
                targets.append(row["id"])
        if not targets:
            raise InvalidInput("forget requires id, ids or (namespace, key)", hint="Search/list first to obtain memory ids; bulk wipe by namespace is intentionally not supported.")
        deleted = 0
        for mid in dict.fromkeys(targets):
            cur = self.db.execute("DELETE FROM memories WHERE id=?", (mid,))
            deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            self.db.execute("DELETE FROM memory_links WHERE src=? OR dst=?", (mid, mid))
        self._emit("memory.forget", f"deleted {deleted} memories", {"ids": targets})
        return {"deleted": deleted, "requested": len(targets)}

    def consolidate(self) -> Dict[str, Any]:
        now = time.time()
        expired = self.db.execute("DELETE FROM memories WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,)).rowcount or 0
        dup_rows = self.db.query(
            "SELECT id, namespace, content_hash FROM memories WHERE rowid NOT IN (SELECT MAX(rowid) FROM memories GROUP BY namespace, content_hash)"
        )
        removed_dupes = 0
        for r in dup_rows:
            self.db.execute("DELETE FROM memories WHERE id=?", (r["id"],))
            removed_dupes += 1
        try:
            self.db.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
        except Exception:
            pass
        self.db.conn().execute("PRAGMA incremental_vacuum")
        self.db.conn().execute("PRAGMA optimize")
        self._emit("memory.consolidate", f"expired={expired} dupes={removed_dupes}")
        return {"expired_removed": expired, "duplicates_removed": removed_dupes}

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        total = self.db.scalar("SELECT count(*) FROM memories", default=0)
        expired = self.db.scalar("SELECT count(*) FROM memories WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,), 0)
        per_ns = [{"namespace": r["namespace"], "count": r["n"]} for r in self.db.query("SELECT namespace, count(*) AS n FROM memories GROUP BY namespace ORDER BY n DESC")]
        per_kind = [{"kind": r["kind"], "count": r["n"]} for r in self.db.query("SELECT kind, count(*) AS n FROM memories GROUP BY kind ORDER BY n DESC")]
        db_size = self.ctx.cfg.db_path.stat().st_size if self.ctx.cfg.db_path.exists() else 0
        return {
            "total": total, "expired": expired, "namespaces": per_ns, "kinds": per_kind,
            "fts_tokenizer": getattr(self.db, "fts_tokenizer", "unknown"),
            "embedding_dim": self.embedder.dim, "db_size_bytes": db_size,
            "links": self.db.scalar("SELECT count(*) FROM memory_links", default=0),
        }

    # ---- context pack ----------------------------------------------------
    def context(self, query: str, *, budget_tokens: int = 1600, namespace: Optional[str] = None, limit: int = 20, include_expired: bool = False) -> Dict[str, Any]:
        budget_tokens = max(100, min(int(budget_tokens), 32000))
        res = self.search(query, namespace=namespace, limit=limit, mode="hybrid", include_expired=include_expired)
        lines: List[str] = []
        used = 0
        taken: List[Dict[str, Any]] = []
        header = f"# Memory context for: {clip(query, 80)}"
        used += token_estimate(header) + 1
        lines.append(header)
        for item in res["items"]:
            tags = (" tags:" + ",".join(item["tags"])) if item["tags"] else ""
            line = f"- [{item['id']}] ({item['namespace']}/{item['kind']}; score={item['score']}{tags}) {item['content']}"
            cost = token_estimate(line) + 1
            if used + cost > budget_tokens:
                if not taken:
                    room_chars = max(80, (budget_tokens - used) * 3)
                    line = line[:room_chars] + "…"
                    lines.append(line)
                    used += token_estimate(line)
                    taken.append({"id": item["id"], "score": item["score"], "truncated": True, "content": line})
                continue
            lines.append(line)
            used += cost
            taken.append({"id": item["id"], "score": item["score"], "truncated": False, "content": item["content"]})
        text = "\n".join(lines)
        return {"text": text, "tokens_estimate": token_estimate(text), "budget_tokens": budget_tokens, "used": len(taken), "items": taken, "query": query}

    # ---- links -----------------------------------------------------------
    def link(self, src: str, dst: str, relation: str = "related") -> Dict[str, Any]:
        for mid in (src, dst):
            if not self.db.one("SELECT 1 FROM memories WHERE id=?", (mid,)):
                raise NotFound(f"memory not found: {mid}")
        self.db.execute("INSERT OR IGNORE INTO memory_links(src, dst, relation, created_at) VALUES(?,?,?,?)", (src, dst, relation, time.time()))
        return {"src": src, "dst": dst, "relation": relation}

    def related(self, id: str) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT m.id, l.relation, l.dst AS other FROM memory_links l JOIN memories m ON m.id = l.dst WHERE l.src=? UNION ALL "
            "SELECT m.id, l.relation, l.src AS other FROM memory_links l JOIN memories m ON m.id = l.src WHERE l.dst=?",
            (id, id),
        )
        out = []
        for r in rows:
            try:
                m = self.get(id=r["id"], touch=False)
            except NotFound:
                continue
            out.append({"id": m["id"], "relation": r["relation"], "kind": m["kind"], "content": clip(m["content"], 200), "namespace": m["namespace"]})
        return out

    # ---- export / import -------------------------------------------------
    def export(self, *, namespace: Optional[str] = None, fmt: str = "json") -> Dict[str, Any]:
        where, params = self._filters(namespace, None, None, True)
        rows = self.db.query("SELECT * FROM memories m " + (where or "") + " ORDER BY m.created_at ASC", params)
        items = []
        for r in rows:
            d = self._row(r)
            d["embedding"] = None  # rebuild locally on import; keeps export portable
            items.append(d)
        if fmt == "jsonl":
            text = "\n".join(json.dumps(i, ensure_ascii=False) for i in items)
        else:
            text = json.dumps({"version": 1, "exported_at": now_iso(), "count": len(items), "memories": items}, ensure_ascii=False)
        return {"format": fmt, "count": len(items), "data": text}

    def import_data(self, data: Any, *, namespace: Optional[str] = None, on_conflict: str = "skip") -> Dict[str, Any]:
        if on_conflict not in ("skip", "overwrite"):
            raise InvalidInput("on_conflict must be skip or overwrite")
        items: List[Dict[str, Any]]
        if isinstance(data, str):
            text = data.strip()
            if not text:
                return {"imported": 0, "skipped": 0}
            if text.startswith("["):
                items = json.loads(text)
            elif text.startswith("{"):
                try:
                    obj = json.loads(text)
                    items = obj.get("memories") if isinstance(obj, dict) and "memories" in obj else [obj]
                except json.JSONDecodeError:
                    items = [json.loads(line) for line in text.splitlines() if line.strip()]
            else:
                items = [json.loads(line) for line in text.splitlines() if line.strip()]
        elif isinstance(data, list):
            items = data
        else:
            raise InvalidInput("import data must be an object, list or JSON/JSONL string")
        imported = skipped = 0
        for it in items:
            if not isinstance(it, dict) or not it.get("content"):
                skipped += 1
                continue
            ns = namespace or it.get("namespace") or "default"
            key = it.get("key")
            content = str(it["content"])
            c_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:32]
            existing = self.db.one("SELECT id FROM memories WHERE namespace=? AND content_hash=? LIMIT 1", (ns, c_hash))
            if existing and on_conflict == "skip":
                skipped += 1
                continue
            try:
                self.put(
                    content, namespace=ns, key=key if not existing else None, kind=it.get("kind", "fact"),
                    tags=it.get("tags"), importance=float(it.get("importance", 0.5)), ttl_seconds=None,
                    source=it.get("source"), summary=it.get("summary"), meta=it.get("meta") or {}, dedupe=False,
                    embedding=it.get("embedding"),
                )
                if existing and on_conflict == "overwrite":
                    self.db.execute("DELETE FROM memories WHERE id=?", (existing["id"],))
                imported += 1
            except Exception:
                skipped += 1
        self._emit("memory.import", f"imported {imported}, skipped {skipped}")
        return {"imported": imported, "skipped": skipped, "total": len(items)}
