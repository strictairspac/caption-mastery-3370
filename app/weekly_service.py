"""当周票据合成分的查询服务。

只读当前发布代次校验过的完整快照（checked_snapshot），保证路线在一次
请求内看到的是同一代次的完整票据；撤票会随新代次立即生效，重试由
journal.once 的幂等键保证不重复计分。

发布代次不可变：release_documents 在生成后不会被改写，因此按
(generation, checksum) 做读穿缓存，每个代次只完整解析、校验一次，
之后的并发查询只走一次索引读取，避免每请求重放全部票据。
"""

import threading

from app.domain import weekly
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
from app.policies import get
from app.releases import active, checked_snapshot

TICKET_KINDS = frozenset({"ticket", "evidence"})


class SnapshotCache:
    """按发布代次缓存解析后的票据索引，代次或校验和变化时重建。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._generation = None
        self._checksum = None
        self._index = None

    def index(self, db, current):
        generation, checksum = current["generation"], current["checksum"]
        if self._generation == generation and self._checksum == checksum:
            return self._index
        with self._lock:
            if self._generation == generation and self._checksum == checksum:
                return self._index
            # 缓存未命中：对该代次做一次完整校验、解析和建索引，之后只读缓存。
            rows = checked_snapshot(db, current)
            raw_tickets = [body for _, _, body in rows
                           if body.get("kind") in TICKET_KINDS and
                           "checks" in body and "errors" in body]
            self._index = weekly.build_index(raw_tickets)
            self._generation, self._checksum = generation, checksum
            return self._index


class WeeklyReader:
    def __init__(self, store):
        self.store = store
        self.cache = SnapshotCache()

    def _live(self, db):
        current = active(db)
        if current is None:
            raise BusinessError("Publish a catalog before reading weekly tickets")
        return current, self.cache.index(db, current)

    def _rubric(self, db, current, explicit):
        if explicit is not None:
            return explicit
        return get(db, current["revision"])["revision"]

    def reconcile(self, db, payload):
        payload = object_value(payload, "payload")
        batches = payload.get("batches")
        if not isinstance(batches, list) or not batches:
            raise BusinessError("batches must be a non-empty list")
        current, index = self._live(db)
        try:
            report = weekly.reconcile_batches(index["parsed"], batches)
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise BusinessError(str(error)[:300]) from error
        return {"generation": current["generation"], "batches": report}

    def summary(self, db, payload):
        payload = object_value(payload, "payload")
        learner = payload.get("learner")
        if not isinstance(learner, str) or not learner:
            raise BusinessError("learner must be a non-empty string")
        week = integer(payload.get("week"), "week", 1)
        skill = payload.get("skill")
        current, index = self._live(db)
        rubric = self._rubric(db, current, payload.get("rubric_revision"))
        try:
            result = weekly.summarize_index(index, learner, week, rubric, skill)
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise BusinessError(str(error)[:300]) from error
        return {**result, "generation": current["generation"], "rubric_revision": rubric,
                "snapshot": current["checksum"]}

    def roster(self, db, payload):
        payload = object_value(payload, "payload")
        week = integer(payload.get("week"), "week", 1)
        cutoff = integer(payload.get("cutoff", 86), "cutoff", 0, 100)
        skill = payload.get("skill")
        current, index = self._live(db)
        rubric = self._rubric(db, current, payload.get("rubric_revision"))
        try:
            result = weekly.select_index(index, week, cutoff, rubric, skill)
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise BusinessError(str(error)[:300]) from error
        return {**result, "generation": current["generation"], "rubric_revision": rubric,
                "snapshot": current["checksum"]}
