"""Offline regression suite. No credentials or live network access."""

import asyncio
import gzip
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from telegram.error import BadRequest, RetryAfter, TimedOut
from twscrape import API
from twscrape.models import Media, MediaPhoto, TextLink
import main
import storage as st
from antiads import antiads, rule
from diagnostics import why
from xfeed import EmptyTimeline, TimelineGap


class Wire:
    """Replace only the transport used by the pinned twscrape parser and paginator."""

    def __init__(self, n):
        self.n = n
        self.calls = []
        self.broken = False
        self.loop = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get(self, url, params):
        v = json.loads(params["variables"])
        self.calls.append(v.get("cursor", "head"))
        if "cursor" in v and self.broken:
            raise OSError("offline")
        start = int(v.get("cursor", self.n))
        user = {"__typename": "User", "rest_id": "42", "legacy": {"screen_name": "news", "name": "News"}}
        entries = []
        for i in range(start, max(0, start - 20), -1):
            t = {
                "__typename": "Tweet",
                "rest_id": str(i),
                "legacy": {
                    "user_id_str": "42",
                    "full_text": f"Chelsea #{i}",
                    "created_at": formatdate(time.time() - 120, usegmt=True),
                },
            }
            entries.append({"entryId": "tweet-" + str(i), "content": t})
        if start > 20:
            entries.append(
                {
                    "entryId": "cursor-bottom",
                    "cursorType": "Bottom",
                    "value": str(start if self.loop else start - 20),
                }
            )
        return NS(json=lambda: {"data": {"entries": entries, "author": user}})


def tweet(pid=1, text="Chelsea news", age=30, user="news", **kw):
    d = dict(
        id=pid,
        date=datetime.fromtimestamp(time.time() - age, timezone.utc),
        user=NS(username=user, displayname="News"),
        rawContent=text,
        links=[],
        media=Media(),
    )
    return NS(**{**d, **kw})


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        env = patch.dict(
            os.environ,
            dict(
                ADMIN_ID="123",
                GROUP_ID="-1001",
                THREAD_ID="28",
                OFFICIAL_THREAD_ID="86",
                X_LIST_ID="22",
                CHECK_INTERVAL="30",
                LIST_LIMIT="100",
                DATA_DIR=self.tmp.name,
                X_MAX_POST_AGE_SECONDS="21600",
                KEYWORDS="Chelsea,CFC,ChelseaFC",
                X_FANS="",
                X_BLOGGERS="",
            ),
        )
        env.start()
        self.addCleanup(env.stop)
        self.boot()
        self.e.run("UPDATE settings SET value='1' WHERE key='list_since'")
        self.reply = AsyncMock()
        self.bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())

    def boot(self):
        self.e = main.Engine()
        self.db = self.e.db
        self.addCleanup(self.db.close)
        self.e.api = API(str(self.path / "mock.db"))

    def one(self, q, args=()):
        return self.db.execute(q, args).fetchone()[0]

    def ingest(self, *a, **kw):
        self.e.ingest(
            tweet(*a, **kw),
            1,
            time.time(),
            ["chelsea", "chelseafc"],
            list(self.db.execute("select * from ad_rules")),
        )

    def post(self, pid=1):
        return self.db.execute("select * from posts where id=?", (str(pid),)).fetchone()

    def state(self, pid=1):
        return self.post(pid)["state"]

    async def fetch(self, w):
        with patch("twscrape.api.QueueClient", return_value=w):
            await self.e.fetch()

    async def cmd(self, cmd, *args):
        await self.e.execute_command(cmd, args, self.reply, NS(bot=self.bot))
        return self.reply.call_args.args[0] if self.reply.call_args else None

    async def test_150_after_restart(self):
        w = Wire(150)
        await self.fetch(w)
        self.assertEqual(self.one("select count(*) from posts"), 100)
        self.db.close()
        self.boot()
        await self.fetch(w)
        self.assertEqual(self.one("select count(*) from posts"), 150)
        self.assertFalse(self.e.feed.state["jobs"])
        self.assertEqual(w.calls, ["head", "130", "110", "90", "70", "head", "50", "30", "10"])

    async def test_fresh_news_during_catchup(self):
        w = Wire(360)
        for _ in range(7):
            await self.fetch(w)
            self.assertIsNotNone(self.post(w.n))
            w.n += 9
        self.assertEqual(self.one("select count(*) from posts"), w.n - 9)

    async def test_busy_day_no_overlap(self):
        w = Wire(100)
        await self.fetch(w)
        w.n = 255
        for _ in range(3):
            await self.fetch(w)
        self.assertEqual(self.one("select count(*) from posts"), 255)

    async def test_cursor_survives_error(self):
        w = Wire(145)
        w.broken = True
        with self.assertRaises(OSError):
            await self.fetch(w)
        w.broken = False
        for _ in range(2):
            await self.fetch(w)
        self.assertEqual(self.one("select count(*) from posts"), 145)

    async def test_cursor_recovery(self):
        w = Wire(110)
        w.broken = True
        for _ in range(3):
            with self.assertRaises(OSError):
                await self.fetch(w)
        self.assertTrue(self.e.feed.state["repair"])
        w.broken = False
        for _ in range(2):
            await self.fetch(w)
        self.assertEqual(self.one("select count(*) from posts"), 110)

    async def test_stalled_cursor(self):
        w = Wire(100)
        w.loop = True
        with self.assertRaises(TimelineGap):
            await self.fetch(w)
        self.assertLessEqual(len(w.calls), 3)

    async def test_empty(self):
        with self.assertRaises(EmptyTimeline):
            await self.fetch(Wire(0))
        self.assertEqual(self.e.last_ok, 0)

    async def test_repeat_log(self):
        for i in range(100):
            self.ingest(1, "No news")
            self.ingest(2)
        self.assertEqual(self.one("select count(*) from events"), 3)
        self.assertEqual(self.one("select count(*) from posts"), 1)

    async def test_health_once(self):
        for n in (1, 2, 3, 4, 0, 0):
            self.e.errors = n
            await self.e.health(self.bot)
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_known_filtered_and_later_matched(self):
        self.ingest(1, "City")
        self.assertIn("ключевые слова", await self.cmd("why", "https://twitter.com/foo/status/1?s=20"))
        self.e.ingest(tweet(1, "City"), 1, time.time(), ["city"], [])
        self.assertIn("совпало • city", why(self.e, "1"))

    async def test_source_controls(self):
        await self.cmd("trust", "news")
        self.ingest(1, "no keywords")
        self.assertIn("доверенный", why(self.e, "1"))
        await self.cmd("block", "news")
        self.ingest(2)
        self.assertIn("заблокирован", why(self.e, "2"))

    async def test_date_gate(self):
        self.ingest(1, age=22000)
        self.assertIn("старше лимита", why(self.e, "1"))
        self.e.ingest(tweet(2), time.time(), time.time(), [], [])
        self.assertIn("до первой", why(self.e, "2"))

    async def test_private_link(self):
        u = NS(
            effective_user=NS(id=123),
            effective_chat=NS(type="private"),
            message=NS(text="https://x.com/i/web/status/234?s=42", reply_text=self.reply),
        )
        await self.e.panel_input(u, NS(user_data={}))
        self.assertIn("установить нельзя", self.reply.call_args.args[0])
        u.effective_chat.type = "supergroup"
        await self.e.panel_input(u, NS(user_data={}))
        u.effective_chat.type = "private"
        u.effective_user.id = 456
        await self.e.panel_input(u, NS(user_data={}))
        self.assertEqual(self.reply.await_count, 1)

    async def test_bad_url(self):
        self.assertIn("Пришли", why(self.e, "https://x.com.example.com/x/status/3"))

    async def test_admin_commands(self):
        self.assertIn("МиБ", await self.cmd("db"))
        self.assertIn("Догрузка", await self.cmd("status"))
        self.assertIn("/why", await self.cmd("help"))
        self.assertIn("Мои правила", str(self.e.keyboard("ads")))
        await self.cmd("adphrase", "Get this now")
        self.assertIn("На проверку", await self.cmd("adtest", "Get this now"))
        self.assertIn("get this now", await self.cmd("adrules"))
        await self.cmd("addel", "GET THIS NOW")
        self.assertIn("Пропустить", await self.cmd("adtest", "Get this now"))

    async def test_ad_clean(self):
        self.ingest(text="Chelsea are playing at home this Sunday.\n\nShop now\nhttps://t.co/a")
        self.assertEqual(self.state(), "pending")
        self.assertNotIn("Shop now", self.post()["payload"])

    async def test_ad_photo_review(self):
        self.ingest(
            text="Chelsea are playing at home this Sunday.\n\nShop now",
            media=Media(photos=[MediaPhoto(url="https://pbs.twimg.com/test")]),
        )
        self.assertEqual(self.state(), "ad_review")
        self.assertIn("медиа", why(self.e, "1"))

    async def test_monitor_and_off(self):
        for n, mode in enumerate(("monitor", "off"), 1):
            self.e.run("UPDATE settings SET value=? WHERE key='ad_mode'", (mode,))
            self.ingest(n, "Chelsea shop now")
            self.assertEqual(self.state(n), "pending")
        self.assertEqual(self.one("select count(*) from ad_review"), 1)

    async def test_expanded_link(self):
        await self.cmd("addomain", "ads.example.com")
        self.ingest(
            text="Chelsea https://t.co/abc",
            links=[TextLink(url="https://uk.ads.example.com/path", text="", tcourl="https://t.co/abc")],
        )
        self.assertEqual(self.state(), "ad_review")

    async def test_late_domain_manual_approval(self):
        self.ingest(text="Chelsea https://t.co/abc")

        async def enrich(d):
            d["external_links"] = [dict(short="https://t.co/abc", url="https://bet365.com", label="Book")]

        with patch.object(main, "enrich_external_links", enrich):
            self.assertFalse(await self.e.send(self.bot, self.post()))
            self.assertEqual(self.state(), "ad_review")
            self.bot.send_message.assert_not_called()
            u = NS(
                callback_query=NS(answer=AsyncMock(), data="adok:1", message=NS(reply_text=self.reply)),
                effective_user=NS(id=123),
                effective_chat=NS(type="private"),
            )
            await self.e.panel(u, NS(user_data={}))
            self.assertTrue(await self.e.send(self.bot, self.post()))
        self.assertEqual(self.state(), "sent")

    async def test_timeout_unknown(self):
        self.ingest()
        self.bot.send_message.side_effect = TimedOut()
        for _ in range(2):
            self.assertFalse(await self.e.send(self.bot, self.post()))
        self.assertIn("не подтвердил", why(self.e, "1"))
        self.bot.send_message.assert_awaited_once()

    async def test_success_and_dedup(self):
        self.ingest()
        for _ in range(2):
            self.assertTrue(await self.e.send(self.bot, self.post()))
        self.assertIn("Отправлено", why(self.e, "https://x.com/news/status/1/photo/1"))
        self.bot.send_message.assert_awaited_once()

    async def run_one(self):
        async def bail(_):
            raise asyncio.CancelledError

        with patch("main.asyncio.sleep", bail):
            with self.assertRaises(asyncio.CancelledError):
                await self.e.publish(self.bot)

    async def test_retry_after(self):
        self.ingest(1)
        self.ingest(2)
        self.bot.send_message.side_effect = RetryAfter(60)
        await self.run_one()
        await self.run_one()
        self.bot.send_message.assert_awaited_once()
        self.assertGreater(self.e.official.telegram_until(), time.time() + 58)

    async def test_bad_request_limit(self):
        self.ingest()
        self.bot.send_message.side_effect = BadRequest("invalid")
        for _ in range(3):
            self.e.run("update posts set due=0")
            await self.run_one()
        self.assertEqual(self.state(), "failed")
        self.assertIn("остановлены", why(self.e, "1"))

    async def test_median(self):
        for n, delay in enumerate((10, 100), 1):
            self.ingest(n)
            self.e.run("update posts set state='sent',sent_at=created+? where id=?", (delay, n))
        self.assertIn("медиана 55.0", self.e.stats(30))

    async def test_intervals(self):
        start = float(st.get(self.db, "last_cleanup"))
        self.assertFalse(st.maintain(self.db, self.path, start + st.CYCLE - 1))
        self.assertTrue(st.maintain(self.db, self.path, start + st.CYCLE))

    async def test_retention(self):
        now = time.time() + 3 * st.DAY + 1
        for days in (1, 13, 15, 29, 31):
            for kind in ("sent", "error"):
                self.e.run("insert into events values(?,?,'a',?,'')", (now - days * st.DAY, kind, str(days)))
                self.e.run("insert into official_log values(?,?,'u','')", (now - days * st.DAY, kind))
        st.maintain(self.db, self.path, now)
        for table in ("events", "official_log"):
            self.assertEqual(self.one(f"select count(*) from {table} where kind='sent'"), 4)
            self.assertEqual(self.one(f"select count(*) from {table} where kind='error'"), 2)

    async def test_archive_no_reposts(self):
        for i, state in enumerate(("pending", "sent", "ad_review", "uncertain", "failed")):
            self.ingest(i)
            self.e.run("update posts set state=? where id=?", (state, i))
        st.maintain(self.db, self.path, time.time() + 31 * st.DAY)
        self.ingest(1)
        self.assertIsNone(self.post(1))
        self.assertIn("Архив", why(self.e, "1"))
        self.assertEqual(self.one("select count(*) from posts"), 4)
        self.assertEqual(self.e.counts()["sent"], 1)

    async def test_restart_unknown(self):
        self.ingest()
        self.e.run("insert into x_outbox values('1','{}','[]',0,'sending',NULL,0)")
        self.db.close()
        self.boot()
        self.assertEqual(self.state(), "uncertain")

    async def test_real_migration(self):
        self.db.close()
        (self.path / "repost.db").unlink()
        with sqlite3.connect(self.path / "repost.db") as old:
            old.executescript("""CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE events(ts REAL,kind TEXT,author TEXT,post_id TEXT,detail TEXT);""")
            old.executemany("insert into events values(?,'filtered','a','7','')", [(time.time(),)] * 15000)
        old.close()
        self.boot()
        self.assertEqual(self.one("select count(*) from events"), 1)
        with gzip.open(self.path / "repost.before-v3.db.gz") as f:
            raw = f.read()
        (self.path / "saved.db").write_bytes(raw)
        saved = sqlite3.connect(self.path / "saved.db")
        self.assertEqual(saved.execute("select count(*) from events").fetchone()[0], 15000)
        saved.close()

    async def test_rollback(self):
        db = sqlite3.connect(":memory:")
        db.executescript(
            "create table events(ts,kind,author,post_id,detail);insert into events values(1,'filtered','a',1,'');"
        )
        with self.assertRaises(sqlite3.Error):
            with db:
                db.execute("BEGIN IMMEDIATE")
                st.migrate(db)
        self.assertEqual(db.execute("select count(*) from events").fetchone()[0], 1)
        self.assertFalse(db.execute("select 1 from sqlite_master where name='events_new'").fetchone())
        db.close()

    async def test_daily_moscow_csv(self):
        import csv

        self.ingest()
        await self.e.send(self.bot, self.post())
        rows = list(csv.reader(st.daily(self.db).decode("utf-8-sig").splitlines(), delimiter=";"))
        self.assertEqual(len(rows), 31)
        self.assertEqual(rows[1][1], "1")
        self.assertTrue(all(len(r) == 11 for r in rows))
        self.assertNotIn("Chelsea news", str(rows))

    async def test_csv_send_private(self):
        self.bot.send_document = AsyncMock()
        await self.cmd("daily")
        self.assertEqual(self.bot.send_document.call_args.kwargs["chat_id"], 123)

    async def test_after_refusal(self):
        self.ingest()
        self.bot.send_message.side_effect = BadRequest("invalid")
        for _ in range(3):
            self.e.run("update posts set due=0")
            await self.run_one()
        self.assertIn("/why 1", await self.cmd("failed"))
        self.assertIn("Возвращено", await self.cmd("retry", "1"))
        self.bot.send_message.side_effect = None
        await self.run_one()
        self.assertEqual(self.state(), "sent")
        self.assertNotIn("Возвращено", await self.cmd("retry", "1"))

    async def test_never_retry_uncertain(self):
        self.ingest()
        self.bot.send_message.side_effect = TimedOut()
        await self.e.send(self.bot, self.post())
        self.assertNotIn("Возвращено", await self.cmd("retry", "1"))
        self.assertEqual(self.state(), "uncertain")

    async def test_queued_author_blocked(self):
        self.ingest()
        await self.cmd("block", "news")
        self.assertFalse(await self.e.send(self.bot, self.post()))
        self.assertEqual(self.state(), "blocked")
        self.bot.send_message.assert_not_called()

    async def test_middle_of_multipart(self):
        self.ingest(text="Chelsea " + "🟦 hello " * 1500)
        self.bot.send_message.side_effect = [None, BadRequest("bad part")]
        with self.assertRaises(BadRequest):
            await self.e.send(self.bot, self.post())
        self.assertEqual(self.one("SELECT next_part FROM x_outbox"), 1)
        self.db.close()
        self.boot()
        self.bot.send_message.side_effect = None
        await self.e.send(self.bot, self.post())
        self.assertEqual(self.state(), "sent")
        self.assertEqual(
            sum(call.kwargs["text"].startswith("Chelsea") for call in self.bot.send_message.await_args_list),
            1,
        )

    async def test_large_load(self):
        w = Wire(1005)
        for _ in range(15):
            await self.fetch(w)
        self.assertEqual(self.one("select count(*) from posts"), 1005)
        self.assertFalse(self.e.feed.state["jobs"])

    async def test_unchanged_timeline_cheap(self):
        w = Wire(100)
        await self.fetch(w)
        w.calls.clear()
        for _ in range(3):
            await self.fetch(w)
        self.assertEqual(w.calls, ["head"] * 3)

    async def test_ad_alert_throttled(self):
        self.ingest(text="Chelsea shop now")
        self.e.fetch = AsyncMock()
        for _ in range(2):
            self.e.due = 0
            task = asyncio.create_task(self.e.poll(self.bot))
            await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.bot.send_message.assert_awaited_once()

    async def test_old_official_queue_preserved(self):
        self.e.run("INSERT INTO official_posts VALUES('url','sent','body')")
        self.e.run("INSERT INTO official_outbox VALUES('url','url',86,'[]','[]',1,'sent',0,NULL,1)")
        self.e.run("INSERT INTO official_posts VALUES('partial','pending','body')")
        self.e.run("INSERT INTO official_outbox VALUES('partial','url',86,'[]','[]',1,'pending',0,NULL,1)")
        st.maintain(self.db, self.path, time.time() + st.CYCLE + 2)
        self.assertEqual(self.one("SELECT count(*) FROM official_posts"), 2)
        self.assertIsNone(self.one("SELECT payload FROM official_posts WHERE url='url'"))
        self.assertEqual(self.one("SELECT next_part FROM official_outbox WHERE url='partial'"), 1)

    async def test_idle_maintenance(self):
        self.e.run("UPDATE settings SET value='1' where key='last_cleanup'")
        self.e.run("INSERT INTO events VALUES(1,'error','X','12','sample')")
        await asyncio.to_thread(st.periodic, self.path)
        self.assertEqual(self.one("select count(*) from events"), 0)
        self.assertEqual(self.one("pragma integrity_check"), "ok")

    async def test_no_credentials_in_daily(self):
        self.e.event("error", "X", "999", "DO_NOT_EXPORT")
        self.assertNotIn(b"DO_NOT_EXPORT", st.daily(self.db))

    async def test_real_telegram_handlers_build(self):
        from telegram.ext import Application

        with (
            patch.dict(os.environ, {"BOT_TOKEN": "1000000000:TEST_ONLY_FAKE_TOKEN"}),
            patch.object(Application, "run_polling", autospec=True) as runner,
        ):
            main.main()
            app = runner.call_args.args[0]
            self.assertTrue({"why", "retry", "daily", "db", "adtest"}.issubset(app.handlers[0][0].commands))
            await app.post_shutdown(app)

    async def test_lifecycle_and_poll(self):
        app = NS(bot=self.bot)
        app.bot.set_my_commands = AsyncMock()
        self.e.api.pool.add_account_cookies = AsyncMock()
        with (
            patch.dict(os.environ, {"X_USERNAME": "sample", "X_CT0": "dummy", "X_AUTH_TOKEN": "dummy"}),
            patch("twscrape.api.QueueClient", return_value=Wire(10)),
        ):
            await self.e.start(app)
            for _ in range(100):
                if self.bot.send_message.await_count:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(all(not task.done() for task in self.e.tasks))
            self.assertEqual(self.one("SELECT count(*) FROM posts"), 10)
            self.assertEqual(self.bot.send_message.call_args.kwargs["message_thread_id"], 28)
            await self.e.stop(app)
            self.assertTrue(all(task.done() for task in self.e.tasks))

    async def test_real_ad_buttons(self):
        ctx = NS(user_data={}, bot=self.bot)
        u = NS(
            effective_user=NS(id=123),
            effective_chat=NS(type="private"),
            callback_query=NS(answer=AsyncMock(), message=NS(reply_text=self.reply), data="adoff"),
        )
        await self.e.panel(u, ctx)
        self.assertEqual(self.e.ad_mode(), "off")
        u.callback_query.data = "adsoft"
        await self.e.panel(u, ctx)
        self.assertEqual(self.e.ad_mode(), "soft")
        u.callback_query.data = "why"
        await self.e.panel(u, ctx)
        self.assertEqual(ctx.user_data.get("panel_action"), "why")
        self.ingest(825, "Weather forecast")
        u.message = NS(text="https://x.com/club/status/825", reply_text=self.reply)
        await self.e.panel_input(u, ctx)
        self.assertIn("ключевые слова", self.reply.call_args.args[0])

    async def test_legacy_snapshot_wal(self):
        a = sqlite3.connect(self.path / "wal.db")
        a.execute("pragma journal_mode=WAL")
        a.execute("create table data(id)")
        a.execute("insert into data values(42)")
        a.commit()
        self.assertTrue((self.path / "wal.db-wal").exists())
        st.snapshot(a, self.path)
        a.close()
        (self.path / "restored.db").write_bytes(
            gzip.decompress((self.path / "repost.before-v3.db.gz").read_bytes())
        )
        b = sqlite3.connect(self.path / "restored.db")
        self.assertEqual(b.execute("select * from data").fetchall(), [(42,)])
        b.close()

    async def test_no_disk_no_mutation(self):
        with patch("storage.shutil.disk_usage", return_value=NS(free=0)):
            with self.assertRaises(OSError):
                st.snapshot(self.db, self.path)
        self.assertFalse((self.path / "repost.before-v3.db.gz").exists())
        self.assertEqual(self.one("pragma integrity_check"), "ok")


class AdTests(unittest.TestCase):
    def test_promos(self):
        for text in [
            "Chelsea win a signed shirt, follow us to enter",
            "Use promo code BLUE",
            "Buy your shirt now",
            "Chelsea bet365 odds",
            "Это промокод на фрибет",
            "Chelsea #ad",
            "Paid partnership with ABC",
            "Join our VIP group",
            "https://bet365.com/a",
            "https://store.example.com/?aff_id=1",
            "Sh​op now",
        ]:
            with self.subTest(text=text):
                self.assertEqual(antiads(text)[0], "review")

    def test_football(self):
        for text in [
            "Chelsea sign up academy defender",
            "Chelsea have announced Betano as a sponsor",
            "Chelsea have a free kick",
            "Chelsea shop closed for renovation",
            "https://notbet365.com",
            "Chelsea #advice",
            "Chelsea odds to win the league",
            "A giveaway by the goalkeeper",
        ]:
            with self.subTest(text=text):
                self.assertEqual(antiads(text)[0], "allow")

    def test_ambiguous(self):
        self.assertEqual(
            antiads(
                "Chelsea are playing in Manchester on Sunday.\n\nShop now and read the manager interview."
            )[0],
            "review",
        )

    def test_domain_validation(self):
        with self.assertRaises(ValueError):
            rule("domain", "a.example/path")
        self.assertEqual(rule("domain", "https://www.example.org/"), "example.org")
