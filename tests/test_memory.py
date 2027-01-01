"""Memory store: dedupe, key upsert, CJK FTS + vector hybrid recall, TTL, context budget, portability."""
from __future__ import annotations

import json
import time
import unittest

from .base import TempHomeCase


class TestMemory(TempHomeCase):
    def test_put_dedupe_and_key_upsert(self):
        a = self.call("memory.put", {"content": "用户偏好简体中文回答", "tags": ["Pref", "language", "pref"], "importance": 0.9})
        self.assertEqual(a["action"], "created")
        self.assertEqual(a["memory"]["namespace"], "default")
        self.assertEqual(a["memory"]["tags"], ["pref", "language"])
        b = self.call("memory.put", {"content": "用户偏好简体中文回答", "tags": ["extra"], "importance": 0.4})
        self.assertEqual(b["action"], "updated")
        self.assertEqual(b["memory"]["id"], a["memory"]["id"])
        self.assertEqual(b["memory"]["tags"], ["extra", "language", "pref"])
        self.assertEqual(b["memory"]["importance"], 0.9)
        self.assertEqual(self.call("memory.stats", {})["total"], 1)

        k1 = self.call("memory.put", {"content": "用户叫小王", "key": "user.name", "namespace": "profile"})
        self.assertEqual(k1["action"], "created")
        k2 = self.call("memory.put", {"content": "用户叫王小明", "key": "user.name", "namespace": "profile"})
        self.assertEqual(k2["action"], "updated")
        self.assertEqual(k2["memory"]["id"], k1["memory"]["id"])
        got = self.call("memory.get", {"namespace": "profile", "key": "user.name"})
        self.assertEqual(got["content"], "用户叫王小明")
        self.assertEqual(got["access_count"], 1)

    def test_validation_errors(self):
        e = self.err("memory.put", {"content": ""})
        self.assertEqual(e["code"], "E_INVALID_INPUT")
        e2 = self.err("memory.put", {"content": "x", "importance": 2})
        self.assertEqual(e2["code"], "E_INVALID_INPUT")
        e3 = self.err("memory.put", {"content": "x", "kind": "nonsense"})
        self.assertEqual(e3["code"], "E_INVALID_INPUT")
        e4 = self.err("memory.forget", {})
        self.assertEqual(e4["code"], "E_INVALID_INPUT")
        e5 = self.err("memory.get", {"id": "mem_doesnotexist"})
        self.assertEqual(e5["code"], "E_NOT_FOUND")

    def test_chinese_fts_vector_and_english_search(self):
        self.call("memory.put", {"content": "用户偏好：回答使用简体中文，代码注释保持英文。", "tags": ["preference"], "namespace": "u1"})
        self.call("memory.put", {"content": "Deployment runbook: install packages with pkg.install and roll back with pkg.rollback.", "tags": ["procedure"], "namespace": "u1"})
        self.call("memory.put", {"content": "沙箱快照保存在 AISB_HOME/snapshots 下，可用 sandbox.snapshot_restore 恢复。", "tags": ["fact", "snapshot"], "namespace": "u1"})
        self.call("memory.put", {"content": "unrelated note about gardening tomatoes", "namespace": "u2"})

        # exact CJK substring (4 chars) should hit FTS trigram
        r = self.call("memory.search", {"query": "简体中文", "namespace": "u1", "mode": "fts"})
        self.assertTrue(r["items"])
        self.assertIn("简体中文", r["items"][0]["content"])
        self.assertIn("fts", r["items"][0]["matched_by"])

        # semantically-ish query (no exact substring) still recalled by hybrid via hashing embeddings
        h = self.call("memory.search", {"query": "中文偏好", "namespace": "u1", "mode": "hybrid", "limit": 3})
        self.assertTrue(h["items"])
        self.assertIn("简体中文", h["items"][0]["content"])
        self.assertIn("vector", h["items"][0]["matched_by"])

        # english words
        en = self.call("memory.search", {"query": "deployment runbook rollback", "namespace": "u1", "mode": "hybrid"})
        self.assertIn("Deployment runbook", en["items"][0]["content"])

        # namespace isolation
        g = self.call("memory.search", {"query": "gardening", "namespace": "u1"})
        self.assertTrue(all("gardening" not in i["content"] for i in g["items"]))
        g2 = self.call("memory.search", {"query": "gardening", "namespace": "u2"})
        self.assertTrue(any("gardening" in i["content"] for i in g2["items"]))

        # tag filter + recent mode
        tf = self.call("memory.search", {"query": "snapshot", "namespace": "u1", "tags": ["fact"]})
        self.assertTrue(tf["items"])
        self.assertTrue(all("fact" in i["tags"] for i in tf["items"]))
        recent = self.call("memory.search", {"query": "anything", "namespace": "u1", "mode": "recent", "limit": 2})
        self.assertEqual(recent["count"], 2)

        # short queries fall back to LIKE
        short = self.call("memory.search", {"query": "沙箱", "namespace": "u1", "mode": "fts"})
        self.assertTrue(short["items"])

    def test_ttl_and_consolidate(self):
        self.call("memory.put", {"content": "temporary secret code 7788", "namespace": "ttl", "ttl_seconds": 1})
        self.call("memory.put", {"content": "permanent fact 7788", "namespace": "ttl"})
        self.assertEqual(self.call("memory.search", {"query": "7788", "namespace": "ttl"})["count"], 2)
        # direct store call allows sub-second TTL for tests
        self.ctx.memory.put("very short lived 9911", namespace="ttl", ttl_seconds=0.05)
        time.sleep(1.1)
        r = self.call("memory.search", {"query": "7788", "namespace": "ttl"})
        self.assertEqual(r["count"], 1)
        self.assertIn("permanent", r["items"][0]["content"])
        cons = self.call("memory.consolidate", {})
        self.assertEqual(cons["expired_removed"], 2)
        self.assertEqual(self.call("memory.search", {"query": "9911", "namespace": "ttl"})["count"], 0)

    def test_context_budget(self):
        for i in range(12):
            self.call("memory.put", {"content": f"Project atlas fact {i}: " + ("详细说明 " * 40), "namespace": "ctx", "tags": ["atlas"], "importance": 0.5 + i * 0.01})
        pack = self.call("memory.context", {"query": "project atlas", "namespace": "ctx", "budget_tokens": 220})
        self.assertLessEqual(pack["tokens_estimate"], 260)
        self.assertGreaterEqual(pack["used"], 1)
        self.assertLess(pack["used"], 12)
        self.assertIn("Memory context", pack["text"])
        self.assertTrue(pack["items"][0]["id"].startswith("mem_"))
        # ids in the block are valid memory ids usable for forget
        self.call("memory.get", {"id": pack["items"][0]["id"]})

    def test_list_forget_links_stats(self):
        a = self.call("memory.put", {"content": "alpha event", "namespace": "g"})["memory"]
        b = self.call("memory.put", {"content": "beta event", "namespace": "g"})["memory"]
        self.call("memory.link", {"src": a["id"], "dst": b["id"], "relation": "causes"})
        rel = self.call("memory.related", {"id": a["id"]})
        self.assertEqual(rel["related"][0]["id"], b["id"])
        self.assertEqual(rel["related"][0]["relation"], "causes")
        lst = self.call("memory.list", {"namespace": "g", "limit": 10})
        self.assertEqual(lst["total"], 2)
        st = self.call("memory.stats", {})
        self.assertEqual(st["total"], 2)
        self.assertEqual(st["links"], 1)
        self.assertIn(st["fts_tokenizer"], ("trigram", "unicode61"))
        f = self.call("memory.forget", {"id": a["id"]})
        self.assertEqual(f["deleted"], 1)
        self.assertEqual(self.call("memory.stats", {})["total"], 1)
        # journal captures memory events
        j = self.call("memory.journal", {"limit": 20})
        self.assertTrue(any(e["kind"].startswith("memory.") for e in j["events"]))

    def test_export_import_roundtrip(self):
        self.call("memory.put", {"content": "导出测试：用户喜欢抹茶", "namespace": "ex", "tags": ["drink"], "importance": 0.8})
        self.call("memory.put", {"content": "export test: user likes matcha", "namespace": "ex", "key": "drink"})
        exp = self.call("memory.export", {"namespace": "ex"})
        self.assertEqual(exp["count"], 2)
        data = exp["data"]
        json.loads(data)  # valid JSON
        # import into a new namespace
        imp = self.call("memory.import", {"data": data, "namespace": "ex2"})
        self.assertEqual(imp["imported"], 2)
        self.assertEqual(self.call("memory.search", {"query": "抹茶", "namespace": "ex2"})["count"], 1)
        # skip on conflict
        imp2 = self.call("memory.import", {"data": data, "namespace": "ex2"})
        self.assertEqual(imp2["imported"], 0)
        self.assertEqual(imp2["skipped"], 2)
        # JSONL export + overwrite in same namespace
        jl = self.call("memory.export", {"namespace": "ex", "format": "jsonl"})
        self.assertEqual(len(jl["data"].strip().splitlines()), 2)
        imp3 = self.call("memory.import", {"data": jl["data"], "namespace": "ex", "on_conflict": "overwrite"})
        self.assertEqual(imp3["imported"], 2)
        self.assertEqual(self.call("memory.stats", {})["namespaces"][0]["count"] >= 2, True)
        # minimal objects accepted
        imp4 = self.call("memory.import", {"data": [{"content": "minimal import", "namespace": "ex3"}], "on_conflict": "skip"})
        self.assertEqual(imp4["imported"], 1)

    def test_persistence_across_contexts(self):
        self.call("memory.put", {"content": "持久化检查 persist-me", "namespace": "persist"})
        self.ctx.close()
        from aisb.app import AppContext

        self.ctx = AppContext(self.home)
        r = self.call("memory.search", {"query": "persist-me", "namespace": "persist"})
        self.assertEqual(r["count"], 1)


if __name__ == "__main__":
    unittest.main()
