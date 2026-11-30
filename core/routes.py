"""HTTP API чатов, сообщений, файлов и поиска людей."""
import json
import time
from urllib.parse import unquote

from . import i18n, security
from .app import IMAGE_MIME, MAX_GROUP, MAX_TEXT, MAX_UPLOAD, TTL_CHOICES, VIDEO_MIME
from .errors import HttpError


def _like(value):
    """Экранировать % и _ для LIKE ... ESCAPE '\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _messages(limit, key="limit"):
    return max(1, min(int(limit.get(key, 50)), 200))


def register(app):
    r, db = app.route, app.db

    def message_for(req, message_id):
        """Сообщение, доступное этому пользователю на этом устройстве, и его чат."""
        row = db.one("SELECT * FROM messages WHERE id = ?", (int(message_id),))
        if not row:
            raise HttpError(404, "err.message_not_found")
        try:
            return row, app.require_member(row["chat_id"], req.user["id"], allow_secret=True)
        except HttpError:
            raise HttpError(404, "err.message_not_found")

    # ------------------------------------------------------------ общее
    @r("GET", "/api/config")
    def config(req):
        return {
            "plugins": app.plugins.loaded,
            "client_scripts": app.plugins.client_scripts,
            "client_styles": app.plugins.client_styles,
            "max_upload": MAX_UPLOAD,
            "ttl_choices": TTL_CHOICES,
            "commands": [{"name": n, "description": c["description"]}
                         for n, c in sorted(app.plugins.commands.items())],
        }

    @r("GET", "/api/locales", auth=False, locked_ok=True)
    def locales(req):
        return {"languages": i18n.languages(), "default": i18n.DEFAULT_LANG}

    @r("GET", "/api/locales/{code}", auth=False, locked_ok=True)
    def locale(req, code):
        return i18n.bundle(code)

    # ------------------------------------------------------------ люди
    @r("GET", "/api/users")
    def users(req):
        """Поиск. Чужих находим по началу @username (от 3 букв), знакомых — ещё и по имени."""
        uid, q = req.user["id"], req.query.get("q", "").strip().lstrip("@")[:64]
        app.limit(f"search:{uid}", 60, 60)
        known = {*app.contacts_of(uid)}
        rows = db.all(
            """SELECT * FROM users WHERE id != ? AND deleted = 0 AND banned = 0 AND id IN (SELECT value FROM json_each(?))
               AND (username LIKE ? ESCAPE '\\' OR display_name LIKE ? ESCAPE '\\')
               ORDER BY is_bot, display_name LIMIT 100""",
            (uid, json.dumps(list(known)), f"%{_like(q)}%", f"%{_like(q)}%"))
        if len(q) >= 3:
            rows += [u for u in db.all(
                """SELECT * FROM users WHERE id != ? AND deleted = 0 AND banned = 0
                   AND username LIKE ? ESCAPE '\\' ORDER BY username LIMIT 20""", (uid, f"{_like(q)}%"))
                if u["id"] not in known]
        return [app.user_public(u, uid) for u in rows if not app.has_blocked(u["id"], uid)]

    @r("GET", "/api/users/{user_id}")
    def user_profile(req, user_id):
        user = app.get_user(int(user_id))
        if not app.can_see_user(req.user["id"], user):
            raise HttpError(404, "err.user_not_found")
        return {**app.user_public(user, req.user["id"]), "blocked": app.has_blocked(req.user["id"], user["id"])}

    # ------------------------------------------------------------ файлы
    @r("POST", "/api/upload", raw=True)
    def upload(req):
        if not req.raw:
            raise HttpError(400, "err.empty_file")
        return app.save_upload(req.user["id"], unquote(req.headers.get("X-File-Name") or "file"), req.raw)

    # ------------------------------------------------------------ чаты
    @r("GET", "/api/chats")
    def chats(req):
        uid, result = req.user["id"], []
        for chat in db.all("SELECT c.* FROM chats c JOIN chat_members m ON m.chat_id = c.id WHERE m.user_id = ?", (uid,)):
            if chat["secret"] and not app.secret_access(chat["id"], uid):
                continue                      # секретный чат другого устройства
            data = app.serialize_chat(chat, uid)
            # пустые личные чаты показываем только тому, кто их создал
            if (chat["type"] == "private" and not chat["secret"] and not data["is_saved"]
                    and not data["last_message"] and chat["created_by"] != uid):
                continue
            result.append(data)
        result.sort(key=lambda c: (c["last_message"]["created_at"] if c["last_message"] else 0, c["id"]), reverse=True)
        return result

    @r("GET", "/api/chats/{chat_id}")
    def chat_info(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"], allow_secret=True)
        return app.serialize_chat(chat, req.user["id"])

    @r("POST", "/api/chats")
    def create_chat(req):
        uid, kind = req.user["id"], req.body.get("type")
        if kind == "saved":
            chat_id = app.get_or_create_private(uid, uid)
        else:
            app.limit(f"newchat:{uid}", 50, 3600)
            if kind == "group":
                title = security.clean_name(req.body.get("title"), 64)
                if not title:
                    raise HttpError(400, "err.title_required")
                chat_id = app.create_group(title, req.user, [int(x) for x in req.body.get("member_ids", [])][:MAX_GROUP])
            else:
                other = app.get_user(int(req.body.get("user_id", 0)))
                if not other or other["deleted"]:
                    raise HttpError(404, "err.user_not_found")
                if not app.can_see_user(uid, other):
                    # одного id мало: нужен @username, найденный поиском, иначе id можно перебирать
                    if str(req.body.get("username", "")).lower() != other["username"].lower():
                        raise HttpError(404, "err.user_not_found")
                    app.require_can_message(uid, other)
                chat_id = app.get_or_create_private(uid, other["id"])
        return app.serialize_chat(app.get_chat(chat_id), uid)

    @r("PATCH", "/api/chats/{chat_id}")
    def update_chat(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"])
        app.require_owner(chat, req.user["id"])
        app.limit(f"chatedit:{req.user['id']}", 30, 600)
        name = req.user["display_name"]
        if "title" in req.body:
            title = security.clean_name(req.body["title"], 64)
            if not title:
                raise HttpError(400, "err.title_required")
            if title != chat["title"]:
                db.execute("UPDATE chats SET title = ? WHERE id = ?", (title, chat["id"]))
                app.system_message(chat["id"], "sys.title_changed", name=name, title=title)
        if "avatar_file_id" in req.body:
            fid = req.body["avatar_file_id"]
            token = None if fid is None else app.own_image(fid, req.user["id"])["token"]
            db.execute("UPDATE chats SET avatar = ? WHERE id = ?", (token, chat["id"]))
            app.system_message(chat["id"], "sys.photo_changed", name=name)
        app.notify_chat_update(chat["id"])
        return app.serialize_chat(app.get_chat(chat["id"]), req.user["id"])

    @r("DELETE", "/api/chats/{chat_id}")
    def delete_chat(req, chat_id):
        """Личный и секретный чат стирается у обоих; группу может удалить только создатель."""
        chat = app.require_member(int(chat_id), req.user["id"], allow_secret=True)
        if chat["type"] == "group":
            app.require_owner(chat, req.user["id"])
        elif app.service_bot["id"] in app.member_ids(chat["id"]):
            raise HttpError(400, "err.cannot_delete_service")   # иначе взломщик сотрёт уведомления о входе
        app.delete_chat(chat["id"])
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/ttl")
    def set_ttl(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"])
        if chat["type"] == "group":
            app.require_owner(chat, req.user["id"])
        else:
            app.require_can_write(chat, req.user["id"])
        if app.service_bot["id"] in app.member_ids(chat["id"]):
            raise HttpError(400, "err.cannot_delete_service")
        ttl = int(req.body.get("ttl", 0))
        if ttl not in TTL_CHOICES:
            raise HttpError(400, "err.bad_request")
        app.limit(f"chatedit:{req.user['id']}", 30, 600)
        db.execute("UPDATE chats SET ttl = ? WHERE id = ?", (ttl, chat["id"]))
        app.system_message(chat["id"], f"sys.ttl_{ttl}", name=req.user["display_name"])
        app.notify_chat_update(chat["id"])
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/members")
    def add_member(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"])
        if chat["type"] != "group":
            raise HttpError(400, "err.group_only")
        app.limit(f"invite:{req.user['id']}", 60, 3600)
        user = app.get_user(int(req.body.get("user_id", 0)))
        app.check_can_add(req.user["id"], user)
        with db.tx():
            if app.is_member(chat["id"], user["id"]):
                raise HttpError(409, "err.already_member")
            if len(app.member_ids(chat["id"])) >= MAX_GROUP:
                raise HttpError(400, "err.group_full")
            last = db.one("SELECT MAX(id) AS id FROM messages WHERE chat_id = ?", (chat["id"],))["id"] or 0
            db.execute("INSERT INTO chat_members (chat_id, user_id, last_read_id) VALUES (?, ?, ?)",
                       (chat["id"], user["id"], last))
        app.system_message(chat["id"], "sys.member_added", name=req.user["display_name"], target=user["display_name"])
        app.hub.send(user["id"], "chat:new", {"chat_id": chat["id"]})
        app.notify_chat_update(chat["id"])
        app.plugins.emit("chat:member_added", chat["id"], user)
        return {"ok": True}

    @r("DELETE", "/api/chats/{chat_id}/members/{user_id}")
    def remove_member(req, chat_id, user_id):
        chat = app.require_member(int(chat_id), req.user["id"])
        app.require_owner(chat, req.user["id"])
        user = app.get_user(int(user_id))
        if not user or not app.is_member(chat["id"], user["id"]) or user["id"] == req.user["id"]:
            raise HttpError(400, "err.cannot_remove")
        if app.remove_from_group(chat, user["id"]):
            app.system_message(chat["id"], "sys.member_removed", name=req.user["display_name"],
                               target=user["display_name"])
            app.notify_chat_update(chat["id"])
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/leave")
    def leave(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"])
        if chat["type"] != "group":
            raise HttpError(400, "err.cannot_leave_private")
        if app.remove_from_group(chat, req.user["id"]):
            app.system_message(chat["id"], "sys.member_left", name=req.user["display_name"])
            app.notify_chat_update(chat["id"])
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/mute")
    def mute(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"], allow_secret=True)
        app.limit(f"mute:{req.user['id']}", 60, 60)
        db.execute("UPDATE chat_members SET muted = ? WHERE chat_id = ? AND user_id = ?",
                   (int(bool(req.body.get("muted"))), chat["id"], req.user["id"]))
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/read")
    def read(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"], allow_secret=True)
        cid, uid = chat["id"], req.user["id"]
        app.limit(f"read:{uid}", 300, 60)
        with db.tx():
            last = db.one("SELECT MAX(id) AS id FROM messages WHERE chat_id = ?", (cid,))["id"] or 0
            message_id = max(0, min(int(req.body.get("message_id", 0)), last))
            db.execute("UPDATE chat_members SET last_read_id = MAX(last_read_id, ?) WHERE chat_id = ? AND user_id = ?",
                       (message_id, cid, uid))
            started = []
            if chat["secret"]:      # таймер самоуничтожения запускается, когда получатель прочитал
                started = db.all("SELECT * FROM messages WHERE chat_id = ? AND id <= ? AND user_id != ? AND ttl > 0 "
                                 "AND expires_at IS NULL", (cid, message_id, uid))
                now = time.time()
                for m in started:
                    db.execute("UPDATE messages SET expires_at = ? WHERE id = ?", (now + m["ttl"], m["id"]))
        for m in started:
            app.refresh_message(m["id"])
        app.emit_to_chat(cid, "read", {"chat_id": cid, "user_id": uid, "message_id": message_id})
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/pin")
    def pin(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"])
        app.require_can_write(chat, req.user["id"])
        app.limit(f"chatedit:{req.user['id']}", 30, 600)
        message_id = req.body.get("message_id")
        if message_id is not None:
            row = db.one("SELECT * FROM messages WHERE id = ? AND chat_id = ?", (int(message_id), chat["id"]))
            if not row:
                raise HttpError(404, "err.message_not_found")
            db.execute("UPDATE chats SET pinned_message_id = ? WHERE id = ?", (row["id"], chat["id"]))
            # текст в уведомление не копируем: иначе он переживёт удаление самого сообщения
            app.system_message(chat["id"], "sys.pinned_message", name=req.user["display_name"])
        else:
            db.execute("UPDATE chats SET pinned_message_id = NULL WHERE id = ?", (chat["id"],))
        app.notify_chat_update(chat["id"])
        return {"ok": True}

    @r("POST", "/api/chats/{chat_id}/typing")
    def typing(req, chat_id):
        chat = app.require_member(int(chat_id), req.user["id"], allow_secret=True)
        try:
            app.require_can_write(chat, req.user["id"])
            app.limit(f"typing:{req.user['id']}", 90, 60)
        except HttpError:
            return {"ok": True}
        action = "recording" if req.body.get("action") == "recording" else "typing"
        data = {"chat_id": chat["id"], "user": app.user_public(req.user), "action": action}
        if chat["secret"]:
            app.emit_to_chat(chat["id"], "typing", data)
        else:
            app.hub.send_many([u for u in app.member_ids(chat["id"]) if u != req.user["id"]], "typing", data)
        return {"ok": True}

    # ------------------------------------------------------------ сообщения
    @r("GET", "/api/chats/{chat_id}/messages")
    def history(req, chat_id):
        cid = app.require_member(int(chat_id), req.user["id"], allow_secret=True)["id"]
        limit, base = _messages(req.query), "SELECT * FROM messages WHERE chat_id = ?"
        if "around" in req.query:
            a = int(req.query["around"])
            rows = list(reversed(db.all(base + " AND id <= ? ORDER BY id DESC LIMIT 30", (cid, a))))
            rows += db.all(base + " AND id > ? ORDER BY id ASC LIMIT 30", (cid, a))
        elif "after" in req.query:
            rows = db.all(base + " AND id > ? ORDER BY id ASC LIMIT ?", (cid, int(req.query["after"]), limit))
        else:
            before = int(req.query.get("before", 2**62))
            rows = list(reversed(db.all(base + " AND id < ? ORDER BY id DESC LIMIT ?", (cid, before, limit))))
        return [app.serialize_message(m) for m in rows]

    @r("GET", "/api/chats/{chat_id}/search")
    def search(req, chat_id):
        cid = app.require_member(int(chat_id), req.user["id"])["id"]
        app.limit(f"search:{req.user['id']}", 60, 60)
        q = req.query.get("q", "").strip()[:100]
        if not q:
            return []
        return [app.serialize_message(m) for m in db.all(
            """SELECT * FROM messages WHERE chat_id = ? AND type != 'system'
               AND text LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT 50""", (cid, f"%{_like(q)}%"))]

    @r("POST", "/api/chats/{chat_id}/messages")
    def send(req, chat_id):
        uid, b = req.user["id"], req.body
        chat = app.require_member(int(chat_id), uid)
        app.require_can_write(chat, uid)
        app.limit(f"msg:{uid}", 40, 10)
        kind, meta = "text", {}
        if b.get("file_id"):
            f = app.own_file(b["file_id"], uid)
            meta["file"] = app.file_public(f)
            if b.get("type") == "voice":
                if not (f["mime"].startswith("audio/") or f["mime"] in ("video/webm", "video/mp4")):
                    raise HttpError(400, "err.voice_audio")
                kind = "voice"
                duration = float(b.get("duration") or 0)
                meta["file"]["duration"] = duration if 0 <= duration <= 3600 else 0.0
            elif IMAGE_MIME.fullmatch(f["mime"]):
                kind = "image"
            elif VIDEO_MIME.fullmatch(f["mime"]):
                kind = "video"
            else:
                kind = "file"
        return app.post_message(chat["id"], uid, b.get("text", ""), type=kind, meta=meta, reply_to=b.get("reply_to"))

    @r("PATCH", "/api/messages/{message_id}")
    def edit(req, message_id):
        row, chat = message_for(req, message_id)
        if row["user_id"] != req.user["id"] or row["type"] in ("system", "voice", "secret") or row["forwarded_from"]:
            raise HttpError(403, "err.cannot_edit")
        app.require_can_write(chat, req.user["id"])
        app.limit(f"msg:{req.user['id']}", 40, 10)
        text = security.clean_text(req.body.get("text", ""))
        if not text and row["type"] == "text":
            raise HttpError(400, "err.empty_message")
        if len(text) > MAX_TEXT:
            raise HttpError(400, "err.too_long", max=MAX_TEXT)
        draft = app.plugins.filter("message:before", {
            "chat_id": row["chat_id"], "user_id": row["user_id"], "text": text, "type": row["type"],
            "meta": json.loads(row["meta"] or "{}"), "editing": True}, blockable=True)
        if draft is None:
            raise HttpError(400, "err.blocked")
        db.execute("UPDATE messages SET text = ?, edited_at = ? WHERE id = ?", (draft["text"], time.time(), row["id"]))
        app.refresh_message(row["id"])
        msg = app.serialize_message(db.one("SELECT * FROM messages WHERE id = ?", (row["id"],)))
        app.plugins.emit("message:edited", msg)
        return msg

    @r("DELETE", "/api/messages/{message_id}")
    def delete(req, message_id):
        row, chat = message_for(req, message_id)
        group_owner = chat["type"] == "group" and chat["created_by"] == req.user["id"]
        if row["user_id"] != req.user["id"] and not group_owner:
            raise HttpError(403, "err.delete_own")
        app.erase_message(row)
        return {"ok": True}

    @r("POST", "/api/messages/{message_id}/forward")
    def forward(req, message_id):
        row, chat = message_for(req, message_id)
        if chat["secret"] or row["type"] == "system":
            raise HttpError(403, "err.cannot_forward")
        target = app.require_member(int(req.body.get("chat_id", 0)), req.user["id"])
        app.require_can_write(target, req.user["id"])
        app.limit(f"msg:{req.user['id']}", 40, 10)
        sender = app.get_user(row["user_id"]) if row["user_id"] else None
        origin = row["forwarded_from"] or (sender["display_name"] if sender else "") or i18n.t("user.deleted")
        # переносим только вложение: служебные поля чужого сообщения копировать нельзя
        meta = {k: v for k, v in json.loads(row["meta"] or "{}").items() if k == "file"}
        return app.post_message(target["id"], req.user["id"], row["text"], type=row["type"], meta=meta,
                                forwarded_from=origin)
