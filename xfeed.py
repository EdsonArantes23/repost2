"""Fresh first page every poll, durable continuation pages for busy periods."""

import asyncio
import json
import math
import time
from contextlib import aclosing
from twscrape.models import parse_tweets
from twscrape.utils import find_obj
from storage import get, put


class EmptyTimeline(Exception):
    pass


class TimelineGap(Exception):
    pass


class Feed:
    def __init__(self, e):
        self.e = e
        self.key = "x_scan_" + str(e.list_id)
        self.state = json.loads(get(e.db, self.key, '{"head":[],"jobs":[],"deep":0}'))
        self.e.last_ok = float(self.state.get("ok", 0))

    def status(self):
        return f"Догрузка X • осталось участков {len(self.state['jobs'])}" + (
            " • повторный обход" if self.state.get("repair") else ""
        )

    def save(self):
        with self.e.db:
            put(self.e.db, self.key, json.dumps(self.state, separators=(",", ":")))

    def page(self, rep, job, head=False):
        e = self.e
        obj = rep.json()
        cursor = (find_obj(obj, lambda v: v.get("cursorType") == "Bottom") or {}).get("value")
        if not isinstance(cursor, str):
            cursor = None
        items = list(parse_tweets(obj))
        if not items:
            raise EmptyTimeline("X returned no usable posts")
        if cursor and cursor == job.get("cursor"):
            raise TimelineGap("Repeated X cursor")
        ids = [str(t.id) for t in items]
        now = time.time()
        since = float(get(e.db, "list_since", now))
        cutoff = max(since, now - e.max_post_age)
        words = [r[0] for r in e.db.execute("SELECT word FROM words")]
        rules = list(e.db.execute("SELECT kind,value FROM ad_rules"))
        bad = 0
        for t in items:
            try:
                e.ingest(t, since, now, words, rules)
            except Exception as exc:
                e.event("error", "X", getattr(t, "id", ""), "Обработка поста • " + type(exc).__name__)
                bad += 1
        e.last_count += len(items)
        if bad:
            raise TimelineGap("Failed to process individual posts")
        boundary = set(job["stop"])
        overlap = bool(boundary) and len(boundary.intersection(ids)) >= min(3, len(boundary))
        stale = all(t.date.timestamp() < cutoff for t in items)
        if head:
            self.state["head"] = ids
            self.state["ok"] = e.last_ok = now
        if not cursor and not stale and not overlap and len(ids) >= 20 and job["stop"]:
            e.event("error", "X", "", "Полная страница без продолжения. Будет повторный обход.")
            self.state["repair"] = True
        if not cursor or stale or overlap:
            return False
        job["cursor"] = cursor
        return True

    async def scan(self):
        e = self.e
        e.last_count = 0
        state = self.state
        jobs = state["jobs"]
        now = time.time()
        # One page for fresh posts even with a large recovery queue.
        budget = max(2, math.ceil(e.limit / 20))
        deep = not jobs and (state.get("repair") or now - state["deep"] >= 1800)
        head = {"stop": [] if deep else state["head"], "since": now}
        async with aclosing(e.api.list_timeline_raw(e.list_id, limit=20)) as pages:
            rep = await anext(pages, None)
            if rep is None:
                raise EmptyTimeline()
            if deep:
                state.pop("repair", None)
            try:
                more = self.page(rep, head, True)
            except Exception:
                if deep:
                    state["repair"] = True
                raise
            if deep:
                state["deep"] = now
            if more and not any(j["cursor"] == head["cursor"] for j in jobs):
                jobs.append(head)
            self.save()
        budget -= 1
        # A stale or rejected cursor must not prevent polling the head.
        while jobs and budget > 0:
            job = jobs[0]
            if now - job["since"] > e.max_post_age:
                jobs.pop(0)
                state["repair"] = True
                self.save()
                e.event("error", "X", "", "Истёк срок догрузки. Запланирован повторный обход.")
                continue
            try:
                async with aclosing(
                    e.api.list_timeline_raw(e.list_id, limit=-1, kv={"cursor": job["cursor"]})
                ) as pages:
                    while budget:
                        async with asyncio.timeout(35):
                            rep = await anext(pages, None)
                        if rep is None:
                            raise TimelineGap("X continuation ended without a page")
                        budget -= 1
                        more = self.page(rep, job)
                        job.pop("failures", None)
                        if not more:
                            jobs.pop(0)
                        self.save()
                        if not more:
                            break
                        await asyncio.sleep(0)
            except (Exception, asyncio.CancelledError):
                if jobs and jobs[0] is job:
                    job["failures"] = job.get("failures", 0) + 1
                    if job["failures"] >= 3:
                        jobs.pop(0)
                        state["repair"] = True
                    self.save()
                raise
