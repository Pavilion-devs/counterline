"""In-memory doc store: TTL 30 min, max 50 docs.

Single uvicorn worker only — the store is process-local.
v1 and v2 of a contract are separate docs (separate doc_id) that may share a
session_id for cache affinity.
"""
from __future__ import annotations

import time
from collections import OrderedDict

MAX_DOCS = 50
TTL_S = 30 * 60


class DocStore:
    def __init__(self, max_docs: int = MAX_DOCS, ttl_s: float = TTL_S):
        self._docs: OrderedDict[str, dict] = OrderedDict()
        self._max = max_docs
        self._ttl = ttl_s

    def put(self, doc: dict) -> None:
        self._evict()
        doc_id = doc["doc_id"]
        self._docs.pop(doc_id, None)
        self._docs[doc_id] = {"doc": doc, "ts": time.time()}
        self._docs.move_to_end(doc_id)
        while len(self._docs) > self._max:
            self._docs.popitem(last=False)

    def get(self, doc_id: str) -> dict | None:
        entry = self._docs.get(doc_id)
        if not entry:
            return None
        if time.time() - entry["ts"] > self._ttl:
            del self._docs[doc_id]
            return None
        self._docs.move_to_end(doc_id)
        return entry["doc"]

    def sweep(self) -> None:
        """Drop expired docs now. The app calls this on a timer: put() and get() alone
        would keep an expired contract in memory until the next request."""
        self._evict()

    def _evict(self) -> None:
        now = time.time()
        for k in [k for k, v in self._docs.items() if now - v["ts"] > self._ttl]:
            del self._docs[k]

    def __len__(self) -> int:
        self._evict()
        return len(self._docs)


STORE = DocStore()
