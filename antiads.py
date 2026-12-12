"""Conservative bilingual rules. Never remove an ambiguous post silently."""

import re
import unicodedata
from urllib.parse import urlsplit

PROMO = re.compile(r"""(?ix)
    \b(?:flash\s+sale|free\s+delivery\s+worldwide|use\s+(?:(?:my|our|the)\s+)?(?:promo\s*)?code|
    at\s+checkout|welcome\s+bonus|deposit\s+bonus|free\s+bets?|shop\s+now|buy\s+yours\s+now|
    sign\s+up\s+bonus|referral\s+link|join\s+mega\s+pari|get\s+[£$€]\d+\s+in\s+free\s+bets|
    bet\s+now|claim\s+(?:your\s+)?bonus|sponsored\s+by|paid\s+partnership\s+with|
    промокод\w*|фрибет\w*|ставь\s+на|бонус\s+за\s+регистрацию|по\s+моей\s+ссылке)\b
    |(?<!\w)\#(?:ad|sponsored|реклама|affiliate)\b
    |\b\d+\s*%\s*(?:off|скидк\w*)\b
    |\b(?:buy|order|get)\b.{0,30}\b(?:jerseys?|shirts?|kits?|футболк\w*)\b.{0,25}\b(?:now|here|today|below)\b
    |\b(?:join|subscribe\s+to)\s+(?:my\s+|our\s+)?(?:premium|vip|patreon|paid)\b
    |\b(?:подпишись|вступай)\b.{0,25}\b(?:платн\w*|закрыт\w*|vip)\b
    |\b(?:please\s+gamble\s+responsibly|begambleaware)\b""")
GIVE = re.compile(r"\b(?:giveaway|розыгрыш\w*|разыграем|win a signed)\b", re.I)
ENTER = re.compile(
    r"\b(?:to enter|follow|rt|retweet|repost|like and|подпишись|репост\w*|условия участия)\b", re.I
)
BOOK = re.compile(
    r"\b(?:bet365|betano|1xbet|megapari|midnite|betway|fonbet|фонбет|винлайн|winline|stake\.com)\b", re.I
)
CTA = re.compile(r"\b(?:odds|deposit|sign up|register|join|download|ставки|бонус\w*|депозит\w*)\b|18\+", re.I)
SAFE = re.compile(r"""(?ix)^(?:[\s🔥🛒🎁⚡👇🔗✅📢💰!\-–—|:]*)
    (?:shop\s+now|buy\s+yours\s+now|flash\s+sale|free\s+delivery\s+worldwide|
    please\s+gamble\s+responsibly|use\s+(?:(?:my|our|the)\s+)?(?:promo\s*)?code\s*:?\s*[\w-]{2,30}
    (?:\s+(?:for\s+\d+%\s+off|at\s+checkout))?|
    this\s+show\s+is\s+sponsored\s+by\s+@?(?:betano|midnite|bet365)|
    18\+\s*[|–—-]\s*(?:begambleaware(?:\.org)?|gamble\s+responsibly|midnite))
    [.!\s:👇🔗🔥]*(?:https?://\S+)?\s*$""")
LINK = re.compile(r"(?:https?://\S+|👇|🔗)", re.I)
DOMAINS = {
    "bet365.com",
    "betano.com",
    "1xbet.com",
    "megapari.com",
    "betway.com",
    "midnite.com",
    "stake.com",
    "winline.ru",
    "fon.bet",
    "tidd.ly",
    "awin1.com",
    "go.skimresources.com",
}
AFFILIATE = re.compile(r"(?:^|&)(?:aff_id|affid|affiliate_id|referral_code|partner_id)=.", re.I)


def norm(s):
    return " ".join(
        "".join(c for c in unicodedata.normalize("NFKC", s) if unicodedata.category(c) != "Cf")
        .casefold()
        .split()
    )


def rule(kind, value):
    v = norm(value)
    if kind == "domain":
        v = v.removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")
        if not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,24}", v):
            raise ValueError("Укажи домен без пути, например example.com")
    elif kind != "phrase" or not 2 <= len(v) <= 100:
        raise ValueError("Нужна фраза длиной от 2 до 100 символов")
    return v


def antiads(text, name="", links=(), rules=()):
    body = norm(text)
    domains = set(DOMAINS)
    for k, v in rules:
        if k == "domain":
            domains.add(v)
        elif k == "phrase" and v in body:
            return "review", text, "Своя фраза • " + v
    if GIVE.search(body) and ENTER.search(body):
        return "review", text, "Розыгрыш с условиями участия"
    urls = [e.get("url", "") for e in links if e.get("short") in text]
    urls += re.findall(r"https?://[^\s<>]+", text, re.I)
    risky = False
    for url in urls:
        try:
            u = urlsplit(url)
            host = (u.hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        if any(host == d or host.endswith("." + d) for d in domains) or AFFILIATE.search(u.query):
            risky = True
    lines = text.splitlines()
    hits = [i for i, line in enumerate(lines) if PROMO.search(norm(line)) or SAFE.fullmatch(norm(line))]
    if not hits:
        if risky:
            return "review", text, "Рекламный домен или партнёрская ссылка"
        if BOOK.search(body) and CTA.search(body):
            return "review", text, "Букмекер и призыв к действию"
        return "allow", text, ""
    i = hits[0]
    prefix = "\n".join(lines[:i]).strip()
    if (
        i > 0
        and not lines[i - 1].strip()
        and len(prefix.split()) >= 6
        and not risky
        and not BOOK.search(norm(prefix))
        and all(not l.strip() or SAFE.fullmatch(norm(l)) or LINK.fullmatch(l.strip()) for l in lines[i:])
    ):
        return "clean", prefix, "Отдельный рекламный блок в конце"
    return "review", text, "Рекламные признаки в тексте • нужна проверка"
