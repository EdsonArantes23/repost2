import re
import json
import time
from storage import get, msk

LINK = re.compile(
    r"(?:(?:https?://)?(?:(?:mobile|www|m)\.)?(?:x|twitter)\.com/(?:[A-Za-z0-9_]{1,15}|i/web)/status(?:es)?/)([0-9]{1,22})(?:[/?#][^\s]*)?",
    re.I,
)
LABEL = {
    "sent": "✅ Отправлено",
    "pending": "⏳ В очереди",
    "uncertain": "⚠️ Telegram не подтвердил доставку. Проверь тему вручную, автоповтор отключён.",
    "ad_review": "🛡 На проверке • Антиреклама → На проверке",
    "ad_skipped": "Отклонено администратором",
    "expired": "Истёк допустимый возраст поста",
    "filtered": "Не совпали ключевые слова при проверке",
    "blocked": "Автор заблокирован",
    "too_old": "Уже старше лимита при обнаружении",
    "before_start": "Опубликовано до первой настройки списка",
    "failed": "⛔ Telegram отклонил отправку, попытки остановлены",
    "duplicate": "ID уже встречался. Результат исходной отправки неизвестен.",
}


def why(e, value):
    value = value.strip()
    m = LINK.fullmatch(value)
    pid = m[1] if m else value
    if not re.fullmatch("[0-9]{1,22}", pid):
        return "Пришли ссылку вида https://x.com/логин/status/123 или /why 123"
    db = e.db
    lines = ["🔍 BLUECORE • X " + pid]
    post = db.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    history = db.execute(
        """SELECT * FROM events WHERE post_id=? AND kind IN
        ('filtered','blocked','too_old','before_start','duplicate','queued') ORDER BY ts DESC LIMIT 1""",
        (pid,),
    ).fetchone()
    if post:
        d = json.loads(post["payload"])
        state = post["state"]
        lines.extend(
            ["@" + d.get("name", "?") + " • " + msk(post["created"]) + " МСК", LABEL.get(state, state)]
        )
        start = db.execute(
            "SELECT ts,detail FROM events WHERE post_id=? AND kind='queued' ORDER BY ts LIMIT 1", (pid,)
        ).fetchone()
        if start:
            lines.append("Обнаружено " + msk(start[0]) + " МСК • " + start[1])
        if post["sent_at"]:
            lines.append("Отправлено " + msk(post["sent_at"]) + " МСК")
        if state == "failed":
            lines.append("После устранения причины и до истечения срока • /retry " + pid)
        if state == "pending":
            if get(db, "paused"):
                lines.append("Включена пауза X")
            due = max(post["due"], e.official.telegram_until())
            if due > time.time():
                lines.append("Повтор не ранее " + msk(due) + " МСК")
        ad = db.execute("SELECT reason,decision FROM ad_review WHERE id=?", (pid,)).fetchone()
        if ad:
            lines.append("Антиреклама • " + ad[0] + " (" + ad[1] + ")")
        out = db.execute("SELECT next_part,error,target FROM x_outbox WHERE id=?", (pid,)).fetchone()
        if out:
            lines.append(f"Тема {json.loads(out[2]).get('message_thread_id')} • подтверждено частей {out[0]}")
        if state != "sent":
            lines.append(f"Неудачных попыток с явным отказом {post['attempts']}")
            err = db.execute(
                "SELECT detail FROM events WHERE kind IN ('error','uncertain') AND post_id=? ORDER BY ts DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if err:
                lines.append("Последняя ошибка • " + err[0][:240])
    elif old := db.execute("SELECT state FROM post_archive WHERE id=?", (pid,)).fetchone():
        lines.append("Архив • " + LABEL.get(old[0], old[0]))
    elif error := db.execute(
        "SELECT detail FROM events WHERE post_id=? AND kind='error' ORDER BY ts DESC LIMIT 1", (pid,)
    ).fetchone():
        lines.append("Ошибка обработки • " + error[0][:240])
    elif history:
        lines.extend(
            [
                "@" + history["author"] + " • " + msk(history["ts"]) + " МСК",
                LABEL[history["kind"]],
                history["detail"],
            ]
        )
    else:
        lines.append("В базе и доступных журналах ID нет. Точную причину установить нельзя.")
        if len(pid) >= 17:
            t = ((int(pid) >> 22) + 1288834974657) / 1000
            if 1288834974 < t <= time.time() + 300:
                lines.append("Время по ID • " + msk(t) + " МСК")
                if t < float(get(db, "list_since", 0)):
                    lines.append("Пост старше даты запуска списка.")
                elif time.time() - t > e.max_post_age:
                    lines.append("Сейчас пост уже старше лимита X.")
        lines.append("Проверь, включён ли автор в список X. Ссылка сама по себе не запускает публикацию.")
        lines.append(f"Последний непустой ответ {msk(e.last_ok)} МСК • ошибок подряд {e.errors}")
        lines.append(e.feed.status())
    return "\n".join(filter(None, lines))[:3000]
