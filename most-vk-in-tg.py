# -*- coding: utf-8 -*-
# VK Bridge Bot — мост ВКонтакте <-> Telegram.
#
# v5-надёжный-старт: главные отличия от прошлых версий —
#   • users.json пишется атомарно: файл больше не может остаться
#     обрезанным, если процесс убили в момент записи (раньше это
#     молча стирало все привязки);
#   • если users.json повреждён, бот восстанавливает его из .bak
#     и сохраняет повреждённую копию рядом (users.json.broken);
#   • при запуске в консоли видно состояние базы;
#   • когда токен не привязан, бот объясняет это прямо на карточке,
#     а не молча перерисовывает стартовый экран.
#
# Остальное как в v4: карточки «Сообщение от …» с кнопкой «Открыть
# диалог», накопление непрочитанных, склейка, фильтр чатов, двойная
# проверка токена при отвязке, спеллер, тихие часы.
#
# ВАЖНО: файл содержит токен бота — не выкладывай его в публичный
# репозиторий.
#
# Запуск: python main.py

import datetime
import html
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from urllib.parse import urlencode

import requests
import vk_api
import vk_api.utils
from vk_api.longpoll import VkLongPoll, VkEventType

# ==================== НАСТРОЙКИ ====================

TG_BOT_TOKEN = "8816589435:AAFXZCZ-A1hGO-IDdUKF2nhpCwgtULMvI0U"
API = "https://api.telegram.org/bot" + TG_BOT_TOKEN

BOT_VERSION = "v5-надёжный-старт"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
USERS_FILE = os.path.join(BASE_DIR, "users.json")
LOG_FILE = os.path.join(BASE_DIR, "bridge.log")

MAX_SENT_IDS = 5000
MAX_EPHEMERAL = 20
MAX_MAP = 100
MAX_SERVICE_CACHE = 500
LIST_LIMIT = 10

BATCH_WINDOW = 45      # сколько секунд подряд идущие сообщения склеиваются
AUTO_FIX_TEXT = True   # исправлять орфографию и ставить заглавную
SKIP_WHEN_ONLINE = False  # не пересылать в TG, когда ваш ВК-аккаунт онлайн
ONLINE_CHECK_SEC = 30  # кэш проверки онлайна, сек

EPHEMERAL_TTL = 600    # сек: срок жизни служебных сообщений
NOTIF_LIFE = 3600      # сек: сколько живёт карточка «Сообщение от …»
PENDING_LIMIT = 20     # максимум накопленных сообщений на человека

# Приложение Kate Mobile — у него осталось право на сообщения.
AUTH_CLIENT_ID = 2685278
AUTH_SCOPE = "messages,photos,video,docs,offline"

# Служебные аккаунты ВК, которые не должны попадать в диалоги.
SERVICE_NAMES = (
    "поддержка вконтакте", "служба поддержки", "поддержка",
    "vk id", "вконтакте", "kate mobile", "безопасность вконтакте",
)

logging.basicConfig(filename=LOG_FILE, level=logging.INFO,
                    format="%(asctime)s %(levelname)s: %(message)s",
                    encoding="utf-8")

users = {}
sessions = {}
tg_offset = [0]
lock = threading.Lock()

# Очередь недавно виденных message_id из ВК: защита от повторов.
recent_vk_ids = deque(maxlen=MAX_SENT_IDS)
seen_vk_ids = set()


def remember_vk_id(mid):
    """Запоминает id, вытесняя старые из множества (deque и set синхронны)."""
    if len(recent_vk_ids) == recent_vk_ids.maxlen:
        seen_vk_ids.discard(recent_vk_ids[0])
    recent_vk_ids.append(mid)
    seen_vk_ids.add(mid)


SLASH_COMMANDS = ("/start", "/list", "/stat", "/week", "/hist",
                  "/help", "/mute", "/unmute", "/unban", "/ban",
                  "/тишина", "/diag", "/token", "/r", "/приложение",
                  "/удалить", "/меню", "/кнопки", "/чистка")

APP_SETUP_INFO = (
    "🛠 **Как создать своё приложение ВК** (если нужно для других "
    "проектов — для этого бота оно не требуется):\n\n"
    "1️⃣ Открой vk.com/apps?act=manage и нажми «Создать приложение»\n"
    "2️⃣ Название — любое, категория — любая\n"
    "3️⃣ Платформа — **Standalone (мобильное приложение)**\n"
    "4️⃣ После создания зайди в «Настройки» — там будет ID приложения\n\n"
    "⚠️ **Честно о главном:** с осени 2021 ВК не выдаёт новым "
    "standalone-приложениям право на сообщения, поэтому свежий токен "
    "своего приложения для этого бота не подойдёт. Бот авторизуется "
    "через готовое приложение Kate Mobile — жми «🔑 Получить токен» "
    "на стартовом экране."
)

HELP_TEXT = (
    "📖 **Как пользоваться:**\n\n"
    "**Меню** — все кнопки управления в одном месте.\n"
    "**📋 Список** — тап по человеку открывает диалог с ним. "
    "Дальше просто пиши текст — он уйдёт в ВК и сотрётся из чата.\n"
    "Новое сообщение из ВК приходит карточкой «💬 Сообщение от …» — "
    "жми «💬 Открыть диалог», чтобы прочитать и ответить.\n"
    "Reply на входящее из ВК — ответ конкретному человеку с цитатой.\n"
    "**🔇 Мут** — без звука (или от выбранного человека в диалоге).\n"
    "**📊 Статистика / 🗓 Неделя** — кто сколько писал.\n"
    "**🕘 История** — в диалоге: последние 10 сообщений.\n"
    "**🔌 Отключить** — отвязать ВК и стереть токен.\n\n"
    "**Команды:**\n"
    "/меню — открыть меню\n"
    "ссылка с access_token= — привязать токен (сообщение удалится)\n"
    "/token <токен> — то же самое\n"
    "/удалить N и /удалить всё — чистка переписки ВК\n"
    "/чистка — пересобрать список диалогов заново\n"
    "/кнопки — снять оставшиеся кнопки со старых сообщений\n"
    "/ban, /unban — чёрный список\n"
    "/тишина 23 8 — ночной режим; /тишина off — выключить\n"
    "/diag — диагностика\n"
    "/приложение — про создание своего приложения ВК\n\n"
    "ℹ️ Свои сообщения удаляются и у собеседника (если младше 24 часов), "
    "чужие — только у вас. Фото, голосовые и файлы пересылаются "
    "в обе стороны (лимит 20 МБ). Видео из ВК приходит ссылкой."
)


def make_auth_url():
    """Прямая ссылка на страницу авторизации ВК (oauth, token-поток)."""
    params = {
        "client_id": AUTH_CLIENT_ID,
        "display": "mobile",
        "redirect_uri": "https://oauth.vk.com/blank.html",
        "scope": AUTH_SCOPE,
        "response_type": "token",
        "v": "5.131",
    }
    return "https://oauth.vk.com/authorize?" + urlencode(params)


def to_html(text):
    """**жирный** -> <b>, `код` -> <code>; сначала экранирует HTML."""
    text = html.escape(text or "")
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text, flags=re.S)
    return text


def fix_text(text):
    """Исправляет орфографию (Яндекс.Спеллер) и ставит заглавную в начале."""
    if not AUTO_FIX_TEXT:
        return text
    t = (text or "").strip()
    if not t or t.startswith("/"):
        return text
    if "://" in t or "access_token" in t:
        return text  # ссылки и токены не трогаем
    try:
        r = requests.post(
            "https://speller.yandex.net/services/spellservices.json/checkText",
            data={"text": t, "lang": "ru,en", "options": 6}, timeout=5)
        for fix in reversed(r.json()):
            w = fix.get("s")
            if w:
                t = t[:fix["pos"]] + w[0] + t[fix["pos"] + fix["len"]:]
    except Exception:
        pass  # спеллер недоступен — отправим как есть
    m = re.search(r"[а-яёa-z]", t, flags=re.I)
    if m:
        t = t[:m.start()] + t[m.start()].upper() + t[m.start() + 1:]
    return t


def vk_online(chat_id):
    """Онлайн ли ваш аккаунт ВК. Проверка кэшируется на 30 секунд."""
    p = profile(chat_id)
    now = time.time()
    cache = p.get("online_cache")
    if cache and now - cache[1] < ONLINE_CHECK_SEC:
        return cache[0]
    try:
        info = get_session(chat_id).get_api().users.get(
            user_ids=p.get("vk_id"), fields="online")[0]
        online = bool(info.get("online") or info.get("online_mobile"))
    except Exception:
        online = False
    p["online_cache"] = [online, now]
    save_users()
    return online


# ---------- «мусор» чата: всё, кроме карточки-экрана ----------

def trash_add(chat_id, mid):
    """Помечает сообщение как временный мусор чата."""
    if not mid:
        return
    p = profile(chat_id)
    p.setdefault("trash", []).append(mid)
    del p["trash"][:-500]
    save_users()


def purge_chat(chat_id):
    """Стирает всё, кроме карточки-экрана: пересланное из ВК,
    служебные сообщения, карточки-уведомления. Сбрасывает склейку."""
    p = profile(chat_id)
    keep = p.get("screen_msg_id")
    ids = set()
    for x in p.get("to_delete", []):
        ids.add(x[0] if isinstance(x, list) else x)
    ids |= {int(k) for k in p.get("map", {}).keys()}
    ids |= set(p.get("trash", []))
    ids.discard(keep)
    for mid in ids:
        delete_message(chat_id, mid)
    p["to_delete"] = []
    p["trash"] = []
    p["map"] = {}       # reply после чистки не найдёт удалённые сообщения
    p["batch"] = None
    p["pending"] = {}
    p["notifs"] = {}
    save_users()


# ---------- уведомления о новых сообщениях из ВК ----------

def notif_text(who, count):
    name = html.escape(who)
    if count > 1:
        return f"💬 **Сообщение от {name}**\nНовых сообщений: {count}"
    return f"💬 **Сообщение от {name}**"


def notif_markup(uid):
    return json.dumps({"inline_keyboard": [[
        {"text": "💬 Открыть диалог", "callback_data": f"sel:{uid}"}]]},
        ensure_ascii=False)


def notify_incoming(chat_id, uid, who, text, silent=False):
    """Сообщение из ВК не показывается сразу: копится до открытия
    диалога, а в чат летит карточка с кнопкой «Открыть диалог»."""
    p = profile(chat_id)
    now = time.time()
    notifs = p.setdefault("notifs", {})

    # подчищаем карточки, которым больше часа
    for other, n in list(notifs.items()):
        if now - n.get("ts", 0) > NOTIF_LIFE:
            delete_message(chat_id, n["mid"])
            if n["mid"] in p.get("trash", []):
                p["trash"].remove(n["mid"])
            notifs.pop(other, None)

    pend = p.setdefault("pending", {})
    lst = pend.setdefault(uid, [])
    lst.append({"t": text, "ts": now})
    del lst[:-PENDING_LIMIT]  # максимум PENDING_LIMIT последних сообщений

    n = notifs.get(uid)
    if n and now - n.get("ts", 0) <= NOTIF_LIFE:
        # карточка этого человека уже висит — обновим счётчик на месте
        n["count"] += 1
        n["ts"] = now
        try:
            r = requests.post(f"{API}/editMessageText", json={
                "chat_id": chat_id, "message_id": n["mid"],
                "text": to_html(notif_text(who, n["count"])),
                "parse_mode": "HTML",
                "reply_markup": notif_markup(uid),
            }, timeout=10)
            if r.ok or "message is not modified" in r.text:
                save_users()
                return
        except Exception:
            pass
        trash_add(chat_id, n["mid"])  # редактирование не вышло — новая

    mid = send_tg(chat_id, notif_text(who, 1), inline=[[{
        "text": "💬 Открыть диалог", "callback_data": f"sel:{uid}"}]],
        silent=silent)
    if mid:
        notifs[uid] = {"mid": mid, "count": len(lst), "ts": now}
        trash_add(chat_id, mid)  # сотрётся при выходе из диалога
    save_users()


def open_pending(chat_id, uid):
    """Показывает накопившееся на карточке диалога и убирает уведомление."""
    p = profile(chat_id)
    msgs = (p.get("pending") or {}).pop(uid, None) or []
    notif = (p.get("notifs") or {}).pop(uid, None)
    if notif:
        delete_message(chat_id, notif["mid"])
        if notif["mid"] in p.get("trash", []):
            p["trash"].remove(notif["mid"])
    save_users()
    if not msgs:
        return
    who = get_name(chat_id, uid)
    lines = [f"📬 **Непрочитанное от {html.escape(who)}**:\n"]
    for m in msgs:
        t = time.strftime("%H:%M", time.localtime(m.get("ts", 0)))
        lines.append(f"`[{t}]` {m['t'][:500]}")
    mid = send_tg(chat_id, "\n".join(lines)[:4000], silent=True)
    if mid:
        trash_add(chat_id, mid)  # сотрётся вместе с диалогом


# ---------- медиа: ВК -> Telegram и Telegram -> ВК ----------

def fetch_vk_attachments(chat_id, message_id):
    """Достаёт URL вложений из сообщения ВК."""
    api = get_session(chat_id).get_api()
    try:
        items = api.messages.getById(message_ids=message_id)["items"]
    except Exception:
        return []
    out = []
    for att in (items[0].get("attachments") or []):
        if "photo" in att:
            sizes = att["photo"].get("sizes", [])
            if sizes:
                out.append(("photo", sizes[-1]["url"]))
        elif "audio_message" in att:
            am = att["audio_message"]
            url = am.get("link_ogg") or am.get("link_mp3")
            if url:
                out.append(("voice", url))
        elif "doc" in att:
            d = att["doc"]
            out.append(("anim" if d.get("ext") == "gif" else "file",
                        d["url"]))
        elif "video" in att:
            out.append(("video", att["video"]))
    return out


def vk_send(chat_id, text, silent=False):
    """Отправка пересланного из ВК сообщения (без звука при муте)."""
    payload = {"chat_id": chat_id, "text": to_html(text)[:4000],
               "parse_mode": "HTML"}
    if silent:
        payload["disable_notification"] = True
    try:
        r = requests.post(f"{API}/sendMessage", json=payload, timeout=10)
        if r.ok:
            return r.json().get("result", {}).get("message_id")
        logging.error("TG vk_send: %s", r.text[:200])
    except Exception as e:
        logging.error("TG vk_send: %s", e)
    return None


def vk_batch_send(chat_id, uid, who, text, silent=False):
    """Сообщение от человека в Telegram (при открытом диалоге). Новые
    сообщения того же отправителя в течение BATCH_WINDOW секунд
    дописываются в одно — чат не превращается в простыню."""
    p = profile(chat_id)
    b = p.get("batch")
    now = time.time()
    fresh = (b and b.get("uid") == uid
             and now - b.get("ts", 0) <= BATCH_WINDOW)
    if fresh:
        new_text = b["text"] + "\n" + text
        if len(new_text) <= 3900:
            try:
                r = requests.post(f"{API}/editMessageText", json={
                    "chat_id": chat_id, "message_id": b["mid"],
                    "text": to_html(f"💬 **{who}**:\n{new_text}")[:4000],
                    "parse_mode": "HTML"}, timeout=10)
                if r.ok or "message is not modified" in r.text:
                    b["text"] = new_text
                    b["ts"] = now
                    save_users()
                    return b["mid"]
            except Exception:
                pass
            fresh = False  # редактирование не вышло — пришлём отдельно
    mid = vk_send(chat_id, f"💬 **{who}**:\n{text}", silent)
    if mid:
        p["batch"] = {"uid": uid, "mid": mid, "ts": now, "text": text}
        trash_add(chat_id, mid)
        p.setdefault("map", {})[str(mid)] = {"u": uid, "t": text[:100]}
        save_users()
    return mid


def tg_send_media(chat_id, kind, data, caption=None, silent=False):
    """Отправляет медиа в Telegram. Возвращает message_id или None."""
    method, field, fname = {
        "photo": ("sendPhoto", "photo", "photo.jpg"),
        "voice": ("sendVoice", "voice", "voice.ogg"),
        "anim":  ("sendAnimation", "animation", "anim.gif"),
        "file":  ("sendDocument", "document", "file.bin"),
    }[kind]
    payload = {"chat_id": chat_id}
    if silent:
        payload["disable_notification"] = True
    if caption:
        payload["caption"] = to_html(caption)[:1000]
        payload["parse_mode"] = "HTML"
    try:
        r = requests.post(f"{API}/{method}", data=payload,
                          files={field: (fname, data)}, timeout=90)
        if r.ok:
            return r.json().get("result", {}).get("message_id")
        logging.error("TG media %s: %s", method, r.text[:200])
    except Exception as e:
        logging.error("TG media: %s", e)
    return None


def download_tg_file(msg):
    """Скачивает файл из Telegram (лимит API ботов — 20 МБ)."""
    if msg.get("photo"):
        fid, fname = msg["photo"][-1]["file_id"], "photo.jpg"
    elif msg.get("voice"):
        fid, fname = msg["voice"]["file_id"], "voice.ogg"
    elif msg.get("document"):
        doc = msg["document"]
        fid, fname = doc["file_id"], doc.get("file_name") or "file.bin"
    else:
        return None, None
    try:
        r = requests.get(f"{API}/getFile", params={"file_id": fid},
                         timeout=10)
        path = r.json()["result"]["file_path"]
        blob = requests.get(
            f"https://api.telegram.org/file/bot{TG_BOT_TOKEN}/{path}",
            timeout=90).content
        return (blob, fname) if blob else (None, None)
    except Exception as e:
        logging.error("TG download: %s", e)
        return None, None


def upload_vk_attachment(chat_id, uid, kind, data, filename):
    """Загружает файл в ВК и возвращает строку attachment."""
    api = get_session(chat_id).get_api()
    peer_id = 2000000000 + uid
    try:
        if kind == "photo":
            up = api.photos.getMessagesUploadServer(peer_id=peer_id)
            r = requests.post(up["upload_url"],
                              files={"photo": (filename, data)}, timeout=90)
            j = r.json()
            saved = api.photos.saveMessagesPhoto(
                photo=j["photo"], server=j["server"], hash=j["hash"])[0]
            return f"photo{saved['owner_id']}_{saved['id']}"
        t = "audio_message" if kind == "voice" else "doc"
        up = api.docs.getMessagesUploadServer(peer_id=peer_id, type=t)
        r = requests.post(up["upload_url"],
                          files={"file": (filename, data)}, timeout=90)
        saved = api.docs.save(file=r.json()["file"], title=filename)
        doc = saved.get("audio_message") or saved.get("doc")
        return f"doc{doc['owner_id']}_{doc['id']}"
    except Exception as e:
        logging.error("VK upload: %s", e)
        return None


# ---------- определение служебных собеседников и чатов ----------

def is_service_name(name):
    low = (name or "").lower().strip()
    if not low:
        return False
    return any(s in low for s in SERVICE_NAMES)


def is_group_message(event):
    """True — сообщение из мультипользовательского чата или сообщества."""
    pid = getattr(event, "peer_id", None)
    if pid and pid >= 2000000000:
        return True
    if getattr(event, "chat_id", None):
        return True
    raw = getattr(event, "raw", None)
    if isinstance(raw, dict):
        obj = raw.get("object") or {}
        msg = obj.get("message") or obj  # старый и новый формат обновлений
        if isinstance(msg, dict) and (msg.get("peer_id") or 0) >= 2000000000:
            return True
    return False


def peer_kind(chat_id, uid):
    """'user', 'self', 'service' или 'group'."""
    if uid is None:
        return "unknown"
    if uid <= 0:
        return "group"
    if uid >= 2000000000:
        return "group"
    p = profile(chat_id)
    if uid == p.get("vk_id"):
        return "self"
    cache = p.setdefault("service_cache", {})
    if uid in cache:
        return cache[uid]
    try:
        info = get_session(chat_id).get_api().users.get(
            user_ids=uid, fields="is_bot")[0]
        name = f"{info.get('first_name', '')} {info.get('last_name', '')}".strip()
        kind = "service" if (info.get("is_bot") or is_service_name(name)) \
            else "user"
    except Exception:
        kind = "user"  # не смогли проверить — считаем живым человеком
    cache[uid] = kind
    if len(cache) > MAX_SERVICE_CACHE:
        for k in list(cache)[:-MAX_SERVICE_CACHE // 2]:
            cache.pop(k, None)
    save_users()
    return kind


# ---------- пользователи: сохранение и профиль ----------

def _hydrate_record(v):
    """Приводит запись пользователя из JSON к рабочему виду."""
    v["dialogs"] = {
        int(uid): d for uid, d in v.get("dialogs", {}).items()
        if 0 < int(uid) < 2000000000
        and not is_service_name(d.get("name", ""))
    }
    for key in ("muted_ids", "banned"):
        v[key] = [int(x) for x in v.get(key, [])]
    v.setdefault("to_delete", [])
    v["to_delete"] = [x if isinstance(x, list) else [x, 0]
                      for x in v.get("to_delete", [])]
    v.setdefault("trash", [])
    v.setdefault("map", {})
    v.setdefault("days", {})
    v["pending"] = {int(k2): val for k2, val
                    in v.get("pending", {}).items()}
    v["notifs"] = {int(k2): val for k2, val
                   in v.get("notifs", {}).items()}
    v["service_cache"] = {}
    v.pop("batch", None)


def load_users():
    """Читает базу. Если файл повреждён — пробует резервную копию,
    повреждённый оригинал сохраняет рядом для разбора."""
    for path in (USERS_FILE, USERS_FILE + ".bak"):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for k, v in data.items():
                _hydrate_record(v)
                users[int(k)] = v
            if path != USERS_FILE:
                print("⚠️ users.json повреждён — база восстановлена из "
                      "users.json.bak")
                logging.warning("users.json повреждён, восстановлен из .bak")
            return True
        except Exception as e:
            logging.exception("Не удалось прочитать %s: %s", path, e)
            try:
                shutil.copy2(path, path + ".broken")
                print(f"⚠️ Файл {os.path.basename(path)} повреждён — копия "
                      f"сохранена как {os.path.basename(path)}.broken")
            except Exception:
                pass
    print("ℹ️ users.json не найден — начинаю с пустой базы "
          "(привязки ВК придётся восстановить заново)")
    return False


def save_users():
    """Атомарная запись: сначала во временный файл, затем замена.
    Обрыв процесса не оставит обрезанный users.json."""
    with lock:
        tmp = USERS_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in users.items()},
                          f, ensure_ascii=False)
            os.replace(tmp, USERS_FILE)  # атомарно на той же ФС
        except Exception as e:
            logging.error("save_users: %s", e)


def profile(chat_id):
    return users.setdefault(chat_id, {
        "vk_token": None, "vk_id": None, "vk_name": None,
        "muted": False, "muted_ids": [], "banned": [],
        "quiet": None,
        "addressed": None, "last_sender": None, "last_dialog": None,
        "stat_day": "",
        "dialogs": {}, "days": {}, "map": {},
        "to_delete": [],
        "trash": [],
        "service_cache": {},
        "pending": {},      # непрочитанные сообщения по людям
        "notifs": {},       # карточки-уведомления по людям
        "screen": "start", "screen_msg_id": None,
    })


# ---------- Telegram: отправка и экраны ----------

def send_tg(chat_id, text, inline=None, ephemeral=False, silent=False):
    """Отправка в Telegram. ephemeral — служебное (потом стирается),
    silent — без звука, но сообщение остаётся в чате."""
    markup = None
    if inline is not None:
        markup = json.dumps(inline, ensure_ascii=False)

    mid = None
    for attempt in (1, 2):
        payload = {"chat_id": chat_id,
                   "text": (to_html(text) if attempt == 1 else text)[:4000]}
        if attempt == 1:
            payload["parse_mode"] = "HTML"
        if silent:
            payload["disable_notification"] = True
        if markup is not None:
            payload["reply_markup"] = markup
        try:
            r = requests.post(f"{API}/sendMessage", json=payload, timeout=10)
            if r.ok:
                mid = r.json().get("result", {}).get("message_id")
                break
            err = r.text[:200]
            logging.error("TG send %s (попытка %d): %s",
                          chat_id, attempt, err)
            print("TG send error:", err)
            if attempt == 1 and "can't parse" in err:
                continue  # повтор чистым текстом без разметки
            break
        except Exception as e:
            logging.error("TG send: %s", e)
            print("TG send exception:", e)
            break

    if ephemeral and mid:
        p = users.get(chat_id)
        if p is not None:
            p.setdefault("to_delete", []).append([mid, time.time()])
            del p["to_delete"][:-MAX_EPHEMERAL]
            save_users()

    return mid


def delete_message(chat_id, message_id):
    if not message_id:
        return
    try:
        r = requests.post(f"{API}/deleteMessage",
                          json={"chat_id": chat_id, "message_id": message_id},
                          timeout=10)
        if not r.ok:
            logging.error("TG delete %s: %s", chat_id, r.text[:200])
    except Exception as e:
        logging.error("TG delete: %s", e)


def cleanup(chat_id, own_message_id=None):
    p = profile(chat_id)
    for x in p.get("to_delete", []):
        delete_message(chat_id, x[0] if isinstance(x, list) else x)
    if p.get("to_delete"):
        p["to_delete"] = []
        save_users()
    if own_message_id:
        delete_message(chat_id, own_message_id)


def set_screen(chat_id, text, rows=None, screen_name=None, url_btn=None):
    """Показывает экран: редактирует карточку на месте, при неудаче
    создаёт новую. В чате всегда ровно одна карточка экрана."""
    p = profile(chat_id)
    if screen_name:
        p["screen"] = screen_name

    keyboard = {"inline_keyboard": (rows or [])
                + ([url_btn] if url_btn else [])}
    markup = json.dumps(keyboard, ensure_ascii=False)

    msg_id = p.get("screen_msg_id")
    if msg_id:
        try:
            r = requests.post(f"{API}/editMessageText", json={
                "chat_id": chat_id,
                "message_id": msg_id,
                "text": to_html(text)[:4000],
                "parse_mode": "HTML",
                "reply_markup": markup,
            }, timeout=10)
            if r.ok:
                save_users()
                return msg_id
            if "message is not modified" in r.text:
                return msg_id
        except Exception as e:
            logging.error("editMessageText: %s", e)
        delete_message(chat_id, msg_id)

    new_id = send_tg(chat_id, text, inline=keyboard)
    if new_id:
        p["screen_msg_id"] = new_id
    save_users()
    return new_id


# ---------- снятие кнопок со старых сообщений ----------

def remove_bridge_buttons(chat_id, report=True):
    p = profile(chat_id)
    mids = sorted(int(k) for k in p.get("map", {}).keys())
    if not mids:
        if report:
            send_tg(chat_id, "🧹 Сообщений с кнопками не нашлось.",
                    ephemeral=True)
        return
    ok = bad = 0
    for mid in mids:
        try:
            r = requests.post(f"{API}/editMessageReplyMarkup",
                              json={"chat_id": chat_id,
                                    "message_id": mid,
                                    "reply_markup": None},
                              timeout=10)
            if r.ok or "message is not modified" in r.text:
                ok += 1
            else:
                bad += 1
                logging.info("unbutton %s: %s", mid, r.text[:120])
        except Exception as e:
            bad += 1
            logging.error("unbutton: %s", e)
    if report:
        tail = (f"; {bad} не вышло (старше 48 часов — их можно удалить "
                f"руками или командой /удалить)." if bad else ".")
        send_tg(chat_id, f"🧹 Кнопки убраны с {ok} сообщений{tail}",
                ephemeral=True)


# ---------- экраны ----------

def screen_start(chat_id, text=None):
    """Экран без токена: приветствие + кнопка «Получить токен»."""
    if not text:
        text = (
            "👋 Привет! Это **мост ВКонтакте ↔ Telegram**.\n\n"
            "**Что я умею:**\n"
            "• новые сообщения из ВК приходят карточкой с кнопкой "
            "«Открыть диалог»\n"
            "• пересылать текст, фото, голосовые и файлы туда и обратно\n"
            "• склеивать серию сообщений в одно\n"
            "• исправлять опечатки в исходящих\n"
            "• отвечать через reply с цитатой\n"
            "• мутить людей, чёрный список, тихие часы\n"
            "• статистику переписки и историю\n"
            "• удалять сообщения из переписки ВК\n\n"
            "**Подключение (3 шага):**\n"
            "1️⃣ Нажми «🔑 Получить токен» — откроется страница ВК\n"
            "2️⃣ Войди и нажми «Разрешить». Откроется ПУСТАЯ (белая) "
            "страница — это нормально!\n"
            "3️⃣ Скопируй ИЗ АДРЕСНОЙ СТРОКИ всю ссылку целиком — "
            "от https:// и до самого конца, ничего не обрезай "
            "(в ней есть access_token=...). Пришли её в этот чат, "
            "дальше всё сделаю сам, сообщение с токеном сразу удалю\n\n"
            "💡 Если страница выглядит пустой — ссылка всё равно есть "
            "в адресной строке браузера. Проще всего: тапни по строке "
            "адреса → «Копировать» → вставь сюда.\n\n"
            "⚠️ Токен — ключ от твоего аккаунта. Хранится только локально; "
            "удалить можно кнопкой «🔌 Отключить»."
        )
    set_screen(chat_id, text, screen_name="start",
               rows=[],
               url_btn=[{"text": "🔑 Получить токен",
                         "url": make_auth_url()}])


def screen_no_token(chat_id):
    """Стартовый экран с объяснением: почему бот не реагирует на команды."""
    screen_start(
        chat_id,
        "🔑 **Токен ВК не привязан.**\n\n"
        "Именно поэтому команды пока просто стираются, а бот показывает "
        "этот экран: без привязки ВК мне нечего пересылать.\n\n"
        "Чтобы всё заработало — нажми «🔑 Получить токен» ниже и пришли "
        "ссылку сюда (шаги — на предыдущем сообщении, они те же).\n\n"
        "Если раньше всё работало, а теперь слетело — скорее всего, ВК "
        "отозвал сессию (например, из-за входа в Kate Mobile с другого "
        "устройства) или файл базы был повреждён. Привязка делается "
        "заново за минуту.")


def screen_menu(chat_id, text="🏠 **Главное меню**"):
    p = profile(chat_id)
    mute_btn = {"text": "🔊 Звук" if p.get("muted") else "🔇 Мут",
                "callback_data": "cmd:mute"}
    rows = [
        [{"text": "📋 Список", "callback_data": "cmd:list"},
         mute_btn],
        [{"text": "📊 Статистика", "callback_data": "cmd:stat"},
         {"text": "🗓 Неделя", "callback_data": "cmd:week"}],
        [{"text": "❓ Помощь", "callback_data": "cmd:help"},
         {"text": "🩺 Диагностика", "callback_data": "cmd:diag"}],
        [{"text": "🔌 Отключить", "callback_data": "cmd:unlink"}],
    ]
    set_screen(chat_id, text, rows=rows, screen_name="menu")


def info_rows():
    """Кнопка закрытия для информационных экранов."""
    return [[{"text": "❌ Закрыть", "callback_data": "cmd:menu"}]]


def screen_list(chat_id, hint="Выбери адресата:"):
    p = profile(chat_id)
    p["addressed"] = None
    save_users()
    rows, empty = build_list_rows(chat_id)
    if not rows:
        text = ("📭 **Диалогов пока нет.**\nОни появятся, как только "
                "кто-то напишет вам в ВК."
                if empty == "empty" else
                "📭 **Живых людей в диалогах не нашлось.**")
        rows = [[{"text": "🔄 Обновить", "callback_data": "cmd:list"},
                 {"text": "❌ Закрыть", "callback_data": "cmd:menu"}]]
        set_screen(chat_id, text, rows=rows, screen_name="list")
        return
    rows.append([{"text": "🔄 Обновить", "callback_data": "cmd:list"},
                 {"text": "❌ Закрыть", "callback_data": "cmd:menu"}])
    set_screen(chat_id, hint, rows=rows, screen_name="list")


def get_unread_counts(chat_id):
    try:
        data = get_session(chat_id).get_api().messages.getConversations(
            count=20)
        res = {}
        for item in data.get("items", []):
            peer = item["conversation"]["peer"]
            if peer.get("type") == "user" and 0 < peer["id"] < 2000000000:
                res[peer["id"]] = item["conversation"].get("unread_count") \
                    or 0
        return res
    except Exception:
        return {}


def build_list_rows(chat_id):
    """Собирает кнопки списка адресатов (до LIST_LIMIT человек)."""
    p = profile(chat_id)

    def only_people(source):
        return {
            uid: d for uid, d in source.items()
            if 0 < uid < 2000000000
            and uid != p.get("vk_id")
            and not is_service_name(d.get("name", ""))
        }

    dlg = only_people(p.get("dialogs", {}))
    if not dlg:
        load_recent_dialogs(chat_id)
        dlg = only_people(p.get("dialogs", {}))
    if not dlg:
        return None, "empty"

    # подтягиваем имена, которых нет в кэше или которые там заглушкой
    missing = [uid for uid, d in dlg.items()
               if not d.get("name")
               or re.fullmatch(r"id \d+", d["name"] or "")]
    if missing:
        try:
            data = get_session(chat_id).get_api().users.get(
                user_ids=",".join(map(str, missing)), fields="is_bot")
            for u in data:
                if u.get("deactivated"):
                    continue
                name = f"{u['first_name']} {u['last_name']}".strip()
                if u["id"] in dlg and name:
                    dlg[u["id"]]["name"] = name
            save_users()
        except Exception:
            logging.error("resolve names: не удалось")

    unread = get_unread_counts(chat_id)
    rows = []
    recent = sorted(dlg.items(), key=lambda x: -x[1].get("order", 0))
    for uid, d in recent:
        if peer_kind(chat_id, uid) != "user":
            continue
        dir_icon = "📤" if d.get("dir") == "out" else "📥"
        name = d.get("name") or f"id {uid}"
        badge = f" ({unread[uid]})" if unread.get(uid) else ""
        rows.append([{"text": f"{dir_icon} {name}{badge}",
                      "callback_data": f"sel:{uid}"}])
        if len(rows) >= LIST_LIMIT:
            break
    if not rows:
        return None, "nobody"
    return rows, None


def screen_dialog(chat_id, uid):
    p = profile(chat_id)
    name = html.escape(get_name(chat_id, uid))
    muted_here = "🔊" if uid in p.get("muted_ids", []) else "🔇"
    rows = [
        [{"text": f"{muted_here} Мут", "callback_data": "cmd:mute"},
         {"text": "🕘 История", "callback_data": "cmd:hist"}],
        [{"text": "🗑 Удалить N", "callback_data": "help:del"},
         {"text": "🚫 В чёрный список", "callback_data": "cmd:ban"}],
        [{"text": "⬅ К списку", "callback_data": "cmd:list"},
         {"text": "🏠 В меню", "callback_data": "cmd:menu"}],
    ]
    set_screen(chat_id,
               f"💬 **Диалог с {name}**\nПиши текст — уйдёт в ВК "
               f"и сотрётся из чата.",
               rows=rows, screen_name="dialog")


def screen_unlink(chat_id, name):
    rows = [
        [{"text": "✅ Да, отключить", "callback_data": "unlink:yes"}],
        [{"text": "❌ Отмена", "callback_data": "unlink:no"}],
    ]
    set_screen(chat_id,
               f"⚠️ Отключить **{html.escape(name)}**?\n\n"
               f"Токен будет удалён безвозвратно. Переписки в ВК не "
               f"затрагиваются — только связь с ботом.",
               rows=rows, screen_name="unlink")


# ---------- VK: сессии, имена, проверки ----------

def get_session(chat_id):
    if chat_id not in sessions:
        sessions[chat_id] = vk_api.VkApi(token=users[chat_id]["vk_token"])
    return sessions[chat_id]


def drop_session(chat_id):
    sessions.pop(chat_id, None)


def get_name(chat_id, uid):
    p = profile(chat_id)
    dlg = p.get("dialogs", {}).get(uid)
    if dlg and dlg.get("name"):
        return dlg["name"]
    try:
        info = get_session(chat_id).get_api().users.get(user_ids=uid)[0]
        name = f"{info['first_name']} {info['last_name']}"
    except Exception:
        return f"id {uid}"   # заглушку в кэш не сохраняем — попробуем позже
    if dlg is not None:
        dlg["name"] = name
        save_users()
    return name


def in_quiet_hours(p):
    q = p.get("quiet")
    if not q:
        return False
    h = datetime.datetime.now().hour
    f, t = q["from"], q["to"]
    return h >= f if f <= t else (h >= f or h < t)


def validate_token(token):
    session = vk_api.VkApi(token=token)
    try:
        me = session.get_api().users.get()[0]
    except Exception as e:
        return False, None, (
            f"❌ **Не подключилось:** токен не работает ({e}).\n\n"
            f"Возьми токен заново кнопкой «🔑 Получить токен».")
    has_messages = True
    lp_error = None
    try:
        session.method("messages.getLongPollServer")
    except Exception as e:
        has_messages = False
        lp_error = str(e)
    return True, (me["id"], f"{me['first_name']} {me['last_name']}",
                  has_messages, lp_error), None


# ---------- привязка токена ----------

def attach_token(chat_id, p, token):
    wait_id = send_tg(chat_id, "⏳ Проверяю токен…")
    ok, data, err = validate_token(token)
    if wait_id:
        delete_message(chat_id, wait_id)
    if not ok:
        send_tg(chat_id, err, ephemeral=True)
        return False

    vk_id, name, has_messages, lp_error = data

    if not has_messages:
        logging.info("Токен без права messages (%s), chat_id=%s",
                     lp_error, chat_id)
        send_tg(chat_id,
                "❌ **Не подключилось:** этот токен не умеет работать с "
                f"сообщениями (деталь: {lp_error}).\n\n"
                "Возьми токен заново кнопкой «🔑 Получить токен».",
                ephemeral=True)
        return False

    p.update({"vk_token": token, "vk_id": vk_id, "vk_name": name})
    p["service_cache"] = {}
    save_users()

    screen_menu(chat_id,
                f"✅ **Всё подключено, работает!**\n\n"
                f"Аккаунт: **{html.escape(name)}**. "
                f"Сообщения из ВК пойдут сюда.\n"
                f"Открой «📋 Список» и выбери, кому писать.")
    start_vk_listener(chat_id)
    return True


def extract_token(text):
    m = re.search(r"access_token=([A-Za-z0-9_.\-]+)", text or "")
    return m.group(1) if m else None


# ---------- VK: приём сообщений ----------

def start_vk_listener(chat_id):
    threading.Thread(target=vk_listener, args=(chat_id,), daemon=True).start()


def vk_listener(chat_id):
    while chat_id in users and users[chat_id].get("vk_token"):
        try:
            session = get_session(chat_id)
            api = session.get_api()
            logging.info("VK listener %s: запущен", chat_id)
            for event in VkLongPoll(session).listen():
                # токен отвязали — слушатель больше не нужен
                if not (chat_id in users and users[chat_id].get("vk_token")):
                    return
                if event.type != VkEventType.MESSAGE_NEW or not event.to_me:
                    continue
                if is_group_message(event):
                    logging.info("VK %s: пропущено: чат/сообщество",
                                 chat_id)
                    continue
                logging.info("VK event %s: от %s, peer=%s, msg_id=%s",
                             chat_id, event.user_id,
                             getattr(event, "peer_id", "?"),
                             event.message_id)
                if not (0 < event.user_id < 2000000000):
                    continue  # только ЛС с людьми
                if event.user_id == users[chat_id].get("vk_id"):
                    continue  # свои же исходящие — мимо
                if peer_kind(chat_id, event.user_id) != "user":
                    continue  # поддержка, боты — мимо
                if event.message_id in seen_vk_ids:
                    continue
                remember_vk_id(event.message_id)
                process_vk_message(chat_id, api, event)
        except vk_api.exceptions.VkApiError as e:
            s = str(e)
            if "Access denied" in s or "[5]" in s or "[15]" in s:
                logging.error("VK %s: %s", chat_id, e)
                p = profile(chat_id)
                p["vk_token"] = None
                p["addressed"] = None
                save_users()
                drop_session(chat_id)
                try:
                    screen_start(chat_id,
                                 "⛔ **ВК закрыл доступ:** токен отозван "
                                 "или не имеет прав.\n\nНажми «🔑 Получить "
                                 "токен», чтобы подключить заново.")
                except Exception:
                    pass
                return
            logging.error("VK %s: %s", chat_id, e)
            time.sleep(30)
        except Exception:
            logging.exception("VK listener %s", chat_id)
            time.sleep(30)


def reset_day(chat_id):
    today = datetime.date.today().isoformat()
    p = users[chat_id]
    if p.get("stat_day") != today:
        if p.get("stat_day"):
            p.setdefault("days", {})[p["stat_day"]] = {
                str(u): d.get("count", 0)
                for u, d in p.get("dialogs", {}).items() if d.get("count")}
            p["days"] = dict(sorted(p["days"].items())[-7:])
        p["stat_day"] = today
        for d in p.get("dialogs", {}).values():
            d["count"] = 0
        save_users()


def process_vk_message(chat_id, api, event):
    uid = event.user_id
    if not (0 < uid < 2000000000):
        return  # страховка: чаты и сообщества не проходят
    p = profile(chat_id)
    if not p.get("vk_token"):
        return  # токен уже отвязан — сообщение не пересылаем

    if uid in p.get("banned", []):
        return

    who = get_name(chat_id, uid)

    reset_day(chat_id)
    dlg = p["dialogs"]
    new_order = max((d.get("order", 0) for d in dlg.values()),
                    default=0) + 1
    if uid not in dlg:
        dlg[uid] = {"name": who, "count": 0, "order": new_order, "dir": "in"}
    else:
        if dlg[uid].get("name") != who:
            dlg[uid]["name"] = who
        dlg[uid]["dir"] = "in"
    dlg[uid]["count"] = dlg[uid].get("count", 0) + 1
    dlg[uid]["order"] = new_order
    p["last_sender"] = uid
    save_users()

    silent = p["muted"] or uid in p.get("muted_ids", []) or in_quiet_hours(p)

    if SKIP_WHEN_ONLINE and vk_online(chat_id):
        try:
            api.messages.markAsRead(peer_id=uid)
        except Exception:
            pass
        logging.info("VK->TG %s пропущено: вы онлайн в ВК", chat_id)
        return

    text_in = (event.text or "").strip()
    attachments = fetch_vk_attachments(chat_id, event.message_id)

    in_dialog = (p.get("screen") == "dialog" and p.get("addressed") == uid)
    if in_dialog:
        if text_in:
            vk_batch_send(chat_id, uid, who, text_in, silent)
    elif text_in:
        notify_incoming(chat_id, uid, who, text_in, silent)

    for kind, data in attachments:
        if kind == "video":
            vk_batch_send(chat_id, uid, who,
                          f"🎬 видео: vk.com/video{data['owner_id']}_"
                          f"{data['id']}", silent)
            continue
        try:
            blob = requests.get(data, timeout=90).content
        except Exception:
            continue
        mid = tg_send_media(chat_id, kind, blob, f"💬 {who}:", silent)
        if mid:
            trash_add(chat_id, mid)
            p.setdefault("map", {})[str(mid)] = {
                "u": uid, "t": "📷 фото" if kind == "photo" else "📎 файл"}
            save_users()

    try:
        api.messages.markAsRead(peer_id=uid)
    except Exception:
        pass


def send_to_vk(chat_id, text, quoted=None, attachment=None):
    """Отправляет текст в ВК. Возвращает True, если ушло успешно."""
    p = profile(chat_id)
    uid = p.get("addressed")
    if not uid:
        send_tg(chat_id, "Сначала открой «📋 Список» и выбери адресата.",
                ephemeral=True)
        return False
    text = fix_text(text)
    name = get_name(chat_id, uid)
    if quoted:
        text = f"↩ Ответ на: «{quoted}»\n" + text
    try:
        get_session(chat_id).get_api().messages.send(
            user_id=uid, message=text, attachment=attachment or "",
            random_id=vk_api.utils.get_random_id())

        dlg = p.setdefault("dialogs", {})
        new_order = max((d.get("order", 0) for d in dlg.values()),
                        default=0) + 1
        if uid not in dlg:
            dlg[uid] = {"name": name, "count": 0, "order": new_order,
                        "dir": "out"}
        else:
            dlg[uid]["order"] = new_order
            dlg[uid]["dir"] = "out"
        p["batch"] = None  # своё сообщение не приклеится к чужому

        save_users()
        send_tg(chat_id, f"✅ Ушло: **{html.escape(name)}**",
                ephemeral=True)
        return True
    except vk_api.exceptions.ApiError as e:
        send_tg(chat_id, f"❌ Не отправилось **{html.escape(name)}**: {e}",
                ephemeral=True)
        return False


# ---------- VK: удаление сообщений ----------

def delete_recent_vk_messages(chat_id, count):
    p = profile(chat_id)
    uid = p.get("addressed")
    if not uid:
        send_tg(chat_id, "Сначала выбери адресата: «📋 Список».",
                ephemeral=True)
        return
    name = html.escape(get_name(chat_id, uid))
    api = get_session(chat_id).get_api()
    try:
        items = api.messages.getHistory(user_id=uid, count=count,
                                        rev=0)["items"]
    except Exception as e:
        send_tg(chat_id, f"❌ Не смог получить историю: {e}", ephemeral=True)
        return
    mine_deleted, others_deleted, errors = 0, 0, 0
    for it in items:
        mid = it.get("id")
        if not mid:
            continue
        try:
            if it.get("out"):
                api.messages.delete(message_ids=mid, delete_for_all=1)
                mine_deleted += 1
            else:
                api.messages.delete(message_ids=mid)
                others_deleted += 1
        except Exception:
            errors += 1
    send_tg(chat_id,
            f"🗑 Удалено в диалоге с **{name}**: "
            f"своих — {mine_deleted} (у обоих), "
            f"чужих — {others_deleted} (только у вас), "
            f"не удалось — {errors}.",
            ephemeral=True)


def clear_dialog_vk(chat_id):
    p = profile(chat_id)
    uid = p.get("addressed")
    if not uid:
        send_tg(chat_id, "Сначала выбери адресата: «📋 Список».",
                ephemeral=True)
        return
    name = html.escape(get_name(chat_id, uid))
    api = get_session(chat_id).get_api()
    try:
        api.messages.deleteConversation(user_id=uid)
        send_tg(chat_id,
                f"🗑 Вся переписка с **{name}** удалена (только у вас: "
                f"у собеседника его сообщения останутся).",
                ephemeral=True)
    except Exception as e:
        send_tg(chat_id, f"❌ Очистить не вышло: {e}", ephemeral=True)


# ---------- статистика, история, диагностика ----------

def stat_day(chat_id):
    p = profile(chat_id)
    dlg = p.get("dialogs", {})
    if not any(d.get("count") for d in dlg.values()):
        set_screen(chat_id, "📊 **Сегодня сообщений ещё не было.**",
                   rows=info_rows(), screen_name="info")
        return
    total = sum(d.get("count", 0) for d in dlg.values())
    top = sorted(dlg.items(), key=lambda x: -x[1].get("count", 0))[:5]
    lines = [f"📊 **Сегодня: {total} сообщ.**"]
    for uid, d in top:
        if d.get("count"):
            lines.append(f"• {html.escape(d.get('name') or 'id ' + str(uid))}"
                         f" — {d['count']}")
    set_screen(chat_id, "\n".join(lines), rows=info_rows(),
               screen_name="info")


def stat_week(chat_id):
    p = profile(chat_id)
    totals = {}
    for day, counts in p.get("days", {}).items():
        for uid_s, c in counts.items():
            uid = int(uid_s)
            if not (0 < uid < 2000000000):
                continue
            totals[uid] = totals.get(uid, 0) + c
    for uid, d in p.get("dialogs", {}).items():
        if not (0 < uid < 2000000000):
            continue
        totals[uid] = totals.get(uid, 0) + d.get("count", 0)
    if not totals:
        set_screen(chat_id, "🗓 **За неделю переписки ещё не было.**",
                   rows=info_rows(), screen_name="info")
        return
    top = sorted(totals.items(), key=lambda x: -x[1])[:10]
    lines = [f"🗓 **Сообщений за 7 дней: {sum(totals.values())}**"]
    for uid, c in top:
        lines.append(f"• {html.escape(get_name(chat_id, uid))} — {c}")
    set_screen(chat_id, "\n".join(lines), rows=info_rows(),
               screen_name="info")


def history_cmd(chat_id):
    p = profile(chat_id)
    uid = p.get("addressed") or p.get("last_dialog")
    if not uid:
        set_screen(chat_id, "Сначала выбери чат: «📋 Список».",
                   rows=info_rows(), screen_name="info")
        return
    name = html.escape(get_name(chat_id, uid))
    try:
        items = get_session(chat_id).get_api().messages.getHistory(
            user_id=uid, count=10, rev=0)["items"]
    except Exception as e:
        set_screen(chat_id, f"❌ История недоступна: {e}",
                   rows=info_rows(), screen_name="info")
        return
    lines = [f"🕘 Последние сообщения с **{name}**:\n"]
    for it in reversed(items):
        who = "Вы" if it.get("out") else name
        t = time.strftime("%d.%m %H:%M", time.localtime(it.get("date", 0)))
        txt = html.escape(it.get("text") or "(медиа)")
        lines.append(f"`[{t}]` {who}: {txt[:200]}")
    rows = [
        [{"text": "⬅ В диалог", "callback_data": "cmd:back"}],
        [{"text": "❌ Закрыть", "callback_data": "cmd:menu"}],
    ]
    set_screen(chat_id, "\n".join(lines), rows=rows, screen_name="info")


def diag_cmd(chat_id):
    p = profile(chat_id)
    lines = ["🩺 **Диагностика**"]
    if p.get("vk_token"):
        try:
            me = get_session(chat_id).get_api().users.get(fields="online")[0]
            lines.append(f"✅ Токен живой: {me['first_name']} "
                         f"{me['last_name']}")
        except Exception as e:
            lines.append(f"❌ VK: {e}")
        try:
            get_session(chat_id).method("messages.getLongPollServer")
            lines.append("✅ Право на сообщения: есть")
        except Exception as e:
            lines.append(f"❌ Право на сообщения: нет ({e})\n"
                         "⚠️ Возьми токен заново: «🔑 Получить токен»")
    else:
        lines.append("❌ Токен не привязан — это и есть причина, почему "
                     "команды стираются")
    lines.append(f"🔇 Глобальный мут: {'вкл' if p['muted'] else 'выкл'}; "
                 f"заглушено людей: {len(p.get('muted_ids', []))}; "
                 f"в чёрном списке: {len(p.get('banned', []))}")
    if p.get("quiet"):
        lines.append(f"🌙 Тихие часы: с {p['quiet']['from']}:00 "
                     f"до {p['quiet']['to']}:00")
    else:
        lines.append("🌙 Тихие часы: выключены")
    set_screen(chat_id, "\n".join(lines), rows=info_rows(),
               screen_name="info")


# ---------- действия кнопок ----------

def toggle_mute(chat_id, p):
    uid = p.get("addressed") if p.get("screen") == "dialog" else None
    if uid:
        if uid in p.get("muted_ids", []):
            p["muted_ids"].remove(uid)
            save_users()
            name = html.escape(get_name(chat_id, uid))
            screen_dialog(chat_id, uid)
            send_tg(chat_id, f"🔊 От **{name}** уведомления снова приходят.",
                    ephemeral=True)
        else:
            p.setdefault("muted_ids", []).append(uid)
            save_users()
            name = html.escape(get_name(chat_id, uid))
            screen_dialog(chat_id, uid)
            send_tg(chat_id, f"🔇 От **{name}** больше не будет уведомлений.",
                    ephemeral=True)
    else:
        p["muted"] = not p.get("muted", False)
        save_users()
        if p["muted"]:
            screen_menu(chat_id, "🔇 **Уведомления от всех выключены.**\n\n"
                                 "Письма из ВК по-прежнему приходят, "
                                 "но без звука.")
        else:
            screen_menu(chat_id, "🔊 **Уведомления включены.**")


def confirm_unlink(chat_id, p, yes):
    if yes:
        p.update({"vk_token": None, "vk_id": None, "vk_name": None,
                  "addressed": None, "last_dialog": None})
        save_users()
        drop_session(chat_id)
        screen_start(chat_id,
                     "🔌 **ВК отключён, токен стёрт.**\n\n"
                     "Нажми «🔑 Получить токен», чтобы подключить заново.")
    else:
        screen_menu(chat_id)


def handle_callback(cb):
    chat_id = cb["message"]["chat"]["id"]
    data = cb.get("data", "")
    p = profile(chat_id)

    # выход из диалога или закрытие инфо-экрана — чистим чат
    if data in ("cmd:list", "cmd:menu") \
            and p.get("screen") in ("dialog", "info"):
        purge_chat(chat_id)

    if data == "unlink:yes":
        purge_chat(chat_id)

    try:
        requests.post(f"{API}/answerCallbackQuery",
                      json={"callback_query_id": cb["id"]}, timeout=5)
    except Exception:
        pass
    cleanup(chat_id)

    if data == "unlink:yes":
        confirm_unlink(chat_id, p, yes=True)
    elif data == "unlink:no":
        confirm_unlink(chat_id, p, yes=False)
    elif data.startswith("sel:"):
        try:
            uid = int(data[4:])
        except ValueError:
            return
        p["addressed"] = uid
        p["last_dialog"] = uid
        save_users()
        screen_dialog(chat_id, uid)
        open_pending(chat_id, uid)
    elif data.startswith("cmd:"):
        action = data[4:]
        if action == "list":
            reset_day(chat_id)
            screen_list(chat_id)
        elif action == "menu":
            p["addressed"] = None
            save_users()
            screen_menu(chat_id)
        elif action == "mute":
            toggle_mute(chat_id, p)
        elif action == "stat":
            reset_day(chat_id)
            stat_day(chat_id)
        elif action == "week":
            reset_day(chat_id)
            stat_week(chat_id)
        elif action == "back":
            uid = p.get("addressed") or p.get("last_dialog")
            if uid:
                p["addressed"] = uid
                save_users()
                screen_dialog(chat_id, uid)
            else:
                screen_menu(chat_id)
        elif action == "hist":
            history_cmd(chat_id)
        elif action == "help":
            set_screen(chat_id, HELP_TEXT, rows=info_rows(),
                       screen_name="info")
        elif action == "diag":
            diag_cmd(chat_id)
        elif action == "unlink":
            if p.get("vk_token"):
                screen_unlink(chat_id, p.get("vk_name") or "ВК")
            else:
                screen_no_token(chat_id)
        elif action == "ban":
            uid = p.get("addressed")
            if not uid:
                return
            if uid not in p.setdefault("banned", []):
                p["banned"].append(uid)
                if uid in p.get("muted_ids", []):
                    p["muted_ids"].remove(uid)
                save_users()
                name = html.escape(get_name(chat_id, uid))
                screen_list(chat_id,
                            f"🚫 **{name}** в чёрном списке — сообщения "
                            f"игнорируются молча.")
    elif data.startswith("help:"):
        if data[5:] == "del":
            set_screen(chat_id,
                       "Формат: `/удалить 5` — убрать последние 5 "
                       "сообщений\n`/удалить всё` — стереть всю переписку "
                       "с адресатом\n\nСвои сообщения удаляются и у "
                       "собеседника (если младше 24 часов по правилам ВК), "
                       "чужие — только у вас.",
                       rows=info_rows(), screen_name="info")


# ---------- входящие сообщения Telegram ----------

def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    p = profile(chat_id)
    is_command = text in SLASH_COMMANDS \
        or text.startswith("/тишина") \
        or text.startswith("/token") or text.startswith("/r ") \
        or text.startswith("/удалить")

    cleanup(chat_id, own_message_id=msg["message_id"]
            if (is_command or not p.get("vk_token")) else None)

    # видео, стикеры и аудио из Telegram не пересылаем
    if any(msg.get(k) for k in ("video", "sticker", "audio")):
        send_tg(chat_id,
                "ℹ️ Видео, стикеры и аудио не пересылаются — "
                "отправь фото, голосовое или файл.", ephemeral=True)
        return
    if msg.get("photo") or msg.get("voice") or msg.get("document"):
        if not p.get("addressed"):
            send_tg(chat_id, "Сначала выбери адресата: «📋 Список».",
                    ephemeral=True)
            return
        quote = None
        reply = msg.get("reply_to_message")
        if reply:
            q = p.get("map", {}).get(str(reply["message_id"]))
            if q and q.get("t"):
                quote = q["t"]
        for kind in ("photo", "voice", "document"):
            if not msg.get(kind):
                continue
            blob, fname = download_tg_file(msg)
            if blob is None:
                send_tg(chat_id, "❌ Не смог скачать файл (лимит 20 МБ).",
                        ephemeral=True)
                continue
            att = upload_vk_attachment(chat_id, p["addressed"], kind,
                                       blob, fname)
            if att:
                ok = send_to_vk(chat_id, msg.get("caption") or "",
                                quoted=quote, attachment=att)
                if ok:
                    delete_message(chat_id, msg["message_id"])
            else:
                send_tg(chat_id, "❌ Загрузка в ВК не удалась.",
                        ephemeral=True)
        return

    if not text:
        return

    if text == "/start":
        if p.get("vk_token"):
            screen_menu(chat_id,
                        f"🟢 ВК уже подключён: "
                        f"**{html.escape(p['vk_name'])}**.")
        else:
            screen_no_token(chat_id)
        return

    if text == "/меню":
        if p.get("screen") == "dialog":
            purge_chat(chat_id)
        if p.get("vk_token"):
            screen_menu(chat_id)
        else:
            screen_no_token(chat_id)
        return

    if text == "/приложение":
        send_tg(chat_id, APP_SETUP_INFO, ephemeral=True)
        return

    if text == "/кнопки":
        remove_bridge_buttons(chat_id)
        return

    if text.startswith("/token"):
        delete_message(chat_id, msg["message_id"])
        parts = text.split(" ", 1)
        if len(parts) < 2:
            send_tg(chat_id, "Пришли так: `/token <токен>`\n"
                             "Или нажми «🔑 Получить токен» и пришли "
                             "ссылку целиком.", ephemeral=True)
            return
        raw = parts[1].strip()
        token = extract_token(raw) or raw
        attach_token(chat_id, p, token)
        return

    if is_command:
        dispatch_command(chat_id, text)
        return

    # прислали ссылку с токеном целиком: удаляем сразу,
    # чтобы токен не оставался в переписке
    token = extract_token(text)
    if token:
        delete_message(chat_id, msg["message_id"])
        attach_token(chat_id, p, token)
        return

    if not p.get("vk_token"):
        screen_no_token(chat_id)
        return

    # reply на входящее: адресат переключается на автора сообщения
    reply = msg.get("reply_to_message")
    if reply:
        q = p.get("map", {}).get(str(reply["message_id"]))
        if q:
            p["addressed"] = q["u"]
            save_users()

    if p.get("addressed"):
        quote = None
        if reply:
            q = p.get("map", {}).get(str(reply["message_id"]))
            if q and q.get("t"):
                quote = q["t"]
        ok = send_to_vk(chat_id, text, quoted=quote)
        if ok:
            delete_message(chat_id, msg["message_id"])
    else:
        send_tg(chat_id, "Выбери, кому писать: «📋 Список» в меню (/меню) "
                         "или reply на входящее из ВК.", ephemeral=True)


def load_recent_dialogs(chat_id, limit=20):
    try:
        api = get_session(chat_id).get_api()
        data = api.messages.getConversations(count=limit, extended=1)
        people = {}
        for u in data.get("profiles", []):
            name = f'{u["first_name"]} {u["last_name"]}'.strip()
            people[u["id"]] = {
                "name": name,
                "bot": bool(u.get("is_bot")) or is_service_name(name),
            }
    except Exception as e:
        logging.error("getConversations: %s", e)
        return False
    p = profile(chat_id)
    dlg = p["dialogs"]
    top_order = max((d.get("order", 0) for d in dlg.values()), default=0)
    changed = False
    for i, item in enumerate(data.get("items", [])):
        peer = item["conversation"]["peer"]
        if peer.get("type") != "user":
            continue  # чаты и сообщества не попадают в список
        peer_id = peer["id"]
        if not (0 < peer_id < 2000000000) or peer_id == p.get("vk_id"):
            continue
        info = people.get(peer_id, {})
        if info.get("bot"):
            continue
        if peer_id not in dlg:
            dlg[peer_id] = {"name": info.get("name") or f"id {peer_id}",
                            "count": 0, "order": top_order - i,
                            "dir": "out"
                            if item["conversation"]["out_read"] else "in"}
            changed = True
    if changed:
        save_users()
    return True


def dispatch_command(chat_id, text):
    p = profile(chat_id)

    if text == "/list":
        if p.get("screen") == "dialog":
            purge_chat(chat_id)
        reset_day(chat_id)
        screen_list(chat_id)
    elif text == "/кнопки":
        remove_bridge_buttons(chat_id)
    elif text == "/чистка":
        p["dialogs"] = {}
        save_users()
        if load_recent_dialogs(chat_id):
            screen_list(chat_id, "🧹 Список очищен и собран заново "
                                 "из живых переписок.")
        else:
            screen_list(chat_id, "🧹 Список очищен; появится по мере "
                                 "переписки.")
    elif text == "/mute":
        if p.get("addressed"):
            if p["addressed"] not in p.setdefault("muted_ids", []):
                p["muted_ids"].append(p["addressed"])
                save_users()
            send_tg(chat_id,
                    f"🔇 От {html.escape(get_name(chat_id, p['addressed']))} "
                    f"уведомлений больше не будет.", ephemeral=True)
        else:
            p["muted"] = True
            save_users()
            send_tg(chat_id, "🔇 Уведомления от всех выключены.",
                    ephemeral=True)
    elif text == "/unmute":
        if p.get("addressed"):
            if p["addressed"] in p.get("muted_ids", []):
                p["muted_ids"].remove(p["addressed"])
                save_users()
            send_tg(chat_id,
                    f"🔊 От {html.escape(get_name(chat_id, p['addressed']))} "
                    f"уведомления снова приходят.", ephemeral=True)
        else:
            p["muted"] = False
            save_users()
            send_tg(chat_id, "🔊 Уведомления включены.", ephemeral=True)
    elif text == "/stat":
        reset_day(chat_id)
        stat_day(chat_id)
    elif text == "/week":
        reset_day(chat_id)
        stat_week(chat_id)
    elif text == "/hist":
        history_cmd(chat_id)
    elif text == "/help":
        send_tg(chat_id, HELP_TEXT, ephemeral=True)
    elif text == "/diag":
        diag_cmd(chat_id)
    elif text == "/ban":
        uid = p.get("addressed")
        if not uid:
            send_tg(chat_id, "Сначала выбери адресата: «📋 Список».",
                    ephemeral=True)
            return
        if uid not in p.setdefault("banned", []):
            p["banned"].append(uid)
            if uid in p.get("muted_ids", []):
                p["muted_ids"].remove(uid)
            save_users()
            send_tg(chat_id,
                    f"🚫 {html.escape(get_name(chat_id, uid))} "
                    f"в чёрном списке — сообщения игнорируются молча.",
                    ephemeral=True)
    elif text == "/unban":
        uid = p.get("addressed")
        if uid in p.get("banned", []):
            p["banned"].remove(uid)
            save_users()
            send_tg(chat_id, f"✅ {html.escape(get_name(chat_id, uid))} "
                             f"разблокирован.", ephemeral=True)
        else:
            send_tg(chat_id, "Этот человек не в чёрном списке.",
                    ephemeral=True)
    elif text.startswith("/удалить"):
        parts = text.split()
        arg = parts[1].lower() if len(parts) > 1 else ""
        if arg in ("всё", "все"):
            clear_dialog_vk(chat_id)
        elif arg.isdigit() and int(arg) > 0:
            delete_recent_vk_messages(chat_id, min(int(arg), 200))
        else:
            send_tg(chat_id,
                    "Формат: `/удалить 5` — убрать последние 5 сообщений\n"
                    "`/удалить всё` — стереть всю переписку с адресатом\n\n"
                    "Свои сообщения удаляются и у собеседника (если младше "
                    "24 часов по правилам ВК), чужие — только у вас.",
                    ephemeral=True)
    elif text.startswith("/тишина"):
        parts = text.split()
        if len(parts) == 1 or parts[1].lower() == "off":
            p["quiet"] = None
            save_users()
            send_tg(chat_id, "🌙 Тихие часы выключены.", ephemeral=True)
        elif len(parts) >= 3:
            try:
                frm, to = int(parts[1]), int(parts[2])
                if not (0 <= frm <= 23 and 0 <= to <= 23):
                    raise ValueError
                p["quiet"] = {"from": frm, "to": to}
                save_users()
                send_tg(chat_id, f"🌙 Тишина с {frm}:00 до {to}:00 — "
                                 f"уведомления в это время не приходят.",
                        ephemeral=True)
            except ValueError:
                send_tg(chat_id, "Формат: `/тишина 23 8` (или off)",
                        ephemeral=True)
        else:
            send_tg(chat_id, "Формат: `/тишина 23 8` (или off)",
                    ephemeral=True)
    elif text == "/r" or text.startswith("/r "):
        arg = text[2:].strip()
        parts = arg.split(" ", 1)
        if parts and parts[0].isdigit():
            match = [u for u, d in p.get("dialogs", {}).items()
                     if d.get("order") == int(parts[0])
                     and 0 < u < 2000000000]
            if match:
                p["addressed"] = match[0]
                arg = parts[1] if len(parts) > 1 else ""
                save_users()
        elif not p.get("addressed") and p.get("last_sender"):
            p["addressed"] = p["last_sender"]
            save_users()
        if not p.get("addressed"):
            send_tg(chat_id, "Адресат не выбран. Нажми «📋 Список».",
                    ephemeral=True)
            return
        if not arg:
            send_tg(chat_id,
                    f"Адресат: **{html.escape(get_name(chat_id, p['addressed']))}**.",
                    ephemeral=True)
            return
        send_to_vk(chat_id, arg)


# ---------- фоновые потоки ----------

def tg_listener():
    while True:
        try:
            r = requests.get(f"{API}/getUpdates",
                             params={"offset": tg_offset[0], "timeout": 25},
                             timeout=30)
            if not r.ok and "409" in r.text:
                print("КОНФЛИКТ 409: запущены две копии бота. "
                      "Закройте все окна, оставьте одно.")
                logging.error("TG 409: другая копия бота держит getUpdates")
            for u in r.json().get("result", []):
                tg_offset[0] = u["update_id"] + 1
                if "callback_query" in u:
                    handle_callback(u["callback_query"])
                    continue
                if "message" in u:
                    handle_message(u["message"])
        except Exception as e:
            logging.error("TG listener: %s", e)
            time.sleep(5)


def backup_thread():
    while True:
        try:
            if os.path.exists(USERS_FILE):
                shutil.copy2(USERS_FILE, USERS_FILE + ".bak")
        except Exception as e:
            logging.error("backup: %s", e)
        time.sleep(6 * 3600)


def janitor():
    """Стирает служебные сообщения старше 10 минут."""
    while True:
        time.sleep(60)
        try:
            now = time.time()
            for chat_id, p in list(users.items()):
                stale = [x for x in p.get("to_delete", [])
                         if now - (x[1] if isinstance(x, list) else 0)
                         > EPHEMERAL_TTL]
                if not stale:
                    continue
                for x in stale:
                    delete_message(chat_id, x[0])
                p["to_delete"] = [x for x in p.get("to_delete", [])
                                  if x not in stale]
                save_users()
        except Exception:
            logging.exception("janitor")


def main():
    load_users()

    threading.Thread(target=tg_listener, daemon=True).start()
    threading.Thread(target=backup_thread, daemon=True).start()
    threading.Thread(target=janitor, daemon=True).start()
    with_token = sum(1 for v in users.values() if v.get("vk_token"))
    logging.info("Бот запущен (%s), пользователей: %d, с ВК: %d",
                 BOT_VERSION, len(users), with_token)
    print(f"Бот запущен ({BOT_VERSION}).")
    print(f"База: пользователей {len(users)}, с привязанным ВК: {with_token}")
    if not users:
        print("⚠️ База пустая — старые привязки не загрузились. "
              "Проверь наличие users.json рядом со скриптом.")
    for chat_id in list(users):
        if users[chat_id].get("vk_token"):
            start_vk_listener(chat_id)
            remove_bridge_buttons(chat_id, report=False)  # тихая чистка
            screen_menu(chat_id, "🟢 **Бот на связи.**\n\n"
                                 "Выбери адресата: «📋 Список».")
        else:
            screen_start(chat_id)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
