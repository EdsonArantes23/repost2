"""Transactional migration, bounded operational history and diagnostics."""

import asyncio
import gzip
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from statistics import median

DAY = 86400
CYCLE = 3 * DAY
MIB = 1024**2
REPEAT = "('filtered','blocked','duplicate','too_old','before_start')"
ERROR = "('error','media_error','uncertain','source_error','route_login','blocked_source')"
log = logging.getLogger("storage")


def get(db, key, default=""):
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))


def size(db):
    return db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]


def verify(db):
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise sqlite3.DatabaseError("Не пройдена проверка целостности SQLite")


def snapshot(db, folder):
    """SQLite backup includes committed WAL pages. Never copy the live file directly."""
    verify(db)
    if shutil.disk_usage(folder).free < size(db) * 2 + 8 * MIB:
        raise OSError("Недостаточно места для резервной копии и миграции")
    dest = folder / "repost.before-v3.db.gz"
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        raw = Path(tmp) / "snapshot.db"
        backup = sqlite3.connect(raw)
        try:
            db.backup(backup)
            verify(backup)
        finally:
            backup.close()
        packed = Path(tmp) / "snapshot.gz"
        with raw.open("rb") as src, gzip.open(packed, "wb", compresslevel=1) as out:
            shutil.copyfileobj(src, out)
        with gzip.open(packed, "rb") as check:
            if sum(len(chunk) for chunk in iter(lambda: check.read(MIB), b"")) != raw.stat().st_size:
                raise OSError("Неполная резервная копия")
        os.chmod(packed, 0o600)
        os.replace(packed, dest)


def migrate(db):
    # All DDL in a single explicit transaction. Avoid executescript's implicit commit.
    db.execute("CREATE TABLE events_new(ts REAL,kind TEXT,author TEXT,post_id TEXT,detail TEXT)")
    db.execute(f"""INSERT INTO events_new SELECT * FROM events WHERE kind NOT IN {REPEAT}
        OR kind IS NULL OR coalesce(post_id,'')=''""")
    db.execute(f"""INSERT INTO events_new SELECT * FROM events WHERE rowid IN
        (SELECT max(rowid) FROM events WHERE kind IN {REPEAT} AND post_id<>''
        GROUP BY kind,post_id)""")
    db.execute("DROP TABLE events")
    db.execute("ALTER TABLE events_new RENAME TO events")
    db.execute("CREATE INDEX events_ts ON events(ts)")
    db.execute("CREATE INDEX event_post ON events(post_id,ts)")
    db.execute(
        f"CREATE UNIQUE INDEX one_event ON events(kind,post_id) WHERE kind IN {REPEAT} AND post_id<>''"
    )
    db.execute("CREATE INDEX post_queue ON posts(state,created)")
    db.execute("CREATE INDEX post_sent ON posts(sent_at)")
    db.execute("CREATE TABLE post_archive(id TEXT PRIMARY KEY, state TEXT NOT NULL) WITHOUT ROWID")
    db.execute("CREATE TABLE ad_rules(kind TEXT, value TEXT, PRIMARY KEY(kind,value)) WITHOUT ROWID")
    db.execute("CREATE TABLE x_failures(id TEXT PRIMARY KEY, n INTEGER NOT NULL)")
    put(db, "storage_v3", 1)


def clean(db, now):
    # Keep metrics separately queryable, retain IDs forever, never touch live/ambiguous jobs.
    month, errors = now - 30 * DAY, now - 14 * DAY
    db.execute(f"DELETE FROM events WHERE ts<? OR (ts<? AND kind IN {ERROR})", (month, errors))
    db.execute(
        """DELETE FROM official_log WHERE ts < CASE
        WHEN kind='sent' THEN ? WHEN kind IN ('http','source_ok','discovery','startup') THEN ?
        ELSE ? END""",
        (month, now - CYCLE, errors),
    )
    db.execute(
        """INSERT OR IGNORE INTO post_archive
        SELECT id,state FROM posts WHERE state IN ('sent','expired','ad_skipped')
        AND coalesce(sent_at,created)<? AND NOT EXISTS
        (SELECT 1 FROM x_outbox o WHERE o.id=posts.id AND o.state IN ('sending','uncertain'))""",
        (month,),
    )
    for table in ("ad_review", "x_outbox", "x_failures"):
        db.execute(
            f"DELETE FROM {table} WHERE id IN (SELECT id FROM posts JOIN post_archive USING(id) WHERE posts.state=post_archive.state)"
        )
    db.execute(
        "DELETE FROM posts WHERE state IN ('sent','expired','ad_skipped') AND id IN (SELECT id FROM post_archive)"
    )
    db.execute(
        """CREATE TEMP TABLE stale AS SELECT url FROM official_outbox
        WHERE state='sent' AND updated<? AND url IN (SELECT url FROM official_posts WHERE state='sent')""",
        (month,),
    )
    db.execute("UPDATE official_posts SET payload=NULL WHERE url IN (SELECT url FROM stale)")
    db.execute("DELETE FROM official_outbox WHERE url IN (SELECT url FROM stale)")
    db.execute(
        "DELETE FROM official_work WHERE last_seen<? AND url IN (SELECT url FROM official_posts WHERE state NOT IN ('pending','uncertain'))",
        (month,),
    )
    db.execute("DROP TABLE stale")
    put(db, "last_cleanup", now)


def maintain(db, folder, now=None):
    now = time.time() if now is None else now
    first = not get(db, "storage_v3")
    due = first or now >= float(get(db, "last_cleanup", 0)) + CYCLE
    if not due and not get(db, "vacuum_pending"):
        return False
    before = size(db)
    if due:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if first:
                migrate(db)
            clean(db, now)
            if first:
                put(db, "initial_size", before)
            free = (
                db.execute("PRAGMA freelist_count").fetchone()[0]
                * db.execute("PRAGMA page_size").fetchone()[0]
            )
            if free >= (MIB if first else 8 * MIB) and free >= before * 0.20:
                put(db, "vacuum_pending", 1)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if get(db, "vacuum_pending") and shutil.disk_usage(folder).free > 2 * size(db) + 8 * MIB:
        db.execute("VACUUM")
        verify(db)
        with db:
            db.execute("DELETE FROM settings WHERE key='vacuum_pending'")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    log.info("BLUECORE storage %.2f -> %.2f MiB", before / MIB, size(db) / MIB)
    return True


def periodic(folder):
    db = sqlite3.connect(folder / "repost.db", timeout=10)
    try:
        maintain(db, folder)
    finally:
        db.close()


async def maintenance_loop(engine):
    while True:
        wait = float(get(engine.db, "last_cleanup", 0)) + CYCLE - time.time()
        await asyncio.sleep(max(1, min(3600, wait)))
        try:
            if time.time() >= float(get(engine.db, "last_cleanup", 0)) + CYCLE or get(
                engine.db, "vacuum_pending"
            ):
                await asyncio.to_thread(periodic, engine.path)
        except Exception:
            log.exception("Maintenance failed, next attempt in one hour")
            await asyncio.sleep(3600)


def msk(ts):
    return time.strftime("%d.%m.%Y %H:%M", time.gmtime(float(ts) + 10800)) if ts else "—"


def report(e):
    db = e.db
    last = float(get(db, "last_cleanup", 0))
    lines = [
        "🗄 BLUECORE 3.0 • SQLite",
        f"Основной файл {size(db) / MIB:.2f} МиБ",
        f"При установке {int(get(db, 'initial_size', 0)) / MIB:.2f} МиБ",
    ]
    for name in ("repost.db-wal", "repost.before-v3.db.gz"):
        p = e.path / name
        if p.exists():
            lines.append(f"{name}  {p.stat().st_size / MIB:.2f} МиБ")
    try:
        for t, n in db.execute("""SELECT s.tbl_name,sum(d.pgsize) FROM dbstat d JOIN sqlite_master s
                  ON d.name=s.name GROUP BY s.tbl_name ORDER BY 2 DESC LIMIT 8"""):
            lines.append(f"{t}  {n / MIB:.2f} МиБ")
    except sqlite3.Error:
        lines.append("Разбивка по таблицам недоступна")
    lines.extend(
        [
            f"Очистка {msk(last)} МСК",
            f"Следующая {msk(last + CYCLE)} МСК",
            "Ошибки 14 дней • статистика 30 дней • цикл 72 часа",
        ]
    )
    if get(db, "vacuum_pending"):
        lines.append("Сжатие ожидает свободного места или снятия блокировки")
    return "\n".join(lines)


def stats(db, days):
    cutoff = time.time() - days * DAY
    delays = sorted(
        max(0, r[0])
        for r in db.execute(
            "SELECT sent_at-created FROM posts WHERE state='sent' AND sent_at>=? AND created IS NOT NULL",
            (cutoff,),
        )
    )
    events = dict(db.execute("SELECT kind,count(*) FROM events WHERE ts>=? GROUP BY kind", (cutoff,)))
    lines = [
        f"📊 Последние {days} сут. • X",
        f"Отправлено {len(delays)}",
        f"Без ключевых слов {events.get('filtered', 0)} • блок {events.get('blocked', 0)}",
        f"Повторно встречены {events.get('duplicate', 0)} • истекли {events.get('expired', 0)}",
        f"Реклама • признаки {events.get('ad_review', 0)} • предложена очистка {events.get('ad_clean', 0)}",
    ]
    if delays:
        lines.append(
            f"Задержка, с • средняя {sum(delays) / len(delays):.1f} • медиана {median(delays):.1f} • 95% до {delays[(95 * len(delays) - 1) // 100]:.1f}"
        )
    lines.append(
        f"Ошибок X и Telegram за {min(days, 14)} сут. • "
        + str(
            db.execute(
                "SELECT count(*) FROM events WHERE kind='error' AND ts>=?",
                (time.time() - min(days, 14) * DAY,),
            ).fetchone()[0]
        )
    )
    lines.append(
        "Официальный сайт • отправлено "
        + str(
            db.execute("SELECT count(*) FROM official_log WHERE kind='sent' AND ts>=?", (cutoff,)).fetchone()[
                0
            ]
        )
    )
    return "\n".join(lines)


def daily(db):
    """Last 30 calendar days in Moscow, no post bodies, tokens or user identifiers."""
    import csv
    import io
    from datetime import date, timedelta

    result = io.StringIO()
    writer = csv.writer(result, delimiter=";")
    writer.writerow(
        [
            "Дата МСК",
            "Отправлено X",
            "Официальный сайт",
            "Фильтр",
            "Блокировки",
            "Повторные ID",
            "Признаки рекламы",
            "Истекли",
            "Средняя задержка, с",
            "Медиана, с",
            "95-й процентиль, с",
        ]
    )
    today = int((time.time() + 10800) // DAY)
    floor = (today - 29) * DAY - 10800
    events = {
        (d, k): n
        for d, k, n in db.execute(
            "SELECT CAST((ts+10800)/86400 AS INT),kind,count(*) FROM events WHERE ts>=? GROUP BY 1,2",
            (floor,),
        )
    }
    official = dict(
        db.execute(
            "SELECT CAST((ts+10800)/86400 AS INT),count(*) FROM official_log WHERE ts>=? AND kind='sent' GROUP BY 1",
            (floor,),
        )
    )
    delay = {}
    for t, seconds in db.execute(
        "SELECT sent_at,sent_at-created FROM posts WHERE sent_at>=? AND state='sent' ORDER BY 2", (floor,)
    ):
        delay.setdefault(int((t + 10800) // DAY), []).append(max(0, seconds or 0))
    for day in range(today, today - 30, -1):
        times = delay.get(day, [])

        def count(kind):
            return events.get((day, kind), 0)

        metrics = (
            [sum(times) / len(times), median(times), times[(len(times) * 95 - 1) // 100]] if times else []
        )
        writer.writerow(
            [
                (date(1970, 1, 1) + timedelta(days=day)).isoformat(),
                len(times),
                official.get(day, 0),
                count("filtered"),
                count("blocked"),
                count("duplicate"),
                count("ad_review") + count("ad_clean"),
                count("expired"),
                *([f"{v:.1f}".replace(".", ",") for v in metrics] if times else [""] * 3),
            ]
        )
    return result.getvalue().encode("utf-8-sig")
