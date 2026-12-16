from io import BytesIO
import asyncio, os, re, sqlite3, time, logging, json, unicodedata
from pathlib import Path
from html import escape, unescape
from urllib.parse import urlsplit
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InputMediaPhoto,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
)
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters
from telegram.error import RetryAfter, TelegramError, BadRequest, Forbidden, InvalidToken, ChatMigrated
import httpx
from datetime import timedelta
from twscrape import API
from official import Official

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
for name in ("httpx", "httpcore", "twscrape"):
    logging.getLogger(name).setLevel(logging.WARNING)
log = logging.getLogger("repost")


def env(name):
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


def x_cookies():
    cookies = {}
    for key, name in (("auth_token", "X_AUTH_TOKEN"), ("ct0", "X_CT0")):
        value = env(name).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1].strip()
        if not value or any(c.isspace() or c in ';:="' for c in value) or "'" in value:
            raise RuntimeError(f"Invalid {name}: enter only the cookie value, without its name")
        cookies[key] = value
    return json.dumps(cookies)


import storage
from antiads import antiads, rule
from diagnostics import LINK, why
from xfeed import Feed

# Remove only short URLs positively associated with photos included in this post.
_TCO = re.compile(r"(?<![\w/=?&])https?://t\.co/[A-Za-z0-9]+(?![A-Za-z0-9_/?#=&%-])", re.I)


def _field(obj, *names):
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value:
            return value
    return None


def photo_short_links(tweet, photos):
    """Use X media metadata; never guess from URL position or resolve redirects."""
    media = getattr(tweet, "media", None)
    selected = list(photos[:10])
    if not selected:
        return []
    candidates = set()
    protected = set()
    for photo in getattr(media, "photos", []) or []:
        if getattr(photo, "url", None) not in selected:
            continue
        for key in (
            "shortUrl",
            "shortURL",
            "short_url",
            "urlShort",
            "url_short",
            "tcourl",
            "tcoUrl",
            "tco_url",
        ):
            short = _field(photo, key)
            if isinstance(short, str) and _TCO.fullmatch(short):
                candidates.add(short)
    for link in getattr(tweet, "links", []) or []:
        short = _field(link, "tcourl", "tcoUrl", "tco_url", "shortUrl", "short_url")
        expanded = _field(link, "expandedUrl", "expanded_url", "url")
        if not isinstance(short, str) or not _TCO.fullmatch(short):
            continue
        if not isinstance(expanded, str):
            continue
        try:
            parsed = urlsplit(expanded)
            path = re.fullmatch(r"/[^/]+/status/(\d+)/photo/([1-9]\d*)/?", parsed.path)
            own_photo = (
                parsed.scheme in ("http", "https")
                and parsed.hostname in ("x.com", "www.x.com", "twitter.com", "www.twitter.com")
                and path
                and path[1] == str(_field(tweet, "id", "id_str"))
                and int(path[2]) <= len(selected)
            )
        except ValueError:
            own_photo = False
        if own_photo or expanded in selected:
            candidates.add(short)
        else:
            protected.add(short)
    return sorted(candidates - protected)


def clean_photo_links(text, links):
    if not links:
        return text
    links = set(links)
    # Remove surrounding horizontal whitespace only; keep paragraph breaks,
    # hashtags, mentions, punctuation and all other links intact.
    lines = []
    for line in text.split("\n"):
        cleaned = _TCO.sub(lambda m: "" if m.group() in links else m.group(), line)
        if cleaned != line:
            cleaned = cleaned.rstrip(" \t")
            if not cleaned.strip():
                continue
        lines.append(cleaned)
    return "\n".join(lines) if any(_TCO.fullmatch(v) and v in text for v in links) else text


# Keep the original video accessible in X; no MP4 downloading or redirects.
def _single_video_short_links(tweet):
    media = _field(tweet, "media")
    result = []
    links = _field(tweet, "links") or []
    short_keys = ("shortUrl", "shortURL", "short_url", "urlShort", "url_short", "tcourl", "tcoUrl", "tco_url")
    for kind, items in [
        ("video", _field(media, "videos")),
        ("gif", _field(media, "animated", "gifs", "animatedGifs", "animated_gifs")),
    ]:
        if not items:
            continue
        for item in items:
            short = _field(item, *short_keys)
            expanded = _field(item, "expandedUrl", "expanded_url")
            if not isinstance(short, str) or not _TCO.fullmatch(short):
                short = None
                for link in links:
                    candidate = _field(link, *short_keys)
                    dest = _field(link, "expandedUrl", "expanded_url", "url")
                    if (
                        isinstance(candidate, str)
                        and _TCO.fullmatch(candidate)
                        and expanded
                        and dest == expanded
                    ):
                        short = candidate
                        break
            if short:
                # Explicit external destinations override ambiguous media metadata.
                for link in links:
                    if _field(link, *short_keys) != short:
                        continue
                    dest = _field(link, "expandedUrl", "expanded_url", "url")
                    if dest and dest != expanded:
                        try:
                            parsed = urlsplit(dest)
                            own = parsed.hostname in (
                                "x.com",
                                "www.x.com",
                                "twitter.com",
                                "www.twitter.com",
                            ) and re.fullmatch(
                                r"/[^/]+/status/"
                                + re.escape(str(_field(tweet, "id", "id_str")))
                                + r"(?:/video/\d+)?/?",
                                parsed.path,
                            )
                        except (ValueError, TypeError):
                            own = False
                        if not own:
                            short = None
                            break
            entry = {"kind": kind, "short": short}
            if entry not in result:
                result.append(entry)
    # Some responses include only URL entities, not short URLs on media objects.
    # Associate only explicit video paths belonging to this exact tweet.
    if len(result) == 1 and not result[0]["short"]:
        matched = []
        for link in links:
            short = _field(link, *short_keys)
            dest = _field(link, "expandedUrl", "expanded_url", "url")
            if not isinstance(short, str) or not _TCO.fullmatch(short) or not isinstance(dest, str):
                continue
            try:
                u = urlsplit(dest)
                if u.hostname in ("x.com", "www.x.com", "twitter.com", "www.twitter.com") and re.fullmatch(
                    r"/[^/]+/status/" + re.escape(str(_field(tweet, "id", "id_str"))) + r"/video/1/?", u.path
                ):
                    matched.append(short)
            except ValueError:
                pass
        if len(set(matched)) == 1:
            result[0]["short"] = matched[0]
    return result


def video_short_links(tweet):
    present = set(_TCO.findall(_field(tweet, "rawContent", "raw_content") or ""))
    external = {e["short"] for e in external_short_links(tweet)}
    result = []
    seen = set()
    pending = [(tweet, False)]
    while pending and len(seen) < 8:
        node, quoted = pending.pop(0)
        if id(node) in seen:
            continue
        seen.add(id(node))
        node_id = _field(node, "id", "id_str")
        user = _field(node, "user")
        username = _field(user, "username")
        url = _field(node, "url")
        if not url and username and node_id:
            url = f"https://x.com/{username}/status/{node_id}"
        for entry in _single_video_short_links(node):
            short = entry["short"]
            if short in external:
                short = None
            if short not in present:
                short = None
            # A quote is not necessarily the actual media of the outer post.
            if quoted and not short:
                continue
            item = dict(kind=entry["kind"], short=short, target=url, tweet_id=str(node_id or ""))
            if item not in result:
                result.append(item)
        for keys, is_quote in [
            (("retweetedTweet", "retweeted_tweet"), quoted),
            (("quotedTweet", "quoted_tweet"), True),
        ]:
            child = _field(node, *keys)
            if child is not None:
                pending.append((child, is_quote))
    # Prefer a confirmed short link over a duplicate generic media fallback.
    specific = {e["kind"] for e in result if e["short"]}
    return [e for e in result if e["short"] or e["kind"] not in specific]


def video_status_destination(dest):
    try:
        u = urlsplit(dest)
        if (
            u.scheme in ("http", "https")
            and u.hostname in ("x.com", "www.x.com", "twitter.com", "www.twitter.com")
            and not u.username
            and not u.password
        ):
            m = re.fullmatch(r"/[^/]+/status/(\d+)/video/[1-9]\d*/?", u.path)
            if m:
                return m[1]
    except (TypeError, ValueError):
        pass
    return None


def article_link_label(url):
    domain = (urlsplit(url).hostname or "").lower().rstrip(".").removeprefix("www.")
    sites = {
        "dailymail.co.uk": "Daily Mail",
        "dailymail.com": "Daily Mail",
        "mailonline.com": "Daily Mail",
        "theathletic.com": "The Athletic",
        "theathletic.co.uk": "The Athletic",
        "nytimes.com": "The New York Times",
        "bbc.co.uk": "BBC Sport",
        "bbc.com": "BBC Sport",
        "skysports.com": "Sky Sports",
        "theguardian.com": "The Guardian",
        "telegraph.co.uk": "The Telegraph",
        "espn.com": "ESPN",
        "espn.co.uk": "ESPN",
        "fabrizioromano.com": "Fabrizio Romano",
        "chelseafc.com": "Chelsea FC",
        "football.london": "Football London",
        "talksport.com": "talkSPORT",
        "independent.co.uk": "The Independent",
        "standard.co.uk": "Evening Standard",
        "mirror.co.uk": "Daily Mirror",
        "goal.com": "GOAL",
        "reuters.com": "Reuters",
        "transfermarkt.com": "Transfermarkt",
        "transfermarkt.co.uk": "Transfermarkt",
        "roundtable.io": "Roundtable",
        "premierleague.com": "Premier League",
        "uefa.com": "UEFA",
        "fifa.com": "FIFA",
    }
    parsed = urlsplit(url)
    if (domain == "nytimes.com" or domain.endswith(".nytimes.com")) and parsed.path.startswith("/athletic/"):
        name = "The Athletic"
    else:
        name = next(
            (name for host, name in sites.items() if domain == host or domain.endswith("." + host)), domain
        )
    return "📰 Read article — " + name


def external_destination(dest):
    if not isinstance(dest, str) or not dest or any(c.isspace() or ord(c) < 32 for c in dest):
        return False
    try:
        u = urlsplit(dest)
        host = (u.hostname or "").lower().rstrip(".")
        return (
            u.scheme in ("http", "https")
            and "." in host
            and not u.username
            and not u.password
            and u.port in (None, 80, 443)
            and not any(
                host == h or host.endswith("." + h) for h in ("x.com", "twitter.com", "t.co", "twimg.com")
            )
        )
    except ValueError:
        return False


def external_short_links(tweet):
    """Use matching URL entities in the post and embedded original/quote."""
    present = {m.group() for m in _TCO.finditer(_field(tweet, "rawContent", "raw_content") or "")}
    found = {}
    visited = set()
    pending = [tweet]
    while pending and len(visited) < 8:
        node = pending.pop(0)
        if id(node) in visited:
            continue
        visited.add(id(node))
        for link in _field(node, "links") or []:
            short = _field(link, "tcourl", "tcoUrl", "tco_url", "shortUrl", "short_url")
            dest = _field(link, "expandedUrl", "expanded_url", "url")
            if (
                isinstance(short, str)
                and short in present
                and isinstance(dest, str)
                and not _TCO.fullmatch(dest)
            ):
                found.setdefault(short, set()).add(dest)
        for key in ("retweetedTweet", "retweeted_tweet", "quotedTweet", "quoted_tweet"):
            child = _field(node, key)
            if child is not None:
                pending.append(child)
        # Card data is usable only when explicitly paired with the same short URL.
        card = _field(node, "card")
        short = _field(card, "tcourl", "tcoUrl", "shortUrl", "short_url", "url")
        dest = _field(card, "expandedUrl", "expanded_url", "destinationUrl", "destination_url")
        if isinstance(short, str) and short in present and isinstance(dest, str) and not _TCO.fullmatch(dest):
            found.setdefault(short, set()).add(dest)
    return [
        dict(short=short, url=dest, label=article_link_label(dest))
        for short, values in found.items()
        if len(values) == 1
        for dest in values
        if external_destination(dest)
    ]


# Resolve only the first redirect from the fixed public t.co host. Never visit
# the destination website, send X cookies, or download external page content.
_TCO_CACHE = {}
_TCO_LOCK = asyncio.Semaphore(4)


async def resolve_external_short(short, client, allow_video=False):
    if not isinstance(short, str) or not _TCO.fullmatch(short):
        return None
    key = "https://t.co/" + short.rsplit("/", 1)[1]
    cache_key = (key, allow_video)
    cached = _TCO_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    dest = None
    try:
        async with _TCO_LOCK:
            async with client.stream("GET", key, follow_redirects=False) as response:
                location = response.headers.get("location", "")
                if response.status_code in (301, 302, 303, 307, 308) and (
                    external_destination(location) or (allow_video and video_status_destination(location))
                ):
                    dest = location
    except (httpx.HTTPError, ValueError):
        pass
    if len(_TCO_CACHE) >= 2048:
        _TCO_CACHE.pop(next(iter(_TCO_CACHE)))
    _TCO_CACHE[cache_key] = (time.monotonic() + (86400 if dest else 300), dest)
    return dest


async def enrich_external_links(d):
    entries = list(d.get("external_links") or [])
    known = {e.get("short") for e in entries}
    known.update(d.get("photo_links") or [])
    known.update(e.get("short") for e in d.get("video_links") or [])
    shorts = list(dict.fromkeys(m.group() for m in _TCO.finditer(d["text"]) if m.group() not in known))[:6]
    if not shorts:
        return
    try:
        async with asyncio.timeout(4):
            async with httpx.AsyncClient(timeout=2, follow_redirects=False, trust_env=False) as client:
                results = await asyncio.gather(
                    *(resolve_external_short(short, client, True) for short in shorts)
                )
        for short, dest in zip(shorts, results):
            if not dest:
                continue
            if external_destination(dest):
                entries.append(dict(short=short, url=dest, label=article_link_label(dest)))
                continue
            video_id = video_status_destination(dest)
            if not video_id:
                continue
            videos = d.setdefault("video_links", [])
            matching = [e for e in videos if e.get("tweet_id") == video_id and not e.get("short")]
            if matching:
                matching[0]["short"] = short
            elif not any(e.get("short") == short for e in videos):
                # Explicit X video path is positive evidence even if the embedded tweet was unavailable.
                videos.append(dict(kind="video", short=short, target=dest, tweet_id=video_id))
        d["external_links"] = entries
    except TimeoutError:
        pass


def format_video_links(text, entries, original_url, external_entries=()):
    rows = []
    remove = set()
    present = {m.group() for m in _TCO.finditer(text)}
    for entry in entries or []:
        kind = entry.get("kind")
        if kind not in ("video", "gif"):
            continue
        short = entry.get("short")
        # Do not recreate links removed by AntiAds, or remove unknown URLs.
        if short and short not in present:
            continue
        if isinstance(short, str) and _TCO.fullmatch(short):
            remove.add(short)
            url = short
        else:
            url = entry.get("target") or original_url
        pair = ("🎬 Watch video" if kind == "video" else "🎞 Watch GIF", url)
        if pair not in rows:
            rows.append(pair)
    for entry in external_entries or []:
        short = entry.get("short")
        if short not in present or short in remove:
            continue
        url, label = entry.get("url"), entry.get("label")
        if not external_destination(url) or not isinstance(label, str):
            continue
        remove.add(short)
        pair = (article_link_label(url), url)
        if pair not in rows:
            rows.append(pair)
    body = clean_photo_links(text, remove)
    if not rows:
        return body, "", ""
    plain = ("\n\n" if body.strip() else "") + "\n".join(label for label, url in rows)
    html = ("\n\n" if body.strip() else "") + "\n".join(
        f'<a href="{escape(url, quote=True)}">{escape(label)}</a>' for label, url in rows
    )
    return body, plain, html


# Match only in raw X post text, never in the generated HTML footer.
_X_TOKEN = re.compile(
    r"(?i:https?://|www\.)[^\s<>]+"
    r"|(?<![\w@/])@(?P<handle>[A-Za-z0-9_]{1,15})(?![\w@])"
)


def profile_names(tweet):
    names = {}
    pending = [tweet]
    seen = set()
    while pending and len(seen) < 10:
        node = pending.pop(0)
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        for user in [_field(node, 'user'), *(_field(node, 'mentionedUsers', 'mentioned_users') or [])]:
            handle = _field(user, 'username', 'screen_name')
            label = _field(user, 'displayname', 'displayName', 'name')
            if handle and label and label.strip():
                names.setdefault(handle.lower(), ' '.join(label.split()))
        pending.extend([_field(node, 'retweetedTweet'), _field(node, 'quotedTweet')])
    return names


def decode_x_text(value):
    # Decode complete entities once before escaping for Telegram HTML.
    # Avoid interpreting fragments in URLs such as &notebook= or &copy=.
    return re.sub(r"&(?:#[0-9]{1,8}|#[xX][0-9a-fA-F]{1,8}|amp|AMP|lt|LT|gt|GT|quot|QUOT|apos|nbsp);",
                  lambda m: unescape(m.group()), value)


def x_labels(text, names):
    # Work in visible characters before calculating Telegram caption and chunk lengths.
    pieces, links = [], {}
    pos = size = 0
    for m in _X_TOKEN.finditer(text):
        handle = m.group('handle')
        if not handle:
            continue
        prefix = text[pos:m.start()]
        pieces.append(prefix)
        size += len(prefix)
        label = '𝕏 ' + (names.get(handle.lower()) or handle)
        links[(size, size+len(label))] = handle
        pieces.append(label)
        size += len(label)
        pos = m.end()
    pieces.append(text[pos:])
    return ''.join(pieces), links


def x_body_html(text, spans, offset=0):
    chunks = []
    pos = 0
    for (start, end), handle in spans.items():
        if start >= offset + len(text):
            break
        if start < offset or end > offset + len(text):
            continue
        a, b = start - offset, end - offset
        chunks.append(escape(text[pos:a]))
        chunks.append(f'<a href="https://x.com/{handle}">𝕏 <b>{escape(text[a+2:b])}</b></a>')
        pos = b
    chunks.append(escape(text[pos:]))
    return "".join(chunks)


def keyword_key(value):
    """Case-insensitive Latin accent folding, without changing other scripts."""
    result = []
    latin = False
    for ch in unicodedata.normalize("NFD", value.casefold()):
        if unicodedata.category(ch).startswith("M"):
            if not latin:
                result.append(ch)
        else:
            latin = unicodedata.name(ch, "").startswith("LATIN ")
            result.append(ch)
    return " ".join(unicodedata.normalize("NFC", "".join(result)).split())


def keyword_hits(text, words):
    normalized = keyword_key(text)
    hits = []
    seen = set()
    for word in words:
        key = keyword_key(word)
        if key and key not in seen and re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", normalized):
            hits.append(word)
            seen.add(key)
    return hits


def change_keywords(db, values, remove=False):
    """Retain spelling in the database; compare both old and new entries by key."""
    count = 0
    with db:
        existing = {}
        for (word,) in db.execute("SELECT word FROM words"):
            existing.setdefault(keyword_key(word), []).append(word)
        for value in values:
            word = value.strip().lower()
            key = keyword_key(word)
            if not key:
                continue
            if remove:
                for old in existing.pop(key, []):
                    count += db.execute("DELETE FROM words WHERE word=?", (old,)).rowcount
            elif key not in existing:
                count += db.execute("INSERT OR IGNORE INTO words VALUES(?)", (word,)).rowcount
                existing[key] = [word]
    return count


class Engine:
    def __init__(self):
        self.admin = int(env("ADMIN_ID"))
        self.chat = int(env("GROUP_ID"))
        self.thread = int(env("THREAD_ID"))
        self.interval = max(15, int(os.getenv("CHECK_INTERVAL", "30")))
        self.list_id = int(os.getenv("X_LIST_ID", "0") or "0")
        self.limit = max(20, int(os.getenv("LIST_LIMIT", "100")))
        self.max_post_age = max(60, int(os.getenv("X_MAX_POST_AGE_SECONDS", "21600")))
        self.due = 0
        self.errors = 0
        self.last_ok = 0
        self.last_count = 0
        self.poll_wake = asyncio.Event()
        self.path = Path(os.getenv("DATA_DIR", "data"))
        self.path.mkdir(parents=True, exist_ok=True)
        dbfile = self.path / "repost.db"
        existing = dbfile.exists() and dbfile.stat().st_size > 0
        self.db = sqlite3.connect(dbfile, timeout=10)
        self.db.row_factory = sqlite3.Row
        if (
            existing
            and self.db.execute("SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone()
            and not storage.get(self.db, "storage_v3")
        ):
            storage.snapshot(self.db, self.path)
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript("""PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS sources(name TEXT PRIMARY KEY, kind TEXT, uid INTEGER, since REAL, due REAL DEFAULT 0, errors INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS words(word TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS posts(id TEXT PRIMARY KEY, payload TEXT, state TEXT, attempts INTEGER DEFAULT 0, due REAL DEFAULT 0, created REAL);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);""")
        self.api = None
        self.tasks = []
        self.wake = asyncio.Event()
        self.seed()
        self.run(
            "CREATE TABLE IF NOT EXISTS ad_review(id TEXT PRIMARY KEY, original TEXT NOT NULL, proposed TEXT, reason TEXT, decision TEXT, ts REAL)"
        )
        self.run("INSERT OR IGNORE INTO settings VALUES('ad_mode','soft')")
        self.run(
            "CREATE TABLE IF NOT EXISTS events(ts REAL, kind TEXT, author TEXT, post_id TEXT, detail TEXT)"
        )
        self.run("CREATE INDEX IF NOT EXISTS events_ts ON events(ts)")
        for key in ("interval", "limit"):
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if row:
                setattr(self, key, int(row[0]))
        self.run("INSERT OR IGNORE INTO settings VALUES(?,?)", ("list_since", str(time.time())))
        if "sent_at" not in [r[1] for r in self.db.execute("PRAGMA table_info(posts)")]:
            self.run("ALTER TABLE posts ADD COLUMN sent_at REAL")
        self.run(
            "CREATE TABLE IF NOT EXISTS x_outbox(id TEXT PRIMARY KEY, target TEXT NOT NULL, plan TEXT NOT NULL, next_part INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending', error TEXT, updated REAL)"
        )
        with self.db:
            self.db.execute(
                "UPDATE x_outbox SET state='uncertain',error='Restart during Telegram request' WHERE state='sending'"
            )
            self.db.execute(
                "UPDATE posts SET state='uncertain' WHERE id IN (SELECT id FROM x_outbox WHERE state='uncertain') AND state='pending'"
            )
        self.official = Official(self)
        storage.maintain(self.db, self.path)
        self.feed = Feed(self)
        self.notified = False
        self.last_ad_alert = float(storage.get(self.db, "ad_alert_ts", 0))

    def run(self, sql, args=()):
        with self.db:
            return self.db.execute(sql, args)

    def seed(self):
        if self.db.execute("SELECT 1 FROM settings WHERE key='seeded'").fetchone():
            return
        for kind, filename, var in [
            ("fan", "chelsea_fans.txt", "X_FANS"),
            ("blogger", "general_bloggers.txt", "X_BLOGGERS"),
        ]:
            values = os.getenv(var, "").split(",")
            for p in (self.path / filename, Path(filename)):
                if p.exists():
                    values += p.read_text(encoding="utf-8").splitlines()
            for v in values:
                n = v.strip().lstrip("@").lower()
                if re.fullmatch(r"[a-z0-9_]{1,15}", n):
                    self.run(
                        "INSERT OR IGNORE INTO sources(name,kind,since) VALUES(?,?,?)", (n, kind, time.time())
                    )
        values = os.getenv("KEYWORDS", "Chelsea,CFC,ChelseaFC,Stamford Bridge").split(",")
        for p in (self.path / "keywords.txt", Path("keywords.txt")):
            if p.exists():
                values += p.read_text(encoding="utf-8").splitlines()
        change_keywords(self.db, values)
        self.run("INSERT INTO settings VALUES('seeded','1')")

    async def start(self, app):
        # Official news is independent of X authorization and startup failures.
        self.tasks = [
            asyncio.create_task(self.official.loop(app.bot)),
            asyncio.create_task(self.start_x(app.bot)),
            asyncio.create_task(self.publish(app.bot)),
            asyncio.create_task(storage.maintenance_loop(self)),
        ]
        try:
            await app.bot.set_my_commands(
                [
                    BotCommand("start", "Панель управления"),
                    BotCommand("status", "Состояние"),
                    BotCommand("speed", "Скорость доставки"),
                    BotCommand("why", "Проверить ссылку X"),
                    BotCommand("db", "База данных"),
                    BotCommand("help", "Помощь"),
                    BotCommand("addwords", "Добавить слова списком"),
                    BotCommand("clearwords", "Очистить словарь ключевых слов"),
                    BotCommand("addmanyfan", "Добавить доверенные списком"),
                    BotCommand("addmanyblogger", "Добавить общие списком"),
                    BotCommand("clearfans", "Очистить доверенные источники"),
                    BotCommand("clearbloggers", "Очистить общие источники"),
                ],
                scope=BotCommandScopeChat(self.admin),
            )
        except TelegramError as exc:
            log.warning("Admin command setup failed: %s", type(exc).__name__)

    async def start_x(self, bot):
        while True:
            try:
                if not self.list_id:
                    raise RuntimeError("Missing X_LIST_ID")
                if self.api is None:
                    self.api = API(str(self.path / "accounts.db"), raise_when_no_account=True)
                if not callable(getattr(self.api, "list_timeline_raw", None)):
                    raise RuntimeError("Installed twscrape lacks list_timeline")
                await asyncio.wait_for(
                    self.api.pool.add_account_cookies(env("X_USERNAME").strip().lstrip("@"), x_cookies()), 60
                )
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors += 1
                log.warning(
                    "X startup failed: %s; official news remains independent; retry in 300s",
                    type(exc).__name__,
                )
                self.event("error", "X", "", "Запуск • " + type(exc).__name__)
                await self.health(bot)
                await asyncio.sleep(300)
        await self.poll(bot)

    async def stop(self, app):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.db.close()

    def ingest(self, t, since, now, words, rules):
        pid = str(t.id)
        name = t.user.username.lower()
        created = t.date.timestamp()
        if created < since or created <= now - self.max_post_age:
            if (
                created > now - 30 * 86400
                and not self.db.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone()
            ):
                self.event("before_start" if created < since else "too_old", name, pid)
            return
        if self.db.execute(
            "SELECT id FROM posts WHERE id=? UNION ALL SELECT id FROM post_archive WHERE id=?", (pid, pid)
        ).fetchone():
            self.event("duplicate", name, pid)
            return
        source = self.db.execute("SELECT kind FROM sources WHERE name=?", (name,)).fetchone()
        kind = source[0] if source else "blogger"
        if kind == "blocked":
            self.event("blocked", name, pid)
            return
        text = t.rawContent or ""
        hits = keyword_hits(text, words)
        if kind != "fan" and not hits:
            self.event("filtered", name, pid, f"Проверено ключей • {len(words)}")
            return
        media = getattr(t, "media", None)
        photos = [p.url for p in getattr(media, "photos", []) or [] if getattr(p, "url", None)]
        username = t.user.username
        display_name = (
            getattr(t.user, "displayname", None) or getattr(t.user, "displayName", None) or username
        )
        d = dict(
            text=text,
            name=name,
            username=username,
            display_name=display_name,
            mention_names=profile_names(t),
            photos=photos,
            photo_links=photo_short_links(t, photos),
            video_links=video_short_links(t),
            external_links=external_short_links(t),
            url=f"https://x.com/{username}/status/{pid}",
        )
        mode = self.ad_mode()
        decision, cleaned, reason = (
            antiads(text, name, d["external_links"], rules) if mode != "off" else ("allow", text, "")
        )
        payload = json.dumps(d, ensure_ascii=False)
        state = "pending"
        with self.db:
            if decision != "allow":
                proposed = json.dumps({**d, "text": cleaned}, ensure_ascii=False)
                if (photos or d["video_links"]) and decision == "clean":
                    decision = "review"
                    reason += " • медиа не проверено"
                self.db.execute(
                    "INSERT OR IGNORE INTO ad_review VALUES(?,?,?,?,?,?)",
                    (pid, payload, proposed, reason, decision, now),
                )
                if mode == "soft":
                    if decision == "clean":
                        payload = proposed
                    else:
                        state = "ad_review"
                self.db.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?)", (now, "ad_" + decision, name, pid, reason)
                )
            self.db.execute(
                "INSERT INTO posts(id,payload,state,created) VALUES(?,?,?,?)", (pid, payload, state, created)
            )
            detail = "доверенный автор" if kind == "fan" else "совпало • " + ", ".join(hits)[:160]
            self.db.execute("INSERT INTO events VALUES(?,?,?,?,?)", (now, "queued", name, pid, detail))
        self.wake.set()

    async def fetch(self):
        async with asyncio.timeout(90):
            await self.feed.scan()

    async def health(self, bot):
        if not bot or (self.errors < 3 and self.errors != 0):
            return
        alarm = self.errors >= 3
        if alarm == self.notified:
            return
        try:
            msg = (
                "⚠️ BLUECORE • Сбой X или догрузки. Проверь /status и журнал ошибок."
                if alarm
                else "✅ BLUECORE • Проверки X возобновились."
            )
            await bot.send_message(chat_id=self.admin, text=msg)
            self.notified = alarm
        except TelegramError:
            log.warning("Admin notification unavailable")

    async def poll(self, bot=None):
        while True:
            self.poll_wake.clear()
            if time.time() < self.due:
                try:
                    await asyncio.wait_for(self.poll_wake.wait(), timeout=max(0, self.due - time.time()))
                except TimeoutError:
                    pass
                continue
            try:
                await self.fetch()
                self.errors = 0
                self.due = time.time() + self.interval
            except Exception as exc:
                self.errors += 1
                self.due = time.time() + (
                    self.interval if self.last_count else min(1800, self.interval * 2 ** min(self.errors, 6))
                )
                log.warning("X list scan failed: %s", type(exc).__name__)
                self.event("error", "X", "", type(exc).__name__)
            await self.health(bot)
            if bot and time.time() - self.last_ad_alert > 600:
                waiting = self.db.execute("SELECT count(*) FROM posts WHERE state='ad_review'").fetchone()[0]
                if (
                    waiting
                    and self.db.execute(
                        "SELECT 1 FROM ad_review a JOIN posts p USING(id) WHERE p.state='ad_review' AND a.ts>?",
                        (float(storage.get(self.db, "ad_alert_ts", 0)),),
                    ).fetchone()
                ):
                    self.last_ad_alert = time.time()
                    try:
                        await bot.send_message(
                            chat_id=self.admin,
                            text=f"🛡 Антиреклама • на проверке {waiting}. Проверь до истечения срока постов.",
                            reply_markup=InlineKeyboardMarkup(
                                [[InlineKeyboardButton("Посмотреть", callback_data="adlist")]]
                            ),
                        )
                        self.run(
                            "INSERT OR REPLACE INTO settings VALUES('ad_alert_ts',?)",
                            (str(self.last_ad_alert),),
                        )
                    except TelegramError:
                        log.warning("Admin review notification unavailable")

    @staticmethod
    def units(text):
        return len(text.encode("utf-16-le")) // 2

    @classmethod
    def split_text(cls, text, limit, spans=()):
        # Preserve every character, including paragraph breaks. Never cut a surrogate pair.
        parts = []
        offset = 0
        while cls.units(text) > limit:
            size = 0
            end = 0
            for i, ch in enumerate(text):
                size += cls.units(ch)
                if size > limit:
                    break
                end = i + 1
            cut = max(text.rfind("\n", 0, end), text.rfind(" ", 0, end)) + 1
            if end == 0:
                raise ValueError("Insufficient text budget")
            if not cut or cut < end // 2:
                cut = end
            for start, stop in spans:
                if start <= offset + cut < stop and start >= offset and cls.units(text[start-offset:stop-offset]) <= limit:
                    cut = (start if start > offset else stop) - offset
                    break
            offset += cut
            parts.append(text[:cut])
            text = text[cut:]
        if text:
            parts.append(text)
        return parts

    def delivery_plan(self, d, with_photos=True):
        username = d.get("username") or d["name"]
        name = decode_x_text(d.get("display_name") or username)
        profile = f"https://x.com/{username}"
        suffix = f"\n\n𝕏 {name} · 🔗 Original post\n\u2800"
        html_suffix = f'\n\n<a href="{escape(profile, quote=True)}">𝕏 <b>{escape(name)}</b></a> · <a href="{escape(d["url"], quote=True)}">🔗 Original post</a>\n\u2800'
        text, vplain, vhtml = format_video_links(
            decode_x_text(d["text"]), d.get("video_links", []), d["url"], d.get("external_links", [])
        )
        suffix = vplain + suffix
        html_suffix = vhtml + html_suffix
        photos = list(d.get("photos") or [])[:10] if with_photos else []
        if photos:
            text = clean_photo_links(text, d.get("photo_links", []))
        names = {k: decode_x_text(v) for k, v in (d.get("mention_names") or {}).items()}
        names.setdefault(username.lower(), name)
        text, spans = x_labels(text, names)
        if photos and self.units(text + suffix) <= 1024:
            return [dict(kind="photo", photos=photos, html=x_body_html(text, spans) + html_suffix, mode="url")]
        plan = [dict(kind="photo", photos=photos, html="", mode="url")] if photos else []
        # Reserve footer space on every chunk so the last chunk never exceeds the limit.
        limit = 4096 - self.units(suffix)
        if limit < 1:
            raise ValueError("X footer exceeds Telegram text limit")
        parts = self.split_text(text, limit, spans) or [""]
        offset = 0
        for i, part in enumerate(parts):
            body = x_body_html(part, spans, offset)
            plan.append(dict(kind="text", html=body + (html_suffix if i == len(parts) - 1 else "")))
            offset += len(part)
        return plan

    @staticmethod
    async def download_photo(client, url):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "pbs.twimg.com"
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            raise ValueError("Untrusted X photo URL")
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";")[0].lower() not in (
                "image/jpeg",
                "image/png",
                "image/webp",
            ):
                raise ValueError("Unsupported photo content type")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 10 * 1024 * 1024:
                    raise ValueError("Photo exceeds 10 MiB")
        if not data:
            raise ValueError("Empty photo")
        buf = BytesIO(data)
        buf.name = (
            "photo."
            + {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[
                response.headers["content-type"].split(";")[0].lower()
            ]
        )
        return buf

    async def send_part(self, bot, target, part, uploads=None):
        if part["kind"] == "text":
            return await bot.send_message(
                **target, text=part["html"], parse_mode="HTML", disable_web_page_preview=True
            )
        photos = uploads if uploads is not None else part["photos"]
        caption = part["html"] or None
        if len(photos) == 1:
            return await bot.send_photo(**target, photo=photos[0], caption=caption, parse_mode="HTML")
        return await bot.send_media_group(
            **target,
            media=[
                InputMediaPhoto(
                    url, caption=caption if i == 0 else None, parse_mode="HTML" if i == 0 else None
                )
                for i, url in enumerate(photos)
            ],
        )

    @staticmethod
    def media_rejected(exc):
        # Only explicit media failures permit changing the delivery plan.
        return any(
            x in str(exc).lower()
            for x in (
                "http url",
                "wrong file",
                "file identifier",
                "failed to get",
                "photo_invalid",
                "photo invalid",
                "image_process",
                "image process",
                "media_invalid",
                "media invalid",
                "file is too big",
                "file too large",
                "photo dimensions",
                "image dimensions",
                "wrong type of the web page content",
                "media group",
            )
        )

    def save_plan(self, pid, plan):
        self.run(
            "UPDATE x_outbox SET plan=?,state='pending',updated=? WHERE id=?",
            (json.dumps(plan, ensure_ascii=False), time.time(), pid),
        )

    async def send(self, bot, p):
        pid = p["id"]
        d = json.loads(p["payload"])
        target = dict(chat_id=self.chat, message_thread_id=self.thread)
        out = self.db.execute("SELECT * FROM x_outbox WHERE id=?", (pid,)).fetchone()
        if out is None:
            await enrich_external_links(d)
            # Also check t.co destinations discovered only at delivery time.
            if (
                self.ad_mode() != "off"
                and not self.db.execute("SELECT 1 FROM ad_review WHERE id=?", (pid,)).fetchone()
            ):
                decision, _, reason = antiads(
                    d["text"],
                    d["name"],
                    d.get("external_links", []),
                    list(self.db.execute("SELECT kind,value FROM ad_rules")),
                )
                if decision == "review":
                    raw = json.dumps(d, ensure_ascii=False)
                    with self.db:
                        self.db.execute(
                            "INSERT INTO ad_review VALUES(?,?,?,?,?,?)",
                            (pid, raw, raw, reason, decision, time.time()),
                        )
                        if self.ad_mode() == "soft":
                            self.db.execute("UPDATE posts SET state='ad_review' WHERE id=?", (pid,))
                    self.event("ad_review", d["name"], pid, reason)
                    if self.ad_mode() == "soft":
                        return False
            # Persist enrichment so retries and media fallbacks use the same links.
            self.run("UPDATE posts SET payload=? WHERE id=?", (json.dumps(d, ensure_ascii=False), pid))
            plan = self.delivery_plan(d)
            self.run(
                "INSERT INTO x_outbox(id,target,plan,updated) VALUES(?,?,?,?)",
                (pid, json.dumps(target), json.dumps(plan, ensure_ascii=False), time.time()),
            )
            index = 0
        else:
            if out["state"] == "uncertain":
                return False
            if out["state"] == "sending":
                self.mark_uncertain(pid, "Previous Telegram request still unconfirmed")
                return False
            if out["state"] == "sent":
                return True
            plan = json.loads(out["plan"])
            index = out["next_part"]
            if json.loads(out["target"]) != target:
                self.mark_uncertain(pid, "Target changed during delivery")
                return False
        while index < len(plan):
            if self.official.telegram_until() > time.time() or storage.get(self.db, "paused"):
                return False
            if self.db.execute(
                "SELECT 1 FROM sources WHERE name=? AND kind='blocked'", (d["name"],)
            ).fetchone():
                self.run("UPDATE posts SET state='blocked' WHERE id=?", (pid,))
                self.event("blocked", d["name"], pid)
                return False
            part = plan[index]
            uploads = None
            if part["kind"] == "photo" and part["mode"] == "upload":
                try:
                    async with asyncio.timeout(35):
                        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                            uploads = [await self.download_photo(client, url) for url in part["photos"]]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.event("media_error", "X", pid, "Photo download failed: " + type(exc).__name__)
                    plan = self.delivery_plan(d, False)
                    self.save_plan(pid, plan)
                    continue
            # Commit intent BEFORE any Telegram request. On restart never blindly resend it.
            self.run("UPDATE x_outbox SET state='sending',updated=? WHERE id=?", (time.time(), pid))
            try:
                await self.send_part(bot, target, part, uploads)
            except asyncio.CancelledError:
                raise
            except (BadRequest, Forbidden, InvalidToken, ChatMigrated, RetryAfter) as exc:
                self.run(
                    "UPDATE x_outbox SET state='pending',error=?,updated=? WHERE id=?",
                    (str(exc)[:300], time.time(), pid),
                )
                if isinstance(exc, BadRequest) and part["kind"] == "photo" and self.media_rejected(exc):
                    if part["mode"] == "url":
                        part["mode"] = "upload"
                        self.event("media_error", "X", pid, "Photo URL rejected; trying upload")
                    else:
                        plan = self.delivery_plan(d, False)
                        self.event(
                            "media_error",
                            "X",
                            pid,
                            "Photo upload rejected; preserving text and original links",
                        )
                    self.save_plan(pid, plan)
                    continue
                raise
            except Exception as exc:
                self.mark_uncertain(pid, f"{type(exc).__name__}: delivery outcome unknown")
                return False
            finally:
                for buf in uploads or []:
                    buf.close()
            index += 1
            with self.db:
                self.db.execute("DELETE FROM x_failures WHERE id=?", (pid,))
                self.db.execute(
                    "UPDATE x_outbox SET next_part=?,state=?,error=NULL,updated=? WHERE id=?",
                    (index, "sent" if index == len(plan) else "pending", time.time(), pid),
                )
                if index == len(plan):
                    self.db.execute("UPDATE posts SET state='sent',sent_at=? WHERE id=?", (time.time(), pid))
        return True

    def mark_uncertain(self, pid, reason):
        with self.db:
            self.db.execute(
                "UPDATE x_outbox SET state='uncertain',error=?,updated=? WHERE id=?",
                (reason, time.time(), pid),
            )
            self.db.execute("UPDATE posts SET state='uncertain' WHERE id=?", (pid,))
        log.warning("X post %s uncertain: %s", pid, reason)
        self.event("uncertain", "Telegram", pid, reason)

    def expire_posts(self):
        cutoff = time.time() - self.max_post_age
        with self.db:
            rows = self.db.execute(
                "SELECT id FROM posts WHERE state IN ('pending','ad_review') AND created<=?", (cutoff,)
            ).fetchall()
            self.db.execute(
                "UPDATE posts SET state='expired' WHERE state IN ('pending','ad_review') AND created<=?",
                (cutoff,),
            )
        for row in rows:
            log.info("X post %s expired: older than %s seconds", row[0], self.max_post_age)
            self.event("expired", "X", row[0], "Publication age limit")
        return len(rows)

    async def publish(self, bot):
        while True:
            self.wake.clear()
            self.expire_posts()
            if self.official.telegram_until() > time.time() or storage.get(self.db, "paused"):
                await asyncio.sleep(2)
                continue
            p = self.db.execute(
                "SELECT * FROM posts WHERE state='pending' AND due<=? ORDER BY created LIMIT 1",
                (time.time(),),
            ).fetchone()
            if not p:
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=2)
                except TimeoutError:
                    pass
                continue
            try:
                if p["created"] <= time.time() - self.max_post_age:
                    self.expire_posts()
                    continue
                name = json.loads(p["payload"])["name"]
                if await self.send(bot, p):
                    self.event("sent", name, p["id"])
            except TelegramError as e:
                delay = (
                    (
                        e.retry_after.total_seconds()
                        if isinstance(e.retry_after, timedelta)
                        else float(e.retry_after)
                    )
                    + 1
                    if isinstance(e, RetryAfter)
                    else min(600, 30 * 2 ** min(p["attempts"], 5))
                )
                self.run(
                    "UPDATE posts SET attempts=attempts+1,due=? WHERE id=?", (time.time() + delay, p["id"])
                )
                if isinstance(e, RetryAfter):
                    self.official.telegram_pause(e)
                elif isinstance(e, (BadRequest, Forbidden, InvalidToken, ChatMigrated)):
                    with self.db:
                        self.db.execute(
                            "INSERT INTO x_failures VALUES(?,1) ON CONFLICT(id) DO UPDATE SET n=n+1",
                            (p["id"],),
                        )
                        self.db.execute(
                            "UPDATE posts SET state='failed' WHERE id=? AND id IN (SELECT id FROM x_failures WHERE n>=3)",
                            (p["id"],),
                        )
                detail = f"{type(e).__name__}: {e}"
                # Avoid logging bot tokens if an exception includes a request URL.
                detail = re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", "[REDACTED]", detail)
                log.warning(
                    "Telegram post %s: %s; attempt=%s; retry in %.0fs",
                    p["id"],
                    detail,
                    p["attempts"] + 1,
                    delay,
                )
                self.event("error", "Telegram", p["id"], detail[:300])
                if self.db.execute(
                    "SELECT 1 FROM posts WHERE id=? AND state='failed'", (p["id"],)
                ).fetchone():
                    log.warning("Post %s stopped after 3 rejections", p["id"])
                    try:
                        await bot.send_message(
                            chat_id=self.admin,
                            text=f"⚠️ Telegram трижды отклонил публикацию. Проверить • /why {p['id']}",
                        )
                    except TelegramError:
                        log.warning("Failed to notify admin")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.mark_uncertain(
                    p["id"], f"{type(exc).__name__}: local delivery failure; inspect before retry"
                )
            await asyncio.sleep(0.8)

    @staticmethod
    def normalize(v):
        return (
            re.sub(r"^https?://(?:www\.)?(?:x|twitter)\.com/", "", v.strip().lower())
            .split("?")[0]
            .strip("/")
            .lstrip("@")
        )

    def event(self, kind, author="", post_id="", detail=""):
        self.run(
            "INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)",
            (time.time(), kind, author, str(post_id), detail),
        )

    def ad_mode(self):
        return self.db.execute("SELECT value FROM settings WHERE key='ad_mode'").fetchone()[0]

    async def ad_list(self, reply):
        rows = self.db.execute(
            "SELECT a.*,p.state FROM ad_review a JOIN posts p ON p.id=a.id WHERE p.state='ad_review' ORDER BY a.ts LIMIT 10"
        ).fetchall()
        if not rows:
            await reply("Нет публикаций на проверке.")
            return
        for r in rows:
            d = json.loads(r["original"])
            proposed = json.loads(r["proposed"])
            buttons = [
                InlineKeyboardButton("Оригинал", callback_data="adok:" + r["id"]),
                InlineKeyboardButton("Пропустить", callback_data="adskip:" + r["id"]),
            ]
            if proposed["text"] != d["text"]:
                buttons.append(
                    InlineKeyboardButton("Только очищенный текст", callback_data="adclean:" + r["id"])
                )
            await reply(
                (r["reason"] + "\n" + d["url"] + "\n\n" + d["text"])[:3500],
                reply_markup=InlineKeyboardMarkup([buttons]),
                disable_web_page_preview=True,
            )

    def stats(self, days):
        return storage.stats(self.db, days)

    def counts(self):
        return dict(
            self.db.execute(
                "SELECT state,sum(n) FROM (SELECT state,count(*) n FROM posts GROUP BY state UNION ALL SELECT state,count(*) n FROM post_archive GROUP BY state) GROUP BY state"
            )
        )

    def dashboard(self):
        counts = self.counts()
        paused = self.db.execute("SELECT 1 FROM settings WHERE key='paused'").fetchone()
        return (
            self.stats(1)
            + "\n\n"
            + f"🔵 BLUECORE | Панель управления\n\nПубликации X: {'⏸ Пауза' if paused else '▶️ Активны'}\nОтправлено: {counts.get('sent', 0)}\nВ очереди: {counts.get('pending', 0)}\nОшибок X подряд: {self.errors}\nИнтервал: {self.interval} сек.\nЛимит: {self.limit}\nПоследняя проверка UTC: {time.strftime('%H:%M:%S', time.gmtime(self.last_ok)) if self.last_ok else 'нет'}"
        )

    def keyboard(self, page="home"):
        menus = {
            "home": [
                ("📡 Мониторинг", "monitor"),
                ("👥 Источники", "sources"),
                ("🔎 Ключевые слова", "words"),
                ("⚙️ Настройки", "publish"),
                ("📋 Журнал", "journal"),
                ("📊 Статистика", "stats"),
                ("🛡 Антиреклама", "ads"),
                ("🔵 Официальный сайт", "official"),
                ("🔍 Почему пропуск?", "why"),
                ("🗄 База данных", "db"),
            ],
            "official": [
                ("Включить", "official_on"),
                ("Выключить", "official_off"),
                ("Проверить сейчас", "official_check"),
                ("📌 Тема Latest News", "official_thread"),
                ("🧪 Тест 1 новости", "official_test1"),
                ("🧪 Тест 3 новостей", "official_test3"),
                ("🧪 Тест 5 новостей", "official_test5"),
                ("📋 Диагностика", "official_diag"),
                ("📥 Диагностика TXT", "official_diag_txt"),
                ("🧪 Тест темы", "official_topic_test"),
            ],
            "ads": [
                ("На проверке", "adlist"),
                ("Мягкий режим", "adsoft"),
                ("Наблюдение", "admonitor"),
                ("Выключить", "adoff"),
                ("Журнал очистки", "event_ad_clean"),
                ("Журнал подозрений", "event_ad_review"),
                ("🔍 Проверить текст", "adtest"),
                ("📋 Мои правила", "adrules"),
                ("➕ Фраза", "adphrase"),
                ("➕ Домен", "addomain"),
                ("➖ Удалить", "addel"),
            ],
            "monitor": [
                ("📊 Статус", "status"),
                ("⚡ Скорость", "speed"),
                ("🔄 Проверить X", "force"),
                ("🧪 Тест Telegram", "test"),
            ],
            "sources": [
                ("⭐ Доверенные", "listfan"),
                ("📰 Общие", "listbloggers"),
                ("➕ Доверенные", "addmanyfan"),
                ("➕ Общие", "addmanyblogger"),
                ("🚫 Заблокированные", "blockedlist"),
                ("➕ Доверять", "trust"),
                ("➖ Вернуть фильтр", "untrust"),
                ("🚫 Блокировать", "block"),
                ("🔓 Разблокировать", "unblock"),
                ("🗑 Очистить доверенные", "clearfans"),
                ("🗑 Очистить общие", "clearbloggers"),
            ],
            "words": [
                ("📋 Список слов", "listwords"),
                ("➕ Добавить", "addwords"),
                ("➖ Удалить", "removemanywords"),
                ("🗑 Очистить словарь", "clearwords"),
                ("🔍 Проверить фильтр", "filtertest"),
            ],
            "publish": [
                ("⏸ Пауза X", "pause"),
                ("▶️ Возобновить", "resume"),
                ("⏱ Интервал", "interval"),
                ("📦 Лимит", "limit"),
                ("🧪 Тест", "test"),
            ],
            "stats": [
                ("24 часа", "stats1"),
                ("7 дней", "stats7"),
                ("30 дней", "stats30"),
                ("📥 По дням CSV", "daily"),
                ("Топ источников", "top"),
                ("Скорость", "speed"),
            ],
            "journal": [
                ("Публикации", "event_sent"),
                ("Фильтр", "event_filtered"),
                ("Антидубли", "event_duplicate"),
                ("Ошибки", "event_error"),
                ("Отказы Telegram", "failed"),
                ("Блокировки", "event_blocked"),
            ],
        }
        items = menus.get(page, menus["home"])
        rows = [
            [InlineKeyboardButton(a, callback_data=b) for a, b in items[i : i + 2]]
            for i in range(0, len(items), 2)
        ]
        if page != "home":
            rows.append([InlineKeyboardButton("◀️ Главное меню", callback_data="home")])
        return InlineKeyboardMarkup(rows)

    async def panel(self, u, c):
        q = u.callback_query
        if u.effective_user.id != self.admin or u.effective_chat.type != "private":
            await q.answer("Нет доступа")
            return
        await q.answer()
        action = q.data
        if action.startswith("official"):
            c.user_data.pop("panel_action", None)
            c.user_data.pop("confirm", None)
            if action == "official_diag_txt":
                report = BytesIO(self.official.diagnostic_report().encode("utf-8"))
                report.name = "BLUECORE_Official_diagnostics.txt"
                await q.message.reply_document(
                    document=report, filename=report.name, caption="Последние 200 событий Official (UTC)."
                )
                return
            if action == "official_diag":
                await q.message.reply_text(
                    self.official.diagnostics(), reply_markup=self.keyboard("official")
                )
                return
            if action == "official_topic_test":
                if not self.official.valid_topic():
                    await q.message.reply_text("Сначала укажите отдельную тему Latest News.")
                    return
                try:
                    await c.bot.send_message(
                        chat_id=self.chat,
                        message_thread_id=self.official.thread,
                        text="🔵 BLUECORE Official — connection test",
                    )
                    result = f"Тест Telegram: OK, тема {self.official.thread}."
                except Exception as exc:
                    result = f"Ошибка Telegram: {type(exc).__name__}: {str(exc)[:240]}"
                    self.official.log_event("error", "", result)
                await q.message.reply_text(result, reply_markup=self.keyboard("official"))
                return
            if action in ("official_test1", "official_test3", "official_test5"):
                await q.message.reply_text(
                    "Тестовая отправка в тему " + str(self.official.thread) + "; возможны повторы."
                )
                try:
                    result = await self.official.test_latest(c.bot, int(action[-1]))
                except Exception as exc:
                    result = "Ошибка теста: " + str(exc)[:300]
                await q.message.reply_text(result, reply_markup=self.keyboard("official"))
                return
            if action == "official_thread":
                c.user_data["panel_action"] = "official_thread"
                await q.message.reply_text(
                    "Введите числовой ID темы для официальных новостей (Latest News). Текущий ID: "
                    + str(self.official.thread),
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("Отмена", callback_data="official")]]
                    ),
                )
                return
            if action == "official_on":
                self.official.toggle(True)
            elif action == "official_off":
                self.official.toggle(False)
            elif action == "official_check":
                self.official.wake.set()
                await q.message.reply_text(
                    "Проверка запрошена. "
                    + (
                        "Сохраняется защитная пауза до "
                        + time.strftime("%H:%M:%S UTC", time.gmtime(self.official.blocked_until()))
                        if time.time() < self.official.blocked_until()
                        else "Результат появится в статусе и диагностике после завершения."
                    ),
                    reply_markup=self.keyboard("official"),
                )
                return
            text = self.official.status()
            if q.message.text != text:
                await q.edit_message_text(text, reply_markup=self.keyboard("official"))
            else:
                await q.message.reply_text(
                    "Настройки без изменений." if action != "official_check" else "Проверка запланирована."
                )
            return
        if action in ("why", "adtest", "adphrase", "addomain", "addel"):
            c.user_data.pop("confirm", None)
            c.user_data["panel_action"] = action
            prompt = {
                "why": "Пришли ссылку на пост X или его ID",
                "adtest": "Пришли текст для проверки. Бот ничего не опубликует.",
                "adphrase": "Пришли рекламную фразу",
                "addomain": "Пришли домен без пути",
                "addel": "Пришли точное значение правила",
            }
            await q.message.reply_text(
                prompt[action],
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Отмена", callback_data="home")]]),
            )
            return
        if action == "ads":
            c.user_data.pop("panel_action", None)
            await q.edit_message_text(
                "🛡 Антиреклама\nРежим: "
                + {"soft": "Мягкий", "monitor": "Наблюдение", "off": "Выключена"}.get(
                    self.ad_mode(), self.ad_mode()
                )
                + "\nНа проверке: "
                + str(self.db.execute("SELECT count(*) FROM posts WHERE state='ad_review'").fetchone()[0]),
                reply_markup=self.keyboard("ads"),
            )
            return
        if action in ("adsoft", "admonitor", "adoff"):
            self.run("INSERT OR REPLACE INTO settings VALUES('ad_mode',?)", (action[2:],))
            await q.message.reply_text(
                {
                    "soft": "🛡 Мягкий режим. Явные рекламные блоки в конце убираются, спорные посты остаются на проверке.",
                    "monitor": "👁 Наблюдение. Публикации выходят без изменений. Решения сохраняются в журнале.",
                    "off": "Антиреклама выключена.",
                }[action[2:]],
                reply_markup=self.keyboard("ads"),
            )
            return
        if action == "adlist":
            await self.ad_list(q.message.reply_text)
            return
        if action.startswith(("adok:", "adskip:", "adclean:")):
            choice, pid = action.split(":", 1)
            row = self.db.execute(
                "SELECT a.* FROM ad_review a JOIN posts p ON p.id=a.id WHERE a.id=? AND p.state='ad_review'",
                (pid,),
            ).fetchone()
            if not row:
                await q.message.reply_text("Уже обработано.")
                return
            d = json.loads(row["original"] if choice != "adclean" else row["proposed"])
            if choice == "adclean":
                if d["text"] == json.loads(row["original"])["text"]:
                    await q.message.reply_text("Нет безопасной очистки.")
                    return
                d["text"] = clean_photo_links(d["text"], d.get("photo_links", []))
                d["photos"] = []
                d["video_links"] = []
                d["photo_links"] = []
            self.run(
                "UPDATE posts SET state=?,payload=?,due=0 WHERE id=? AND state='ad_review'",
                ("ad_skipped" if choice == "adskip" else "pending", json.dumps(d, ensure_ascii=False), pid),
            )
            self.event("ad_manual", d["name"], pid, choice)
            self.wake.set()
            await q.message.reply_text("Решение сохранено.")
            return
        if action.startswith("clear_sources_confirm:"):
            cmd = action.split(":", 1)[1]
            pending = c.user_data.pop("clear_sources_pending", None)
            if cmd in ("clearfans", "clearbloggers") and pending and pending[0] == cmd and time.monotonic() <= pending[1] and pending[2] == q.message.message_id:
                await q.edit_message_reply_markup(reply_markup=None)
                await self.execute_command(cmd, ["CONFIRM"], q.message.reply_text, c)
            else:
                await q.message.reply_text("Подтверждение устарело. Откройте раздел Источники заново.")
            return
        c.user_data.pop("clear_sources_pending", None)
        if action == "confirm":
            pending = c.user_data.pop("confirm", None)
            if pending:
                await self.execute_command(pending[0], [pending[1]], q.message.reply_text, c)
            return
        c.user_data.pop("confirm", None)
        if action in ("home", "monitor", "sources", "words", "publish", "journal", "stats"):
            c.user_data.pop("panel_action", None)
            await q.edit_message_text(self.dashboard(), reply_markup=self.keyboard(action))
            return
        if action.startswith("stats") and action[5:].isdigit():
            await q.message.reply_text(self.stats(int(action[5:])))
            return
        if action == "top":
            from collections import Counter

            counts = Counter(
                json.loads(r[0]).get("name", "?")
                for r in self.db.execute(
                    "SELECT payload FROM posts WHERE state='sent' AND sent_at>=?", (time.time() - 7 * 86400,)
                )
            )
            await q.message.reply_text(
                "🏆 Топ за 7 дней\n" + "\n".join(f"@{n}: {v}" for n, v in counts.most_common(20))
            )
            return
        if action.startswith("event_"):
            rows = self.db.execute(
                "SELECT * FROM events WHERE kind=? ORDER BY ts DESC LIMIT 15", (action[6:],)
            ).fetchall()
            await q.message.reply_text(
                (
                    "\n".join(
                        f"{time.strftime('%d.%m %H:%M:%S', time.gmtime(r['ts']))} UTC | {r['author']} | {r['post_id']} {r['detail']}"
                        for r in rows
                    )
                    or "Нет записей"
                )[:3500]
            )
            return
        if action in ("interval", "limit", "filtertest"):
            c.user_data["panel_action"] = action
            await q.message.reply_text(
                "Введите текст для проверки"
                if action == "filtertest"
                else "Введите число: " + ("15–3600 секунд" if action == "interval" else "20–200 публикаций")
            )
            return
        if action in ("addmanyfan", "addmanyblogger"):
            c.user_data["panel_action"] = action
            label = "⭐ Доверенные (без фильтра слов)" if action == "addmanyfan" else "📰 Общие (с фильтром слов)"
            await q.message.reply_text(
                label + "\nОтправь логины или ссылки на профили X одним сообщением: по одному на строку или через запятую. Если аккаунт уже в другой категории, он будет перенесён. Заблокированные аккаунты не изменятся до разблокировки.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Отмена", callback_data="sources")]]),
            )
            return
        if action in ("trust", "untrust", "block", "unblock", "addwords", "removemanywords"):
            c.user_data["panel_action"] = action
            await q.message.reply_text(
                "Отправь "
                + ("слова списком: каждое с новой строки или через запятую. Имена и фразы с пробелами сохраняются целиком" if "words" in action else "логины или ссылки X, по одному на строку")
                + ". Для отмены нажми Главное меню.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("◀️ Главное меню", callback_data="home")]]
                ),
            )
            return
        if action in ("clearfans", "clearbloggers"):
            c.user_data.pop("panel_action", None)
            kind = "fan" if action == "clearfans" else "blogger"
            count = self.db.execute("SELECT count(*) FROM sources WHERE kind=?", (kind,)).fetchone()[0]
            if not count:
                await q.message.reply_text("Этот список уже пуст.")
                return
            msg = await q.message.reply_text(
                self.source_clear_prompt(kind, count),
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Подтвердить", callback_data="clear_sources_confirm:" + action), InlineKeyboardButton("Отмена", callback_data="sources")]]),
            )
            c.user_data["clear_sources_pending"] = (action, time.monotonic() + 300, msg.message_id)
            return
        if action == "blockedlist":
            names = [
                r[0] for r in self.db.execute("SELECT name FROM sources WHERE kind='blocked' ORDER BY name")
            ]
            await q.message.reply_text("\n".join(names) or "Нет заблокированных источников")
            return
        await self.execute_command(action, [], q.message.reply_text, c)

    async def panel_input(self, u, c):
        if u.effective_user.id != self.admin or u.effective_chat.type != "private":
            return
        if u.message.text == "🏠 Главное меню":
            c.user_data.pop("panel_action", None)
            await self.execute_command("start", [], u.message.reply_text, c)
            return
        action = c.user_data.pop("panel_action", None)
        if action in ("why", "adtest", "adphrase", "addomain", "addel"):
            await self.execute_command(action, [u.message.text], u.message.reply_text, c)
            return
        if not action and LINK.fullmatch(u.message.text.strip()):
            await u.message.reply_text(why(self, u.message.text))
            return
        if action == "official_thread":
            try:
                value = int(u.message.text.strip())
                self.official.set_thread(value)
            except ValueError:
                c.user_data["panel_action"] = action
                await u.message.reply_text("Введите положительный ID отдельной темы, не темы X.")
                return
            await u.message.reply_text(
                f"Тема Latest News сохранена: {value}. Тема X не изменена: {self.thread}. ID темы и права отправки проверяются при публикации.",
                reply_markup=self.keyboard("official"),
            )
            return
        if action in ("interval", "limit"):
            try:
                value = int(u.message.text)
                lo, hi = (15, 3600) if action == "interval" else (20, 200)
                if not lo <= value <= hi:
                    raise ValueError()
            except ValueError:
                await u.message.reply_text("Недопустимое число. Откройте настройку снова.")
                return
            setattr(self, action, value)
            self.run("INSERT OR REPLACE INTO settings VALUES(?,?)", (action, str(value)))
            await u.message.reply_text("Настройка сохранена.")
            return
        if action == "filtertest":
            matches = keyword_hits(u.message.text, [r[0] for r in self.db.execute("SELECT word FROM words")])
            await u.message.reply_text("Совпадения: " + (", ".join(matches) or "нет"))
            return
        if action in ("untrust", "unblock", "removemanywords"):
            c.user_data["confirm"] = (action, u.message.text)
            await u.message.reply_text(
                "Подтвердите изменение настроек",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("Подтвердить", callback_data="confirm"),
                            InlineKeyboardButton("Отмена", callback_data="home"),
                        ]
                    ]
                ),
            )
            return
        if action:
            await self.execute_command(action, [u.message.text], u.message.reply_text, c)

    async def command(self, u, c):
        if not u.effective_user or u.effective_user.id != self.admin or u.effective_chat.type != "private":
            return
        c.user_data.pop("clear_sources_pending", None)
        cmd = u.message.text.split()[0].split("@")[0][1:].lower()
        args = c.args
        # Telegram CommandHandler.args splits on whitespace, losing line boundaries.
        if cmd in ("addword", "addwords", "removeword", "removemanywords"):
            raw = u.message.text.split(maxsplit=1)
            args = raw[1:]
        reply = u.message.reply_text
        c.user_data.pop("panel_action", None)
        await self.execute_command(cmd, args, reply, c)

    @staticmethod
    def source_clear_prompt(kind, count):
        if kind == "fan":
            return f"Удалить все настройки доверенных источников ({count})? Они снова будут проходить обычный фильтр ключевых слов. Общие и заблокированные записи не изменятся. X List не изменится."
        return f"Удалить все настройки общих источников ({count})? Доверенные и заблокированные записи не изменятся. Аккаунты останутся в X List и продолжат проходить фильтр ключевых слов."

    async def execute_command(self, cmd, args, reply, c):
        if cmd in ("clearfans", "clearbloggers"):
            kind = "fan" if cmd == "clearfans" else "blogger"
            if list(args) != ["CONFIRM"]:
                count = self.db.execute("SELECT count(*) FROM sources WHERE kind=?", (kind,)).fetchone()[0]
                await reply(self.source_clear_prompt(kind, count) + f"\nДля подтверждения: /{cmd} CONFIRM" if count else "Этот список уже пуст.")
                return
            count = self.run("DELETE FROM sources WHERE kind=?", (kind,)).rowcount
            await reply(f"Удалено записей: {count}. Состав X List, словарь, история и очередь не изменены.", reply_markup=self.keyboard("sources"))
            return
        if cmd == "stats":
            await reply(self.stats(int(args[0]) if args and args[0] in ("1", "7", "30") else 30))
            return
        if cmd == "daily":
            f = BytesIO(storage.daily(self.db))
            f.name = "BLUECORE_30_days.csv"
            await c.bot.send_document(
                chat_id=self.admin,
                document=f,
                filename=f.name,
                caption="30 календарных дней по Москве. Сегодняшний день неполный. До начала учёта показаны нули.",
            )
            return
        if cmd == "failed":
            ids = [
                r[0]
                for r in self.db.execute(
                    "SELECT id FROM posts WHERE state='failed' ORDER BY created DESC LIMIT 20"
                )
            ]
            await reply(
                (
                    "Остановленные отправки X • до 20\n"
                    + "\n".join("/why " + i for i in ids)
                    + "\nПовтор после исправления • /retry ID"
                )
                if ids
                else "Остановленных отправок X нет."
            )
            return
        if cmd == "retry":
            pid = args[0] if args else ""
            with self.db:
                n = self.db.execute(
                    """UPDATE posts SET state='pending',due=0,attempts=0 WHERE id=? AND state='failed'
                    AND created>? AND EXISTS(SELECT 1 FROM x_outbox WHERE id=? AND state='pending')""",
                    (pid, time.time() - self.max_post_age, pid),
                ).rowcount
                if n:
                    self.db.execute("DELETE FROM x_failures WHERE id=?", (pid,))
            if n:
                self.wake.set()
            await reply(
                "Возвращено в очередь."
                if n
                else "Можно повторить только свежий пост из /failed после явного отказа Telegram."
            )
            return
        if cmd == "why":
            await reply(why(self, " ".join(args)))
            return
        if cmd == "db":
            await reply(storage.report(self))
            return
        if cmd in ("adtest", "adphrase", "addomain", "addel", "adrules"):
            value = " ".join(args).strip()
            rules = list(self.db.execute("SELECT kind,value FROM ad_rules ORDER BY kind,value"))
            if cmd == "adrules":
                msg = (
                    "\n".join(("Домен" if k == "domain" else "Фраза") + " • " + v for k, v in rules)
                    or "Дополнительных правил нет."
                )
                for i in range(0, len(msg), 1800):
                    await reply(msg[i : i + 1800])
            elif not value:
                await reply("Укажи значение после команды.")
            elif cmd == "adtest":
                a, cleaned, reason = antiads(value, rules=rules)
                await reply(
                    (
                        {
                            "allow": "✅ Пропустить в ленту",
                            "clean": "✂️ Убрать хвост",
                            "review": "🛡 На проверку",
                        }[a]
                        + "\n"
                        + reason
                        + ("\n" + cleaned if a == "clean" else "")
                    )[:1800]
                )
            elif cmd == "addel":
                from antiads import norm

                n = self.run("DELETE FROM ad_rules WHERE value=?", (norm(value),)).rowcount
                await reply(f"Удалено правил • {n}")
            else:
                k = "domain" if cmd == "addomain" else "phrase"
                try:
                    v = rule(k, value)
                except ValueError as exc:
                    await reply(str(exc))
                    return
                self.run("INSERT OR IGNORE INTO ad_rules VALUES(?,?)", (k, v))
                await reply("Сохранено • " + v + "\nРежим антирекламы • " + self.ad_mode())
            return
        if cmd == "speed":
            delays = [
                max(0, r[0])
                for r in self.db.execute(
                    "SELECT sent_at-created FROM posts WHERE sent_at>=?", (time.time() - 86400,)
                )
            ]
            if not delays:
                await reply("Нет замеров за последние 24 часа.")
                return
            delays.sort()
            await reply(
                f"За 24 часа: {len(delays)}\nСредняя задержка: {sum(delays) / len(delays):.1f} сек.\nМинимум: {delays[0]:.1f} сек.\nМаксимум: {delays[-1]:.1f} сек."
            )
            return
        if cmd in ("trust", "untrust", "block", "unblock"):
            count = 0
            for n in re.split(r"[\s,]+", " ".join(args).lower()):
                n = self.normalize(n)
                if not re.fullmatch(r"[a-z0-9_]{1,15}", n):
                    continue
                if cmd in ("trust", "block"):
                    self.run(
                        "INSERT INTO sources(name,kind,since) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET kind=excluded.kind",
                        (n, "fan" if cmd == "trust" else "blocked", time.time()),
                    )
                    count += 1
                else:
                    count += self.run(
                        "DELETE FROM sources WHERE name=? AND kind=?",
                        (n, "fan" if cmd == "untrust" else "blocked"),
                    ).rowcount
            await reply(f"Изменено: {count}. Состав ленты управляется в X.")
            return
        if cmd == "start":
            await reply(
                "🔵 BLUECORE", reply_markup=ReplyKeyboardMarkup([["🏠 Главное меню"]], resize_keyboard=True)
            )
            await reply(self.dashboard(), reply_markup=self.keyboard())
            return
        if cmd == "help":
            await reply(
                "/addfan /addmanyfan /addblogger /addmanyblogger /removefan /removeblogger /removemanyblogger /listfan /listbloggers /clearfans /clearbloggers /addword /addwords /removeword /removemanywords /listwords /clearwords /status /force /pause /resume /test /speed /trust /untrust /block /unblock /uncertain\n/why ссылка — причина пропуска X\n/db — размер и очистка\n/stats 30 • /daily — статистика CSV\n/failed • /retry ID — только после отказа\n/adtest текст • /adphrase фраза • /addomain домен • /addel значение • /adrules"
            )
            return
        if cmd in (
            "addfan",
            "addmanyfan",
            "addblogger",
            "addmanyblogger",
            "removefan",
            "removeblogger",
            "removemanyblogger",
        ):
            kind = "fan" if "fan" in cmd else "blogger"
            names, invalid = [], []
            for v in re.split(r"[\s,]+", " ".join(args).strip()):
                if not v:
                    continue
                n = self.normalize(v)
                if not re.fullmatch(r"[a-z0-9_]{1,15}", n):
                    invalid.append(v)
                elif n not in names:
                    names.append(n)
            if not names:
                await reply("Нет корректных логинов. Отправьте @username или ссылку на профиль X, по одному на строку.")
                return
            count = moved = unchanged = blocked = 0
            with self.db:
                for n in names:
                    row = self.db.execute("SELECT kind FROM sources WHERE name=?", (n,)).fetchone()
                    previous = row[0] if row else None
                    if cmd.startswith("remove"):
                        count += self.db.execute("DELETE FROM sources WHERE name=? AND kind=?", (n, kind)).rowcount
                    elif previous == "blocked":
                        blocked += 1
                    elif previous == kind:
                        unchanged += 1
                    else:
                        self.db.execute("INSERT INTO sources(name,kind,since) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET kind=excluded.kind", (n, kind, time.time()))
                        count += 1
                        moved += int(previous is not None)
            label = "⭐ Доверенные" if kind == "fan" else "📰 Общие"
            await reply(f"{label}\nИзменено: {count} (перенесено: {moved})\nУже в категории: {unchanged}\nЗаблокированных пропущено: {blocked}\nНекорректных записей: {len(invalid)}\nСостав X List не изменён.", reply_markup=self.keyboard("sources"))
            return
        if cmd in ("listfan", "listbloggers", "listwords"):
            rows = self.db.execute(
                "SELECT word FROM words ORDER BY word"
                if cmd == "listwords"
                else "SELECT name FROM sources WHERE kind=? ORDER BY name",
                () if cmd == "listwords" else ("fan" if cmd == "listfan" else "blogger",),
            ).fetchall()
            result = "\n".join(r[0] for r in rows) or "Пусто"
            for i in range(0, len(result), 3500):
                await reply(result[i : i + 3500])
            return
        if cmd == "clearwords":
            if list(args) != ["CONFIRM"]:
                count = self.db.execute("SELECT count(*) FROM words").fetchone()[0]
                if not count:
                    await reply("Словарь уже пуст.")
                    return
                await reply(
                    f"Удалить все ключевые слова ({count})? Обычные источники перестанут проходить фильтр; доверенные продолжат работать. История, очередь и AntiAds не изменятся.\nДля подтверждения отправьте /clearwords CONFIRM"
                )
                return
            count = self.run("DELETE FROM words").rowcount
            await reply(f"Словарь очищен. Удалено записей: {count}. Добавьте новые слова через /addwords.")
            return
        if cmd in ("addword", "addwords", "removeword", "removemanywords"):
            values = re.split(r"[,\r\n]+", " ".join(args))
            if not any(v.strip() for v in values):
                await reply(f"Отправьте /{cmd} и список слов: каждое с новой строки или через запятую.")
                return
            count = change_keywords(self.db, values, remove=cmd.startswith("remove"))
            await reply(f"Изменено: {count}")
            return
        if cmd == "force":
            self.due = 0 if not self.errors else self.due
            self.poll_wake.set()
            await reply("Проверка списка запланирована; пауза после ошибок сохраняется.")
            return
        if cmd == "pause":
            self.run("INSERT OR REPLACE INTO settings VALUES('paused','1')")
            await reply("Публикации X приостановлены.")
            return
        if cmd == "resume":
            self.run("DELETE FROM settings WHERE key='paused'")
            await reply("Публикации X возобновлены.")
            return
        if cmd == "test":
            try:
                await c.bot.send_message(
                    chat_id=self.chat, message_thread_id=self.thread, text="BLUECORE 3.0 — connection test"
                )
                await reply("Тест отправлен.")
            except TelegramError as e:
                await reply(f"Ошибка Telegram: {e}")
            return
        if cmd == "uncertain":
            rows = self.db.execute(
                "SELECT p.id,p.payload,o.next_part,o.error FROM posts p LEFT JOIN x_outbox o ON p.id=o.id WHERE p.state='uncertain' ORDER BY p.created DESC LIMIT 10"
            ).fetchall()
            if not rows:
                await reply("Нет публикаций с неопределённой доставкой.")
                return
            for r in rows:
                await reply(
                    f"{json.loads(r['payload'])['url']}\nПодтверждённых частей: {r['next_part'] or 0}\n{r['error'] or 'Неясный результат'}\nАвтоповтор отключён; проверьте тему.",
                    disable_web_page_preview=True,
                )
            return
        if cmd == "status":
            self.expire_posts()
            counts = self.counts()
            total, errors = self.db.execute(
                "SELECT count(*),coalesce(sum(errors>0),0) FROM sources"
            ).fetchone()
            await reply(
                f"Записей настроек источников: {total}\nОшибок списка подряд: {self.errors}\nПоследняя успешная проверка: {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(self.last_ok)) if self.last_ok else 'нет'} UTC\nПолучено за проверку: {self.last_count}\nОтправлено: {counts.get('sent', 0)}\nВ очереди: {counts.get('pending', 0)}\nНеясная доставка: {counts.get('uncertain', 0)}\nПросрочено: {counts.get('expired', 0)}\nМакс. возраст X: {self.max_post_age / 3600:g} ч.\nОстановлено после отказов: {counts.get('failed', 0)}\n{self.feed.status()}\nАнтиреклама: {self.ad_mode()}\nВетка: {self.thread}\nИнтервал: {self.interval} сек."
            )
            return


def main():
    token = env("BOT_TOKEN")
    engine = Engine()
    app = Application.builder().token(token).post_init(engine.start).post_shutdown(engine.stop).build()
    app.add_handler(
        CommandHandler(
            "start help addfan addmanyfan addblogger addmanyblogger removefan removeblogger removemanyblogger listfan listbloggers clearfans clearbloggers addword addwords removeword removemanywords listwords clearwords status force pause resume test speed trust untrust block unblock uncertain why db stats daily retry failed adtest adphrase addomain addel adrules".split(),
            engine.command,
        )
    )
    app.add_handler(CallbackQueryHandler(engine.panel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, engine.panel_input))
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
