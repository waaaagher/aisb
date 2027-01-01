"""SQLite storage layer: one WAL database for sandboxes, packages, memories, events.

Design notes for AI workloads
-----------------------------
* WAL + ``synchronous=NORMAL`` keeps single-writer latency low while readers
  (memory search, event tail) never block the writer.
* FTS5 with the ``trigram`` tokenizer indexes Chinese, Japanese and code
  identifiers out of the box (no ICU, no external tokenizer).  When the local
  SQLite build lacks trigram we fall back to ``unicode61`` transparently.
* Every API call gets a short-lived, thread-local connection; no long
  transactions are held while a sandbox process runs.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS sandboxes (
  id TEXT PRIMARY KEY,
  name TEXT,
  runtime TEXT NOT NULL,
  backend TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'stopped',
  config TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  sandbox_id TEXT NOT NULL,
  cwd TEXT,
  env TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS packages (
  id TEXT PRIMARY KEY,
  sandbox_id TEXT NOT NULL,
  runtime TEXT NOT NULL,
  name TEXT NOT NULL,
  version TEXT NOT NULL DEFAULT '0',
  arch TEXT,
  format TEXT,
  sha256 TEXT,
  size INTEGER DEFAULT 0,
  install_path TEXT,
  entry TEXT,
  entry_type TEXT,
  status TEXT NOT NULL DEFAULT 'installed',
  runnable INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}',
  prev_version TEXT,
  prev_sha256 TEXT,
  prev_meta TEXT,
  installed_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(sandbox_id, name)
);

CREATE TABLE IF NOT EXISTS package_files (
  pkg_id TEXT NOT NULL,
  path TEXT NOT NULL,
  size INTEGER DEFAULT 0,
  mode TEXT,
  PRIMARY KEY (pkg_id, path)
);

CREATE TABLE IF NOT EXISTS snapshots (
  id TEXT PRIMARY KEY,
  sandbox_id TEXT NOT NULL,
  label TEXT,
  path TEXT,
  size INTEGER DEFAULT 0,
  sha256 TEXT,
  meta TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,
  tool TEXT,
  sandbox_id TEXT,
  summary TEXT,
  data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, id DESC);

CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  namespace TEXT NOT NULL DEFAULT 'default',
  key TEXT,
  kind TEXT NOT NULL DEFAULT 'fact',
  content TEXT NOT NULL,
  summary TEXT,
  tags TEXT NOT NULL DEFAULT '[]',
  importance REAL NOT NULL DEFAULT 0.5,
  source TEXT,
  content_hash TEXT NOT NULL,
  meta TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  expires_at REAL,
  access_count INTEGER NOT NULL DEFAULT 0,
  last_accessed REAL,
  embedding BLOB
);
CREATE INDEX IF NOT EXISTS idx_mem_ns ON memories(namespace, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_mem_hash ON memories(namespace, content_hash);
CREATE INDEX IF NOT EXISTS idx_mem_exp ON memories(expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mem_key ON memories(namespace, key) WHERE key IS NOT NULL;

CREATE TABLE IF NOT EXISTS memory_links (
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  relation TEXT NOT NULL DEFAULT 'related',
  created_at REAL NOT NULL,
  PRIMARY KEY (src, dst, relation)
);

CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL,
  updated_at REAL
);
"""

FTS_TRIGGERS = {
    "memories_fts": """
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, content, summary, tags) VALUES (new.rowid, new.content, new.summary, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, content, summary, tags) VALUES('delete', old.rowid, old.content, old.summary, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, content, summary, tags) VALUES('delete', old.rowid, old.content, old.summary, old.tags);
  INSERT INTO memories_fts(rowid, content, summary, tags) VALUES (new.rowid, new.content, new.summary, new.tags);
END;
"""
}


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.fts_tokenizer = "unicode61"
        self.migrate()

    # ---- connections ----------------------------------------------------
    def conn(self) -> sqlite3.Connection:
        c: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        if c is not None:
            return c
        c = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=8000")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA temp_store=MEMORY")
        c.execute("PRAGMA cache_size=-16000")
        c.execute("PRAGMA mmap_size=268435456")
        self._local.conn = c
        return c

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        return self.conn().execute(sql, params)

    def query(self, sql: str, params: Any = ()) -> List[sqlite3.Row]:
        return self.conn().execute(sql, params).fetchall()

    def one(self, sql: str, params: Any = ()) -> Optional[sqlite3.Row]:
        return self.conn().execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Any = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        if row is None:
            return default
        return row[0]

    # ---- migrations -----------------------------------------------------
    def migrate(self) -> None:
        c = self.conn()
        c.executescript(SCHEMA)
        self._setup_fts()
        c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '1')")
        self._ensure_meta()

    def _setup_fts(self) -> None:
        c = self.conn()
        for tok in ("trigram", "unicode61"):
            try:
                c.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5("
                    "content, summary, tags, content='memories', content_rowid='rowid', tokenize='%s')" % tok
                )
                self.fts_tokenizer = tok
                break
            except sqlite3.OperationalError:
                continue
        c.executescript(FTS_TRIGGERS["memories_fts"])
        # Rebuild if FTS is empty while memories exist (e.g. after manual restore)
        try:
            n_mem = c.execute("SELECT count(*) FROM memories").fetchone()[0]
            n_fts = c.execute("SELECT count(*) FROM memories_fts").fetchone()[0]
            if n_mem and not n_fts:
                c.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
        except sqlite3.OperationalError:
            pass

    def _ensure_meta(self) -> None:
        v = self.get_meta("fts_tokenizer")
        if v is None:
            self.set_meta("fts_tokenizer", self.fts_tokenizer)

    # ---- meta / kv ------------------------------------------------------
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn().execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT v FROM kv WHERE k=?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except Exception:
            return default

    def kv_set(self, key: str, value: Any) -> None:
        import time

        self.conn().execute(
            "INSERT INTO kv(k, v, updated_at) VALUES(?, ?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), time.time()),
        )

    # ---- maintenance ----------------------------------------------------
    def optimize(self) -> None:
        c = self.conn()
        try:
            c.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
        except sqlite3.OperationalError:
            pass
        try:
            c.execute("PRAGMA incremental_vacuum")
        except sqlite3.OperationalError:
            pass
        c.execute("PRAGMA optimize")

    def backup_to(self, dest: str) -> None:
        dst = sqlite3.connect(dest)
        try:
            self.conn().backup(dst)
        finally:
            dst.close()

    def close(self) -> None:
        c: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        if c is not None:
            try:
                c.execute("PRAGMA optimize")
                c.close()
            finally:
                self._local.conn = None
