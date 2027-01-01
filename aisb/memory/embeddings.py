"""Dependency-free hashing embedder used for semantic-ish recall.

It is not a neural model: character n-grams (CJK) and word/char trigrams (Latin)
are hashed into a fixed-size signed vector.  That is enough to make Chinese
substring recall and fuzzy English/code recall work offline, at zero cost, while
keeping the storage format compatible with real embeddings if a caller supplies
its own via ``memory.put(embedding=[...])`` later.
"""
from __future__ import annotations

import hashlib
import math
import re
import struct
from typing import List

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
_WORD = re.compile(r"[a-zA-Z0-9_./:-]+")


class HashingEmbedder:
    def __init__(self, dim: int = 256) -> None:
        self.dim = int(dim)

    def features(self, text: str) -> List[str]:
        text = (text or "")[:4000]
        feats: List[str] = []
        cjk_runs = _CJK.findall(text)
        for i, ch in enumerate(cjk_runs):
            feats.append("c1:" + ch)
            if i + 1 < len(cjk_runs):
                feats.append("c2:" + ch + cjk_runs[i + 1])
        for w in _WORD.findall(text.lower())[:600]:
            feats.append("w:" + w)
            if len(w) >= 4:
                for i in range(len(w) - 2):
                    feats.append("g3:" + w[i : i + 3])
        return feats

    def embed(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        for f in self.features(text):
            h = hashlib.blake2b(f.encode("utf-8"), digest_size=8).digest()
            v = int.from_bytes(h, "little")
            idx = v % self.dim
            sign = 1.0 if (v >> 63) & 1 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0:
            vec = [x / norm for x in vec]
        return vec

    def to_bytes(self, vec: List[float]) -> bytes:
        return struct.pack("<%df" % len(vec), *vec)

    def from_bytes(self, blob: bytes) -> List[float]:
        if not blob or len(blob) % 4:
            return []
        return list(struct.unpack("<%df" % (len(blob) // 4), blob))


def cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / math.sqrt(na * nb)
