"""Ядро мессенджера: пользователи, чаты, сообщения, файлы и правила доступа.

HTTP-сервер — core/http.py, вход и сессии — core/auth.py, секретные чаты — core/secret.py,
маршруты чатов и сообщений — core/routes.py. Только стандартная библиотека Python.
"""
import contextlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import traceback

from . import i18n, security
from .db import DB
from .errors import HttpError  # noqa: F401  (его импортируют плагины)
from .events import Hub
from .plugins import PluginManager

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")
PLUGINS_DIR = os.path.join(BASE_DIR, "plugins")

IMAGE_MIME = re.compile(r"image/(png|jpeg|gif|webp)")
VIDEO_MIME = re.compile(r"video/(mp4|webm|ogg|quicktime)")
MAX_TEXT = 4000
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "25")) * 1024 * 1024
USER_QUOTA = int(os.environ.get("USER_QUOTA_MB", "1024")) * 1024 * 1024
MAX_GROUP = 500
MAX_UPLOADS, MAX_UPLOADS_PER_USER = 8, 2
TTL_CHOICES = (0, 86400, 604800, 2592000)                        # обычные чаты: выкл, день, неделя, месяц
PRIVACY = {                                                      # ключ -> (варианты, по умолчанию)
    "last_seen": (("everyone", "contacts", "nobody"), "everyone"),
    "photo": (("everyone", "contacts", "nobody"), "everyone"),
    "groups": (("everyone", "contacts", "nobody"), "everyone"),
    "messages": (("everyone", "contacts"), "everyone"),
}
SERVICE_BOT = "messenger_service"
RESERVED = {SERVICE_BOT, "admin", "administrator", "support", "security", "system", "moderator", "telegram"}


class Messenger:
    """Вся бизнес-логика. Плагины обращаются к ней через PluginAPI."""

    def __init__(self, data_dir):
        os.makedirs(data_dir, mode=0o700, exist_ok=True)
        self.data_dir = data_dir
        self.upload_dir = os.path.join(data_dir, "uploads")
        os.makedirs(self.upload_dir, mode=0o700, exist_ok=True)
        self.db = DB(os.path.join(data_dir, "messenger.db"))
        self.hub = Hub()
        self.limits = security.RateLimiter()
        self.plugins = PluginManager(self)
        self.routes = []
        self._ctx = threading.local()
        self._stop = threading.Event()
        self._uploads = {}
        self._uploads_lock = threading.Lock()
        self.service_bot = self._ensure_service_bot()

        from . import auth, routes, secret
        auth.register(self)
        routes.register(self)
        secret.register(self)

    # ================================================================ роутинг
    def add_route(self, method, path, fn, auth=True, raw=False, locked_ok=False):
        pattern = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path)
        self.routes.append((method.upper(), re.compile(pattern), fn, auth, raw, locked_ok))

    def route(self, method, path, auth=True, raw=False, locked_ok=False):
        def deco(fn):
            self.add_route(method, path, fn, auth, raw, locked_ok)
            return fn
        return deco

    @property
    def current_session(self):
        """Сессия обрабатываемого запроса (id) — к ней привязаны секретные чаты."""
        return getattr(self._ctx, "session_id", None)

    @current_session.setter
    def current_session(self, value):
        self._ctx.session_id = value

    def limit(self, key, limit, window):
        wait = self.limits.hit(key, limit, window)
        if wait:
            raise HttpError(429, "err.flood", extra={"retry_after": wait}, seconds=wait)

    # ================================================================ пользователи
    def _ensure_service_bot(self):
        bot = self.db.one("SELECT * FROM users WHERE username = ?", (SERVICE_BOT,))
        if bot and not bot["is_bot"]:     # имя успел занять человек до обновления
            self.db.execute("UPDATE users SET username = ? WHERE id = ?", (f"user_{bot['id']}", bot["id"]))
            bot = None
        return bot or self.create_user(SERVICE_BOT, None, "Messenger", is_bot=True)

    def create_user(self, username, password, display_name, is_bot=False):
        hashed = "!" if password is None else security.hash_password(password)
        cur = self.db.execute(
            "INSERT INTO users (username, display_name, password_hash, is_bot, created_at) VALUES (?,?,?,?,?)",
            (username, display_name, hashed, int(is_bot), time.time()))
        return self.get_user(cur.lastrowid)

    def get_user(self, user_id):
        return self.db.one("SELECT * FROM users WHERE id = ?", (user_id,))

    def user_public(self, user, viewer_id=None):
        """Данные пользователя глазами viewer_id. Без viewer_id — только то, что видно всем."""
        if not user:
            return None
        own = viewer_id == user["id"]
        bot, gone = bool(user["is_bot"]), bool(user["deleted"])
        blocked = not own and viewer_id is not None and self.has_blocked(user["id"], viewer_id)
        photo = not gone and not blocked and self.privacy_allows(user, viewer_id, "photo")
        viewer = None if own or viewer_id is None or bot or blocked or gone else self.get_user(viewer_id)
        # взаимность, как в Telegram: скрыл своё время — не видишь чужое
        seen = own or (viewer is not None and self.privacy_allows(user, viewer_id, "last_seen")
                       and self.privacy_allows(viewer, user["id"], "last_seen"))
        return {
            "id": user["id"], "username": user["username"], "display_name": user["display_name"],
            "bio": "" if blocked or gone or viewer_id is None else user["bio"],
            "avatar": f"/files/{user['avatar']}" if user["avatar"] and photo else None,
            "is_bot": bot, "is_deleted": gone,
            "online": bot or (seen and self.hub.is_online(user["id"])),
            "last_seen": user["last_seen"] if seen else None,
            "last_seen_hidden": not seen,
        }

    def privacy(self, user):
        saved = json.loads(user["privacy"] or "{}")
        return {k: saved.get(k, default) for k, (_, default) in PRIVACY.items()}

    def is_contact(self, owner_id, other_id):
        """Контакт — тот, кому владелец сам писал в личном чате."""
        return bool(self.db.one(
            """SELECT 1 AS x FROM chats c
               JOIN chat_members a ON a.chat_id = c.id AND a.user_id = ?
               JOIN chat_members b ON b.chat_id = c.id AND b.user_id = ?
               WHERE c.type = 'private' AND EXISTS
                     (SELECT 1 FROM messages m WHERE m.chat_id = c.id AND m.user_id = ?)""",
            (owner_id, other_id, owner_id)))

    def privacy_allows(self, owner, viewer_id, key):
        if owner["id"] == viewer_id or owner["is_bot"]:
            return True
        rule = self.privacy(owner)[key]
        return rule == "everyone" or (rule == "contacts" and viewer_id is not None
                                      and self.is_contact(owner["id"], viewer_id))

    def has_blocked(self, user_id, other_id):
        return bool(self.db.one("SELECT 1 AS x FROM blocks WHERE user_id = ? AND blocked_id = ?", (user_id, other_id)))

    def contacts_of(self, user_id):
        """Все, с кем есть общий чат (кому рассылать изменения профиля)."""
        return [r["user_id"] for r in self.db.all(
            """SELECT DISTINCT m2.user_id FROM chat_members m1
               JOIN chat_members m2 ON m1.chat_id = m2.chat_id
               WHERE m1.user_id = ? AND m2.user_id != ?""", (user_id, user_id))]

    def can_see_user(self, viewer_id, other):
        """Профиль по id доступен, только если есть общий чат (иначе перебором id можно собрать всех)."""
        return bool(other) and (other["id"] == viewer_id or bool(other["is_bot"])
                                or other["id"] in self.contacts_of(viewer_id))

    def broadcast_profile(self, user_id):
        user = self.get_user(user_id)
        for uid in [user_id, *self.contacts_of(user_id)]:
            self.hub.send(uid, "user:update", self.user_public(user, uid))

    def set_presence(self, user_id, online):
        if not online:
            self.db.execute("UPDATE users SET last_seen = ? WHERE id = ?", (time.time(), user_id))
        user = self.get_user(user_id)
        if not user:
            return
        for uid in self.contacts_of(user_id):
            seen = self.user_public(user, uid)
            if not seen["last_seen_hidden"]:
                self.hub.send(uid, "presence", {"user_id": user_id, "online": seen["online"],
                                                "last_seen": seen["last_seen"]})

    def service_notify(self, user_id, key, **params):
        """Служебное уведомление (новый вход, смена пароля) в личный чат; видно на языке получателя."""
        chat_id = self.get_or_create_private(self.service_bot["id"], user_id)
        params = {k: str(v) for k, v in params.items()}
        self.post_message(chat_id, self.service_bot["id"], i18n.t(key, **params), run_hooks=False,
                          meta={"i18n": key, "params": params})

    def delete_account(self, user_id):
        """Удалить аккаунт: данные стираются, для собеседников остаётся «Удалённый аккаунт»."""
        contacts = self.contacts_of(user_id)
        for row in self.db.all(
                """SELECT c.* FROM chat_members m JOIN chats c ON c.id = m.chat_id WHERE m.user_id = ?
                   AND (c.type = 'group' OR c.secret = 1
                        OR (SELECT COUNT(*) FROM chat_members x WHERE x.chat_id = c.id) = 1
                        OR c.id IN (SELECT y.chat_id FROM chat_members y WHERE y.user_id = ?))""",
                (user_id, self.service_bot["id"])):
            if row["type"] == "group":
                self.remove_from_group(row, user_id)
            else:
                self.delete_chat(row["id"])
        self.end_sessions(user_id)
        with self.db.tx() as db:
            for table in ("recovery_codes", "security_events", "blocks"):
                db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            db.execute(
                """UPDATE users SET username = ?, display_name = '', bio = '', avatar = NULL, password_hash = '!',
                   totp_secret = NULL, totp_pending = NULL, privacy = '{}', deleted = 1, last_seen = NULL,
                   delete_after_days = 0 WHERE id = ?""", (f"deleted_{user_id}", user_id))
        for uid in contacts:
            self.hub.send(uid, "user:update", self.user_public(self.get_user(user_id), uid))

    # ================================================================ сессии
    def end_sessions(self, user_id, keep=None, only=None):
        """Завершить сессии: все, все кроме keep или одну only. Вместе с ними — их секретные чаты."""
        rows = self.db.all("SELECT id FROM auth_sessions WHERE user_id = ?", (user_id,))
        ids = [r["id"] for r in rows if r["id"] != keep and (only is None or r["id"] == only)]
        for sid in ids:
            self.db.execute("DELETE FROM auth_sessions WHERE id = ?", (sid,))
            self.hub.close_session(sid)
            for row in self.db.all("SELECT chat_id FROM secret_chats WHERE initiator_sid = ? OR peer_sid = ?",
                                   (sid, sid)):
                self.delete_chat(row["chat_id"])
        return len(ids)

    # ================================================================ файлы
    def save_upload(self, owner_id, name, data):
        with self.db.tx() as db:
            used = db.one("SELECT COALESCE(SUM(size), 0) AS n FROM files WHERE owner_id = ?", (owner_id,))["n"]
            if used + len(data) > USER_QUOTA:
                raise HttpError(413, "err.quota")
            token = secrets.token_urlsafe(24)
            with open(os.path.join(self.upload_dir, token), "xb") as f:
                f.write(data)
            cur = db.execute(
                "INSERT INTO files (token, owner_id, name, mime, size, created_at) VALUES (?,?,?,?,?,?)",
                (token, owner_id, security.clean_filename(name), security.sniff_mime(data), len(data), time.time()))
            return self.file_public(db.one("SELECT * FROM files WHERE id = ?", (cur.lastrowid,)))

    @staticmethod
    def file_public(f):
        return {"id": f["id"], "url": f"/files/{f['token']}", "name": f["name"], "mime": f["mime"], "size": f["size"]}

    @contextlib.contextmanager
    def upload_slot(self, user_id):
        """Тело загрузки держится в памяти, поэтому одновременных загрузок немного."""
        with self._uploads_lock:
            if sum(self._uploads.values()) >= MAX_UPLOADS or self._uploads.get(user_id, 0) >= MAX_UPLOADS_PER_USER:
                raise HttpError(429, "err.flood", extra={"retry_after": 5}, seconds=5)
            self._uploads[user_id] = self._uploads.get(user_id, 0) + 1
        try:
            yield
        finally:
            with self._uploads_lock:
                self._uploads[user_id] -= 1
                if not self._uploads[user_id]:
                    del self._uploads[user_id]

    def own_file(self, file_id, user_id):
        f = self.db.one("SELECT * FROM files WHERE id = ?", (int(file_id),))
        if not f or f["owner_id"] != user_id:
            raise HttpError(404, "err.file_not_found")
        return f

    def own_image(self, file_id, user_id):
        f = self.own_file(file_id, user_id)
        if not IMAGE_MIME.fullmatch(f["mime"]):
            raise HttpError(400, "err.image_required")
        return f

    def can_read_file(self, f, user_id):
        """Файл видят: владелец, участники чата с этим файлом и все, кому показан аватар."""
        if f["owner_id"] == user_id:
            return True
        for row in self.db.all(
                """SELECT c.id, c.secret FROM message_files mf JOIN messages m ON m.id = mf.message_id
                   JOIN chats c ON c.id = m.chat_id JOIN chat_members cm ON cm.chat_id = c.id AND cm.user_id = ?
                   WHERE mf.file_id = ?""", (user_id, f["id"])):
            if not row["secret"] or self.secret_access(row["id"], user_id):
                return True
        if self.db.one("SELECT 1 AS x FROM chats c JOIN chat_members m ON m.chat_id = c.id AND m.user_id = ? "
                       "WHERE c.avatar = ?", (user_id, f["token"])):
            return True
        owner = self.db.one("SELECT * FROM users WHERE avatar = ?", (f["token"],))
        return bool(owner) and bool(self.user_public(owner, user_id)["avatar"])

    _UNUSED = """NOT EXISTS (SELECT 1 FROM message_files mf WHERE mf.file_id = f.id)
                 AND NOT EXISTS (SELECT 1 FROM users u WHERE u.avatar = f.token)
                 AND NOT EXISTS (SELECT 1 FROM chats c WHERE c.avatar = f.token)"""

    def collect_files(self, older_than=0):
        """Стереть с диска файлы, на которые больше никто не ссылается."""
        for f in self.db.all(f"SELECT * FROM files f WHERE created_at < ? AND {self._UNUSED}",
                             (time.time() - older_than,)):
            self._erase_file(f)

    def _erase_if_unused(self, file_ids):
        for fid in set(file_ids):
            f = self.db.one(f"SELECT * FROM files f WHERE id = ? AND {self._UNUSED}", (fid,))
            if f:
                self._erase_file(f)

    def _erase_file(self, f):
        self.db.execute("DELETE FROM files WHERE id = ?", (f["id"],))
        try:
            os.remove(os.path.join(self.upload_dir, f["token"]))
        except OSError:
            pass

    # ================================================================ чаты
    def get_chat(self, chat_id):
        return self.db.one("SELECT * FROM chats WHERE id = ?", (chat_id,))

    def member_ids(self, chat_id):
        return [r["user_id"] for r in self.db.all("SELECT user_id FROM chat_members WHERE chat_id = ?", (chat_id,))]

    def is_member(self, chat_id, user_id):
        return bool(self.db.one("SELECT 1 AS x FROM chat_members WHERE chat_id = ? AND user_id = ?",
                                (chat_id, user_id)))

    def secret_access(self, chat_id, user_id):
        """Секретный чат доступен только с того устройства, где его создали или приняли."""
        s = self.db.one("SELECT * FROM secret_chats WHERE chat_id = ?", (chat_id,))
        sid = self.current_session
        if not s or sid is None:
            return False
        if user_id == s["initiator_id"]:
            return sid == s["initiator_sid"]
        return user_id == s["peer_id"] and (s["status"] == "pending" or sid == s["peer_sid"])

    def require_member(self, chat_id, user_id, allow_secret=False):
        chat = self.get_chat(chat_id)
        if not chat or not self.is_member(chat_id, user_id):
            raise HttpError(404, "err.chat_not_found")
        if chat["secret"]:
            if not self.secret_access(chat_id, user_id):
                raise HttpError(404, "err.chat_not_found")
            if not allow_secret:
                raise HttpError(400, "err.secret_unsupported")
        return chat

    def require_owner(self, chat, user_id):
        if chat["type"] != "group":
            raise HttpError(400, "err.group_only")
        if chat["created_by"] != user_id:
            raise HttpError(403, "err.owner_only")

    def require_can_write(self, chat, user_id):
        """Личный чат: проверяем блокировку и настройку «кто может мне писать»."""
        if chat["type"] == "private":
            for uid in self.member_ids(chat["id"]):
                if uid != user_id:
                    self.require_can_message(user_id, self.get_user(uid))

    def require_can_message(self, user_id, peer):
        if self.has_blocked(user_id, peer["id"]):
            raise HttpError(403, "err.you_blocked")
        if peer["deleted"] or self.has_blocked(peer["id"], user_id) \
                or not self.privacy_allows(peer, user_id, "messages"):
            raise HttpError(403, "err.cannot_message")

    def get_or_create_private(self, user_a, user_b):
        """Личный чат двух пользователей. Если user_a == user_b — это «Избранное»."""
        with self.db.tx() as db:
            if user_a == user_b:
                members = (user_a,)
                row = db.one(
                    """SELECT c.id FROM chats c JOIN chat_members m ON m.chat_id = c.id AND m.user_id = ?
                       WHERE c.type = 'private' AND c.secret = 0
                       AND (SELECT COUNT(*) FROM chat_members WHERE chat_id = c.id) = 1""", (user_a,))
            else:
                members = (user_a, user_b)
                row = db.one(
                    """SELECT c.id FROM chats c
                       JOIN chat_members a ON a.chat_id = c.id AND a.user_id = ?
                       JOIN chat_members b ON b.chat_id = c.id AND b.user_id = ?
                       WHERE c.type = 'private' AND c.secret = 0""", (user_a, user_b))
            if row:
                return row["id"]
            chat_id = db.execute("INSERT INTO chats (type, created_by, created_at) VALUES ('private', ?, ?)",
                                 (user_a, time.time())).lastrowid
            for uid in members:
                db.execute("INSERT INTO chat_members (chat_id, user_id) VALUES (?, ?)", (chat_id, uid))
        self.plugins.emit("chat:created", self.get_chat(chat_id))
        return chat_id

    def check_can_add(self, adder_id, user):
        # незнакомых добавлять нельзя: перебором id так собирали список всех пользователей
        if not user or user["deleted"] or not self.can_see_user(adder_id, user):
            raise HttpError(404, "err.user_not_found")
        if user["id"] != adder_id and (self.has_blocked(user["id"], adder_id)
                                       or not self.privacy_allows(user, adder_id, "groups")):
            raise HttpError(403, "err.cannot_add", name=user["display_name"])

    def create_group(self, title, creator, member_ids):
        ids = {creator["id"], *member_ids}
        if len(ids) > MAX_GROUP:
            raise HttpError(400, "err.group_full")
        for uid in ids:
            self.check_can_add(creator["id"], self.get_user(uid))
        with self.db.tx() as db:
            chat_id = db.execute("INSERT INTO chats (type, title, created_by, created_at) VALUES ('group', ?, ?, ?)",
                                 (title, creator["id"], time.time())).lastrowid
            for uid in ids:
                db.execute("INSERT INTO chat_members (chat_id, user_id) VALUES (?, ?)", (chat_id, uid))
        self.system_message(chat_id, "sys.group_created", name=creator["display_name"], title=title)
        self.hub.send_many(ids, "chat:new", {"chat_id": chat_id})
        self.plugins.emit("chat:created", self.get_chat(chat_id))
        return chat_id

    def remove_from_group(self, chat, user_id):
        """Убрать участника. Если ушёл создатель — права переходят следующему; пустая группа удаляется."""
        with self.db.tx() as db:
            db.execute("DELETE FROM chat_members WHERE chat_id = ? AND user_id = ?", (chat["id"], user_id))
            left = db.one("SELECT m.user_id FROM chat_members m JOIN users u ON u.id = m.user_id "
                          "WHERE m.chat_id = ? AND u.is_bot = 0 ORDER BY m.rowid LIMIT 1", (chat["id"],))
            if left and chat["created_by"] == user_id:
                db.execute("UPDATE chats SET created_by = ? WHERE id = ?", (left["user_id"], chat["id"]))
        self.hub.send(user_id, "chat:removed", {"chat_id": chat["id"]})
        if not left:
            self.delete_chat(chat["id"])
        return bool(left)

    def delete_chat(self, chat_id):
        members = self.member_ids(chat_id)
        files = [r["file_id"] for r in self.db.all(
            "SELECT mf.file_id FROM message_files mf JOIN messages m ON m.id = mf.message_id WHERE m.chat_id = ?",
            (chat_id,))]
        self.db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
        self._erase_if_unused(files)
        self.hub.send_many(members, "chat:removed", {"chat_id": chat_id})

    def serialize_chat(self, chat, for_user_id):
        members = self.db.all(
            """SELECT u.*, m.last_read_id, m.muted FROM users u
               JOIN chat_members m ON m.user_id = u.id WHERE m.chat_id = ?""", (chat["id"],))
        me = next((m for m in members if m["id"] == for_user_id), None)
        public = {m["id"]: self.user_public(m, for_user_id) for m in members}
        is_saved = chat["type"] == "private" and not chat["secret"] and len(members) == 1
        peer = None
        if chat["type"] == "private":
            peer = next((public[m["id"]] for m in members if m["id"] != for_user_id), None)
            title = i18n.t("chat.saved") if is_saved else (peer["display_name"] if peer else "")
            avatar = peer["avatar"] if peer else None
        else:
            title = chat["title"]
            avatar = f"/files/{chat['avatar']}" if chat["avatar"] else None
        last = self.db.one("SELECT * FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 1", (chat["id"],))
        unread = self.db.one(
            """SELECT COUNT(*) AS n FROM messages WHERE chat_id = ? AND id > ?
               AND (user_id IS NULL OR user_id != ?)""",
            (chat["id"], me["last_read_id"] if me else 0, for_user_id))["n"]
        pinned = None
        if chat["pinned_message_id"]:
            row = self.db.one("SELECT * FROM messages WHERE id = ? AND chat_id = ?",
                              (chat["pinned_message_id"], chat["id"]))
            pinned = self.serialize_message(row) if row else None
        data = {
            "id": chat["id"], "type": chat["type"], "title": title, "avatar": avatar, "is_saved": is_saved,
            "peer": peer, "owner_id": chat["created_by"], "ttl": chat["ttl"],
            "members": list(public.values()),
            "read_state": {str(m["id"]): m["last_read_id"] for m in members},
            "unread": unread, "muted": bool(me and me["muted"]), "pinned": pinned,
            "blocked": bool(peer) and self.has_blocked(for_user_id, peer["id"]),
            "last_message": self.serialize_message(last) if last else None,
            "secret": None,
        }
        if chat["secret"]:
            s = self.db.one("SELECT * FROM secret_chats WHERE chat_id = ?", (chat["id"],))
            data["secret"] = {"status": s["status"], "initiator": s["initiator_id"] == for_user_id,
                              "initiator_id": s["initiator_id"], "peer_id": s["peer_id"],
                              "initiator_key": s["initiator_key"], "peer_key": s["peer_key"]}
        return data

    def notify_chat_update(self, chat_id):
        self.hub.send_many(self.member_ids(chat_id), "chat:update", {"chat_id": chat_id})

    def emit_to_chat(self, chat_id, event, data):
        s = self.db.one("SELECT * FROM secret_chats WHERE chat_id = ?", (chat_id,))
        if s:       # секретный чат: события только двум его устройствам
            self.hub.send(s["initiator_id"], event, data, session_id=s["initiator_sid"])
            if s["peer_sid"]:
                self.hub.send(s["peer_id"], event, data, session_id=s["peer_sid"])
            return
        self.hub.send_many(self.member_ids(chat_id), event, data)

    # ================================================================ сообщения
    def reply_preview(self, message_id):
        row = self.db.one("SELECT * FROM messages WHERE id = ?", (message_id,))
        if not row:
            return {"id": message_id, "deleted": True, "text": "", "type": "text", "sender_name": ""}
        sender = self.get_user(row["user_id"]) if row["user_id"] else None
        meta = json.loads(row["meta"] or "{}")
        return {"id": row["id"], "text": row["text"][:200], "type": row["type"],
                "file_name": (meta.get("file") or {}).get("name"),
                "sender_name": sender["display_name"] if sender else ""}

    def serialize_message(self, m):
        msg = {
            "id": m["id"], "chat_id": m["chat_id"], "text": m["text"], "type": m["type"],
            "created_at": m["created_at"], "edited": bool(m["edited_at"]),
            "forwarded_from": m["forwarded_from"], "ttl": m["ttl"], "expires_at": m["expires_at"],
            "reply": self.reply_preview(m["reply_to"]) if m["reply_to"] else None,
            "sender": self.user_public(self.get_user(m["user_id"])) if m["user_id"] else None,
            "meta": json.loads(m["meta"] or "{}"),
        }
        # плагины не видят секретные чаты
        return msg if m["type"] == "secret" else self.plugins.filter("message:render", msg)

    def system_message(self, chat_id, key, **params):
        """Системное сообщение. Хранит ключ перевода, клиент показывает его на языке пользователя."""
        params = {k: str(v) for k, v in params.items()}
        return self.post_message(chat_id, None, i18n.t(key, lang=i18n.DEFAULT_LANG, **params), type="system",
                                 run_hooks=False, meta={"i18n": key, "params": params})

    def post_message(self, chat_id, user_id, text, type="text", meta=None, run_hooks=True,
                     reply_to=None, forwarded_from=None):
        text = security.clean_text(text)
        meta = meta or {}
        if not text and not meta.get("file") and type != "secret":
            raise HttpError(400, "err.empty_message")
        if len(text) > MAX_TEXT:
            raise HttpError(400, "err.too_long", max=MAX_TEXT)
        chat = self.get_chat(chat_id)
        if reply_to:
            target = self.db.one("SELECT chat_id FROM messages WHERE id = ?", (int(reply_to),))
            reply_to = int(reply_to) if target and target["chat_id"] == chat_id else None
        draft = {"chat_id": chat_id, "user_id": user_id, "text": text, "type": type, "meta": meta,
                 "reply_to": reply_to, "forwarded_from": forwarded_from}
        if run_hooks:
            draft = self.plugins.filter("message:before", draft, blockable=True)
            if draft is None:
                raise HttpError(400, "err.blocked")
        now = time.time()
        expires = now + chat["ttl"] if chat["ttl"] and not chat["secret"] else None
        with self.db.tx() as db:
            message_id = db.execute(
                """INSERT INTO messages (chat_id, user_id, text, type, meta, reply_to, forwarded_from, created_at,
                   ttl, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (chat_id, draft["user_id"], draft["text"], draft["type"],
                 json.dumps(draft["meta"], ensure_ascii=False), draft.get("reply_to"), draft.get("forwarded_from"),
                 now, chat["ttl"] if type == "secret" else 0, expires)).lastrowid
            if meta.get("file"):
                db.execute("INSERT OR IGNORE INTO message_files (message_id, file_id) VALUES (?, ?)",
                           (message_id, meta["file"]["id"]))
            if user_id:  # своё сообщение сразу прочитано отправителем
                db.execute("UPDATE chat_members SET last_read_id = ? WHERE chat_id = ? AND user_id = ?",
                           (message_id, chat_id, user_id))
            msg = self.serialize_message(db.one("SELECT * FROM messages WHERE id = ?", (message_id,)))
        self.emit_to_chat(chat_id, "message:new", msg)
        if run_hooks:
            self.plugins.emit("message:after", msg)
            if msg["type"] == "text" and not forwarded_from:
                self.plugins.run_command(msg)
        return msg

    def refresh_message(self, message_id):
        row = self.db.one("SELECT * FROM messages WHERE id = ?", (message_id,))
        if row:
            self.emit_to_chat(row["chat_id"], "message:update", self.serialize_message(row))

    def erase_message(self, row):
        """Стереть сообщение насовсем: строку в базе и его файл, если он больше нигде не нужен."""
        files = [r["file_id"] for r in self.db.all("SELECT file_id FROM message_files WHERE message_id = ?",
                                                   (row["id"],))]
        with self.db.tx() as db:
            db.execute("DELETE FROM messages WHERE id = ?", (row["id"],))
            unpinned = db.execute("UPDATE chats SET pinned_message_id = NULL WHERE id = ? AND pinned_message_id = ?",
                                  (row["chat_id"], row["id"])).rowcount
        self._erase_if_unused(files)
        if unpinned:
            self.notify_chat_update(row["chat_id"])
        self.emit_to_chat(row["chat_id"], "message:deleted", {"id": row["id"], "chat_id": row["chat_id"]})
        if row["type"] != "secret":
            self.plugins.emit("message:deleted", row)

    # ================================================================ уборка
    def start_janitor(self):
        threading.Thread(target=self._janitor, daemon=True, name="janitor").start()

    def stop(self):
        self._stop.set()

    def _janitor(self):
        next_hourly = 0
        while not self._stop.wait(2):
            try:
                self.erase_expired()
                if time.time() >= next_hourly:
                    next_hourly = time.time() + 3600
                    self.hourly()
            except sqlite3.ProgrammingError:
                return                       # база закрыта: сервер останавливается
            except Exception:
                traceback.print_exc()

    def erase_expired(self):
        for row in self.db.all("SELECT * FROM messages WHERE expires_at IS NOT NULL AND expires_at <= ? LIMIT 500",
                               (time.time(),)):
            self.erase_message(row)

    def hourly(self):
        from .auth import SESSION_IDLE
        now = time.time()
        for s in self.db.all("SELECT id, user_id FROM auth_sessions WHERE last_active < ?", (now - SESSION_IDLE,)):
            self.end_sessions(s["user_id"], only=s["id"])
        self.db.execute("DELETE FROM security_events WHERE created_at < ?", (now - 90 * 86400,))
        for s in self.db.all(      # устройство исчезло в обход end_sessions (например, через manage.py)
                """SELECT chat_id FROM secret_chats WHERE initiator_sid NOT IN (SELECT id FROM auth_sessions)
                   OR (peer_sid IS NOT NULL AND peer_sid NOT IN (SELECT id FROM auth_sessions))"""):
            self.delete_chat(s["chat_id"])
        self.collect_files(older_than=86400)
        self.limits.prune()
        for u in self.db.all(
                """SELECT id FROM users u WHERE is_bot = 0 AND deleted = 0 AND delete_after_days > 0
                   AND MAX(u.created_at, COALESCE(u.last_seen, 0), COALESCE(
                       (SELECT MAX(s.last_active) FROM auth_sessions s WHERE s.user_id = u.id), 0))
                       < ? - delete_after_days * 86400.0""", (now,)):
            self.delete_account(u["id"])
