"""Секретные чаты: сервер только передаёт открытые ключи и шифротекст.

Шифрование целиком в браузере (static/secret.js): ECDH P-256 -> HKDF-SHA-256 -> AES-256-GCM.
Чат привязан к одному устройству с каждой стороны; при завершении сессии он стирается.
"""
import base64
import binascii
import time

from .errors import HttpError

SECRET_TTL = (0, 5, 30, 60, 3600, 86400, 604800)
MAX_CIPHERTEXT = 32_000


def _b64(value, length=None, limit=None):
    try:
        raw = base64.b64decode(value, validate=True) if isinstance(value, str) else b""
    except (binascii.Error, ValueError):
        raw = b""
    if not raw or (length and len(raw) != length) or (limit and len(raw) > limit):
        raise HttpError(400, "err.bad_request")
    return value


def _key(value):
    _b64(value, length=65)
    if base64.b64decode(value)[0] != 4:          # несжатая точка P-256; на кривой ли она — проверит WebCrypto
        raise HttpError(400, "err.bad_request")
    return value


def register(app):
    r, db = app.route, app.db

    def info(chat_id):
        return db.one("SELECT * FROM secret_chats WHERE chat_id = ?", (chat_id,))

    @r("POST", "/api/secret")
    def create(req):
        uid = req.user["id"]
        app.limit(f"secret:{uid}", 20, 3600)
        peer = app.get_user(int(req.body.get("user_id", 0)))
        if not peer or peer["is_bot"] or peer["id"] == uid or not app.can_see_user(uid, peer):
            raise HttpError(404, "err.user_not_found")
        app.require_can_message(uid, peer)
        key = _key(req.body.get("key"))
        with db.tx():
            chat_id = db.execute(
                "INSERT INTO chats (type, created_by, created_at, secret) VALUES ('private', ?, ?, 1)",
                (uid, time.time())).lastrowid
            for member in (uid, peer["id"]):
                db.execute("INSERT INTO chat_members (chat_id, user_id) VALUES (?, ?)", (chat_id, member))
            db.execute("INSERT INTO secret_chats (chat_id, initiator_id, initiator_sid, initiator_key, peer_id, status) "
                       "VALUES (?,?,?,?,?,'pending')", (chat_id, uid, req.session["id"], key, peer["id"]))
        app.hub.send(peer["id"], "chat:new", {"chat_id": chat_id})
        return app.serialize_chat(app.get_chat(chat_id), uid)

    @r("POST", "/api/secret/{chat_id}/accept")
    def accept(req, chat_id):
        cid, uid = int(chat_id), req.user["id"]
        app.require_member(cid, uid, allow_secret=True)
        key = _key(req.body.get("key"))
        done = db.execute("UPDATE secret_chats SET peer_sid = ?, peer_key = ?, status = 'active' "
                          "WHERE chat_id = ? AND peer_id = ? AND status = 'pending'",
                          (req.session["id"], key, cid, uid)).rowcount
        if not done:
            raise HttpError(409, "err.secret_state")
        # на остальных устройствах приглашение исчезает
        app.hub.send_many([uid, info(cid)["initiator_id"]], "chat:update", {"chat_id": cid})
        return app.serialize_chat(app.get_chat(cid), uid)

    @r("POST", "/api/secret/{chat_id}/messages")
    def send(req, chat_id):
        cid, uid = int(chat_id), req.user["id"]
        chat = app.require_member(cid, uid, allow_secret=True)
        s = info(cid)
        if not s or s["status"] != "active":
            raise HttpError(409, "err.secret_state")
        app.require_can_write(chat, uid)
        app.limit(f"msg:{uid}", 40, 10)
        n = req.body.get("n")
        if not isinstance(n, int) or isinstance(n, bool) or not 0 < n < 2**31:
            raise HttpError(400, "err.bad_request")
        meta = {"enc": {"n": n, "iv": _b64(req.body.get("iv"), length=12),
                        "ct": _b64(req.body.get("ct"), limit=MAX_CIPHERTEXT)}}
        if req.body.get("file_id"):              # файл уже зашифрован на устройстве, его имя и ключ — внутри ct
            meta["file"] = app.file_public(app.own_file(req.body["file_id"], uid))
        return app.post_message(cid, uid, "", type="secret", meta=meta, run_hooks=False)

    @r("POST", "/api/secret/{chat_id}/ttl")
    def set_ttl(req, chat_id):
        cid, uid = int(chat_id), req.user["id"]
        app.require_member(cid, uid, allow_secret=True)
        ttl = int(req.body.get("ttl", 0))
        if ttl not in SECRET_TTL:
            raise HttpError(400, "err.bad_request")
        app.limit(f"chatedit:{uid}", 30, 600)
        db.execute("UPDATE chats SET ttl = ? WHERE id = ?", (ttl, cid))
        app.emit_to_chat(cid, "chat:update", {"chat_id": cid})
        return {"ok": True}
