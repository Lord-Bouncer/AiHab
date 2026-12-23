"""Private Telegram long-polling client. Run one instance per installation."""
import fcntl
import json
import os
import re
import secrets
import sys
import time
from getpass import getpass
from pathlib import Path
from urllib.error import HTTPError

import providers as api

ROOT = Path.home() / ".aihab"
FILE = ROOT / "state.json"
db = {"accounts": {}, "chats": {"1": []}, "chat": "1"}
menu = "👤 Профили"
choose = "🤖 Модели"
again = "↻ Повторить"
help_text = """Выбери профиль и модель. Напиши вопрос.
При следующем вопросе выбранному сервису уйдёт контекст этой беседы.
/accounts — профили и последние статусы
/models — обновить список моделей
/new — новая беседа
/chats — выбрать беседу
/pin текст — закрепить важное в этой беседе
/unpin — снять закрепление
/retry — повторить неотвеченный вопрос
/last — последний ответ
/help — эта справка"""


def save():
    tmp = FILE.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(db, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(FILE)


def telegram(method, **params):
    return api.get_json("https://api.telegram.org/bot" + db["token"] + "/" + method,
                        params, timeout=50)["result"]


def send(text, rows=None):
    rows = (rows or []) + [[menu, choose], ["➕ Новая", "💬 Беседы", again]]
    chars = list(text)
    for start in range(0, len(chars), 2000):
        payload = dict(chat_id=db["owner"], text="".join(chars[start:start+2000]))
        if start + 2000 >= len(chars):
            payload["reply_markup"] = dict(keyboard=rows, resize_keyboard=True)
        for attempt in range(3):
            try:
                telegram("sendMessage", **payload)
                break
            except HTTPError as e:
                if e.code != 429 or attempt == 2:
                    raise
                time.sleep(json.load(e).get("parameters", {}).get("retry_after", 2))


def context(history, prompt, pin):
    tail = []
    left = 48000 - len(prompt) - len(pin)
    for question, answer in reversed(history):
        if len(question) + len(answer) > left:
            break
        left -= len(question) + len(answer)
        tail.append((question, answer))
    messages = []
    for q, a in reversed(tail):
        messages.extend([dict(role="user", content=q), dict(role="assistant", content=a)])
    messages.append(dict(role="user", content=prompt))
    if pin:
        messages[0]["content"] = "Закреплённая заметка пользователя: " + pin + "\n\n" + messages[0]["content"]
    return messages


def accounts():
    lines = ["Статус последнего запроса по профилю. Остаток квоты неизвестен."]
    rows = []
    for name, a in db["accounts"].items():
        lines.append(("▶ " if name == db.get("active") else "") + name + " · " +
                     a.get("model", "выбери модель") + " · " + a.get("status", "нет данных"))
        rows.append(["/use " + name])
    send("\n".join(lines) + "\nУправление лимитами ChatGPT " + api.USAGE, rows)


def failure(a, exc):
    code = getattr(exc, "code", None)
    if isinstance(exc, api.Limit) or code == 429:
        msg = "Ограничение или перегрузка"
        delay = exc.headers.get("Retry-After") if code == 429 and exc.headers else None
        if delay and delay.isdigit():
            msg += f", повтор через {delay} с"
    elif code in (401, 403):
        msg = "Проверь вход и права доступа в Termux"
    elif isinstance(exc, api.Problem):
        msg = str(exc)
    else:
        msg = f"HTTP {code}" if code else "Ошибка соединения или формата ответа"
    a["status"] = time.strftime("%d.%m %H:%M ") + msg
    save()
    send(msg + ". Проверь /accounts. Для повтора выбери профиль и нажми /retry.")


def model_page(a, label, page):
    catalog = a.get("catalog", [])
    start = page * 10
    rows = [["/model " + m] for m in catalog[start:start+10]]
    nav = []
    if page:
        nav.append("/page " + str(page-1))
    if len(catalog) > start+10:
        nav.append("/page " + str(page+1))
    if nav:
        rows.append(nav)
    send(label + " · " + a.get("model", "Обнови /models") +
         "\nВыбери другую модель или напиши вопрос.", rows)


def handle(text):
    profiles = db["accounts"]
    chat = db["chat"]
    history = db["chats"][chat]
    pending = db.setdefault("pending", {})
    pins = db.setdefault("pins", {})
    cmd, _, arg = text.partition(" ")
    if cmd in ("/start", "/help"):
        send(help_text)
        return accounts()
    if text in (menu, "/accounts"):
        return accounts()
    if text in ("➕ Новая", "/new"):
        arg = str(len(db["chats"]) + 1)
        db["chats"][arg] = []
        cmd = "/chat"
    if cmd == "/chat" and arg in db["chats"]:
        db["chat"] = arg
        save()
        return send("Беседа №" + arg)
    if text in ("💬 Беседы", "/chats"):
        pairs = list(db["chats"].items())
        for i in range(0, len(pairs), 20):
            page = pairs[i:i+20]
            send("\n".join(("▶ " if k == chat else "") + "/chat " + k + " · " +
                           (h[0][0][:45] if h else "пусто") for k, h in page),
                 [["/chat " + k] for k, h in page])
        return
    if cmd in ("/pin", "/unpin"):
        pins[chat] = arg if cmd == "/pin" else ""
        save()
        return send("Заметка закреплена" if pins[chat] else "Заметка снята")
    if cmd == "/last":
        return send(history[-1][1] if history else "Здесь пока нет ответов.")
    switch = cmd == "/use" and arg in profiles
    if switch:
        db["active"] = arg
        save()
    name = db.get("active")
    if name not in profiles:
        return accounts()
    a = profiles[name]
    label = name + (" · тариф ChatGPT" if a["kind"] == "gpt" else " · Gemini API")
    if switch:
        send(label + ". Контекст будет передан при следующем запросе." +
             ("\n" + api.USAGE if a["kind"] == "gpt" else ""))
    if switch or text in (choose, "/models"):
        try:
            catalog = api.models(a, save)
            if not catalog:
                raise api.Problem("Нет доступных моделей")
        except Exception as e:
            return failure(a, e)
        a["catalog"] = catalog
        if a.get("model") not in catalog:
            a["model"] = catalog[0]
        save()
        return model_page(a, label, 0)
    if cmd == "/page" and arg.isdigit() and len(arg) < 5:
        return model_page(a, label, int(arg))
    if cmd == "/model" and arg in a.get("catalog", []):
        a["model"] = arg
        save()
        return send(label + " · " + arg)
    if text in (again, "/retry"):
        text = pending.get(chat)
        if not text:
            return send("Нет вопроса для повтора.")
    elif text.startswith("/"):
        return send(help_text)
    if not a.get("model"):
        pending[chat] = text
        save()
        return send("Выбери /models и нажми /retry.")
    pending[chat] = text
    save()
    messages = context(history, text, pins.get(chat, ""))
    if len(messages) < 2 * len(history) + 1:
        send("Ранние сообщения не помещаются. Для важных деталей используй /pin.")
    try:
        answer = api.ask(a, messages, save)
        if not answer or not answer.strip():
            raise api.Problem("Нет текстового ответа")
    except Exception as e:
        return failure(a, e)
    history.append([text, answer])
    pending.pop(chat, None)
    a["status"] = time.strftime("%d.%m %H:%M ✓ ответ получен")
    save()
    send(label + " · " + a["model"] + " · №" + chat + "\n\n" + answer)


def poll():
    me = telegram("getMe")
    print("@" + me["username"], flush=True)
    code = secrets.token_hex(8)
    if not db.get("owner"):
        print("Отправь своему боту в личном чате эту строку один раз:\n/start " + code, flush=True)
    while True:
        try:
            updates = telegram("getUpdates", offset=db.get("offset", 0), timeout=25,
                               allowed_updates=["message"])
            for update in updates:
                msg = update.get("message", {})
                chat = msg.get("chat", {})
                uid = msg.get("from", {}).get("id")
                text = msg.get("text", "").strip()
                db["offset"] = update["update_id"] + 1
                if not uid or chat.get("type") != "private" or uid != chat.get("id") or not text:
                    continue
                if not db.get("owner") and text == "/start " + code:
                    db["owner"] = uid
                    text = "/start"
                if uid == db.get("owner"):
                    save()
                    handle(text)
        except Exception as e:
            print("Сбой Telegram или обработки", type(e).__name__, getattr(e, "code", ""), flush=True)
            time.sleep(5)


def main():
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    lock = (ROOT / "lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Сначала останови бота через Ctrl+C.")
    if FILE.exists():
        db.update(json.loads(FILE.read_text()))
    action, *args = sys.argv[1:] or ["run"]
    if action == "setup":
        db["token"] = getpass("Токен нового бота от BotFather: ").strip()
        print("Подключён @" + telegram("getMe")["username"])
        save()
    elif action in ("gpt", "gem"):
        for name in args or [input("Название профиля: ")]:
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", name):
                sys.exit("Имя профиля: латинские буквы, цифры, дефис или подчёркивание.")
            if action == "gpt":
                api.login(db, name, save)
            else:
                if name in db["accounts"]:
                    sys.exit("Имя занято.")
                item = dict(kind="gem", key=getpass("Ключ Gemini API: ").strip())
                if not api.models(item, save):
                    sys.exit("Нет моделей")
                db["accounts"][name] = item
                save()
    elif action == "run" and db.get("token"):
        poll()
    else:
        print("python bot.py setup | gpt ИМЯ | gem ИМЯ | run")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except api.Problem as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f"Ошибка {type(error).__name__} {getattr(error, 'code', '')}. Проверь сеть и доступ.")
