"""Вход, сессии, двухфакторная защита, код-пароль, приватность и блокировки."""
import hmac
import os
import re
import sqlite3
import time

from . import security
from .app import PRIVACY, RESERVED
from .errors import HttpError

USERNAME_RE = re.compile(r"[A-Za-z0-9_]{3,32}")
SESSION_IDLE = int(os.environ.get("SESSION_DAYS", "180")) * 86400
REGISTRATION = os.environ.get("REGISTRATION", "open")        # open | invite | closed
INVITE_CODE = os.environ.get("INVITE_CODE", "")
REGISTER_PER_HOUR = int(os.environ.get("REGISTER_PER_HOUR", "5"))
LOCK_FAILS = 5
AUTO_LOCK_CHOICES = (0, 60, 300, 3600, 18000)
DELETE_AFTER_CHOICES = (0, 30, 90, 180, 365, 548)


def register(app):
    r, db = app.route, app.db

    def text(req, key):
        value = req.body.get(key, "")
        return value if isinstance(value, str) else ""

    def log(user_id, event, req):
        db.execute("INSERT INTO security_events (user_id, event, ip, agent, created_at) VALUES (?,?,?,?,?)",
                   (user_id, event, req.ip, req.agent, time.time()))

    def open_session(user_id, req):
        token, now = security.new_token(), time.time()
        db.execute("INSERT INTO auth_sessions (token_hash, user_id, created_at, last_active, ip, agent) "
                   "VALUES (?,?,?,?,?,?)", (security.token_hash(token), user_id, now, now, req.ip, req.agent))
        req.set_session_cookie(token)

    def require_password(req, key="password"):
        """Повторная проверка пароля перед опасным действием: открытой вкладки недостаточно."""
        app.limit(f"reauth:{req.user['id']}", 10, 900)
        if not security.verify_password(text(req, key), req.user["password_hash"]):
            raise HttpError(400, "err.wrong_password")
        app.limits.reset(f"reauth:{req.user['id']}")

    def use_second_factor(user, code):
        """Проверить и сразу погасить код: TOTP одноразовый, код восстановления удаляется."""
        with db.tx():
            fresh = app.get_user(user["id"])
            step = security.totp_verify(fresh["totp_secret"], code, fresh["totp_last"])
            if step:
                db.execute("UPDATE users SET totp_last = ? WHERE id = ?", (step, user["id"]))
                return True
            return bool(db.execute("DELETE FROM recovery_codes WHERE user_id = ? AND code_hash = ?",
                                   (user["id"], security.recovery_hash(code))).rowcount)

    def require_second_factor(req):
        if req.user["totp_secret"]:
            app.limit(f"totp:{req.user['id']}", 10, 900)
            if not use_second_factor(req.user, text(req, "code")):
                raise HttpError(400, "err.bad_code")

    def check_username(username, own_id=0):
        low = username.lower()
        if not USERNAME_RE.fullmatch(username) or low in RESERVED or low.startswith("deleted_"):
            raise HttpError(400, "err.username_invalid")
        if db.one("SELECT 1 AS x FROM users WHERE username = ? AND id != ?", (username, own_id)):
            raise HttpError(409, "err.username_taken")

    def check_display_name(name):
        if not name:
            raise HttpError(400, "err.name_empty")
        if security.is_official_name(name):
            raise HttpError(400, "err.name_reserved")

    # ------------------------------------------------------------ вход
    @r("GET", "/api/session", auth=False, locked_ok=True)
    def session(req):
        return {"authenticated": bool(req.user), "locked": bool(req.session and req.session["locked"]),
                "registration": REGISTRATION if REGISTRATION in ("open", "invite") else "closed"}

    @r("POST", "/api/register", auth=False)
    def register_user(req):
        if REGISTRATION not in ("open", "invite"):
            raise HttpError(403, "err.registration_closed")
        app.limit(f"register-try:{req.ip_key}", 30, 3600)
        if REGISTRATION == "invite" and not (INVITE_CODE and hmac.compare_digest(
                text(req, "invite").encode(), INVITE_CODE.encode())):
            raise HttpError(403, "err.bad_invite")
        username, password = text(req, "username").strip(), text(req, "password")
        check_username(username)
        problem = security.password_problem(password, username)
        if problem:
            raise HttpError(400, problem)
        app.limit(f"register:{req.ip_key}", REGISTER_PER_HOUR, 3600)
        name = security.clean_name(text(req, "display_name"), 64) or username
        check_display_name(name)
        try:
            user = app.create_user(username, password, name)
        except sqlite3.IntegrityError:
            raise HttpError(409, "err.username_taken")
        app.get_or_create_private(user["id"], user["id"])  # «Избранное»
        open_session(user["id"], req)
        log(user["id"], "register", req)
        app.plugins.emit("user:registered", user)
        return {"user": app.user_public(user, user["id"])}

    @r("POST", "/api/login", auth=False)
    def login(req):
        username = text(req, "username").strip().lower()[:64]
        # лимиты: на адрес; на пару адрес+логин; на логин целиком (распределённый перебор)
        pair = f"login:{req.ip_key}:{username}"
        app.limit(f"login-ip:{req.ip_key}", 40, 900)
        app.limit(pair, 8, 900)
        user = db.one("SELECT * FROM users WHERE username = ? AND is_bot = 0 AND deleted = 0", (username,))
        # с адреса, откуда владелец уже входил, общий лимит не действует: иначе чужим перебором его можно не пускать
        if not (user and db.one("SELECT 1 AS x FROM security_events WHERE user_id = ? AND ip = ? "
                                "AND event IN ('login', 'register')", (user["id"], req.ip))):
            app.limit(f"login-user:{username}", 100, 3600)
        ok = security.verify_password(text(req, "password"), user["password_hash"] if user else security.DUMMY_HASH)
        if not user or not ok:
            if user:
                log(user["id"], "login_failed", req)
            raise HttpError(401, "err.bad_credentials")
        if user["banned"]:
            raise HttpError(403, "err.banned")
        if user["totp_secret"]:
            if not text(req, "code"):
                raise HttpError(401, "err.code_required", extra={"code_required": True})
            app.limit(f"totp:{user['id']}", 10, 900)
            if not use_second_factor(user, text(req, "code")):
                log(user["id"], "code_failed", req)
                raise HttpError(401, "err.bad_code", extra={"code_required": True})
            app.limits.reset(f"totp:{user['id']}")
        app.limits.reset(pair)
        if security.needs_rehash(user["password_hash"]):
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                       (security.hash_password(text(req, "password")), user["id"]))
        open_session(user["id"], req)
        log(user["id"], "login", req)
        app.service_notify(user["id"], "svc.new_login", device=security.device_name(req.agent), ip=req.ip)
        return {"user": app.user_public(user, user["id"])}

    @r("POST", "/api/logout", locked_ok=True)
    def logout(req):
        app.end_sessions(req.user["id"], only=req.session["id"])
        req.clear_session_cookie()
        return {"ok": True}

    # ------------------------------------------------------------ профиль
    @r("GET", "/api/me")
    def me(req):
        u = req.user
        return {**app.user_public(u, u["id"]), "privacy": app.privacy(u), "two_factor": bool(u["totp_secret"]),
                "delete_after_days": u["delete_after_days"], "has_passcode": bool(req.session["passcode_hash"]),
                "auto_lock": req.session["auto_lock"]}

    @r("PATCH", "/api/me")
    def update_me(req):
        app.limit(f"profile:{req.user['id']}", 30, 600)      # каждое изменение рассылается всем знакомым
        b, sets = req.body, {}
        if "display_name" in b:
            sets["display_name"] = security.clean_name(b["display_name"], 64)
            check_display_name(sets["display_name"])
        if "bio" in b:
            sets["bio"] = security.clean_text(b["bio"])[:200]
        if "username" in b and str(b["username"]).strip() != req.user["username"]:
            sets["username"] = str(b["username"]).strip()
            check_username(sets["username"], req.user["id"])
            app.limit(f"rename:{req.user['id']}", 10, 86400)
        if "avatar_file_id" in b:
            fid = b["avatar_file_id"]
            sets["avatar"] = None if fid is None else app.own_image(fid, req.user["id"])["token"]
        if sets:
            cols = ", ".join(f"{k} = ?" for k in sets)
            try:
                db.execute(f"UPDATE users SET {cols} WHERE id = ?", (*sets.values(), req.user["id"]))
            except sqlite3.IntegrityError:
                raise HttpError(409, "err.username_taken")
        app.broadcast_profile(req.user["id"])
        user = app.user_public(app.get_user(req.user["id"]), req.user["id"])
        app.plugins.emit("user:updated", user)
        return user

    @r("POST", "/api/me/password")
    def change_password(req):
        require_password(req, "old_password")
        new = text(req, "new_password")
        problem = security.password_problem(new, req.user["username"])
        if problem:
            raise HttpError(400, problem)
        require_second_factor(req)
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (security.hash_password(new), req.user["id"]))
        app.end_sessions(req.user["id"], keep=req.session["id"])
        log(req.user["id"], "password_changed", req)
        app.service_notify(req.user["id"], "svc.password_changed")
        return {"ok": True}

    @r("POST", "/api/me/delete")
    def delete_me(req):
        require_password(req)
        require_second_factor(req)
        app.delete_account(req.user["id"])
        req.clear_session_cookie()
        return {"ok": True}

    @r("POST", "/api/me/delete_after")
    def delete_after(req):
        days = int(req.body.get("days", 0))
        if days not in DELETE_AFTER_CHOICES:
            raise HttpError(400, "err.bad_request")
        db.execute("UPDATE users SET delete_after_days = ? WHERE id = ?", (days, req.user["id"]))
        return {"ok": True}

    # ------------------------------------------------------------ приватность и блокировки
    @r("POST", "/api/me/privacy")
    def set_privacy(req):
        app.limit(f"profile:{req.user['id']}", 30, 600)
        key, value = text(req, "key"), text(req, "value")
        if key not in PRIVACY or value not in PRIVACY[key][0]:
            raise HttpError(400, "err.bad_request")
        db.execute("UPDATE users SET privacy = json_set(privacy, '$.' || ?, ?) WHERE id = ?",
                   (key, value, req.user["id"]))
        app.broadcast_profile(req.user["id"])
        return app.privacy(app.get_user(req.user["id"]))

    @r("GET", "/api/blocks")
    def blocks(req):
        return [app.user_public(u, req.user["id"]) for u in db.all(
            "SELECT u.* FROM blocks b JOIN users u ON u.id = b.blocked_id WHERE b.user_id = ?", (req.user["id"],))]

    @r("POST", "/api/blocks/{user_id}")
    def block(req, user_id):
        uid, other = req.user["id"], app.get_user(int(user_id))
        app.limit(f"block:{uid}", 60, 600)
        if not app.can_see_user(uid, other) or other["id"] in (uid, app.service_bot["id"]):
            raise HttpError(404, "err.user_not_found")
        db.execute("INSERT OR IGNORE INTO blocks (user_id, blocked_id) VALUES (?, ?)", (uid, other["id"]))
        for row in db.all("SELECT chat_id FROM secret_chats WHERE (initiator_id = ? AND peer_id = ?) OR "
                          "(initiator_id = ? AND peer_id = ?)", (uid, other["id"], other["id"], uid)):
            app.delete_chat(row["chat_id"])
        app.broadcast_profile(uid)
        return {"ok": True}

    @r("DELETE", "/api/blocks/{user_id}")
    def unblock(req, user_id):
        app.limit(f"block:{req.user['id']}", 60, 600)
        db.execute("DELETE FROM blocks WHERE user_id = ? AND blocked_id = ?", (req.user["id"], int(user_id)))
        app.broadcast_profile(req.user["id"])
        return {"ok": True}

    # ------------------------------------------------------------ активные сессии
    @r("GET", "/api/sessions")
    def sessions(req):
        return [{"id": s["id"], "ip": s["ip"], "agent": s["agent"], "created_at": s["created_at"],
                 "last_active": s["last_active"], "current": s["id"] == req.session["id"]}
                for s in db.all("SELECT * FROM auth_sessions WHERE user_id = ? ORDER BY last_active DESC",
                                (req.user["id"],))]

    @r("DELETE", "/api/sessions/{session_id}")
    def end_session(req, session_id):
        if not app.end_sessions(req.user["id"], only=int(session_id)):
            raise HttpError(404, "err.not_found")
        log(req.user["id"], "session_ended", req)
        return {"ok": True}

    @r("POST", "/api/sessions/end_others")
    def end_others(req):
        app.end_sessions(req.user["id"], keep=req.session["id"])
        log(req.user["id"], "sessions_ended", req)
        return {"ok": True}

    @r("GET", "/api/security_log")
    def security_log(req):
        return db.all("SELECT event, ip, agent, created_at FROM security_events WHERE user_id = ? "
                      "ORDER BY id DESC LIMIT 50", (req.user["id"],))

    # ------------------------------------------------------------ двухфакторная защита
    @r("POST", "/api/2fa/setup")
    def setup_2fa(req):
        require_password(req)
        if req.user["totp_secret"]:
            raise HttpError(409, "err.already_enabled")
        secret = security.totp_secret()
        db.execute("UPDATE users SET totp_pending = ? WHERE id = ?", (secret, req.user["id"]))
        return {"secret": secret,
                "uri": f"otpauth://totp/Messenger:{req.user['username']}?secret={secret}&issuer=Messenger"}

    @r("POST", "/api/2fa/enable")
    def enable_2fa(req):
        app.limit(f"totp:{req.user['id']}", 10, 900)
        user = app.get_user(req.user["id"])
        step = user["totp_pending"] and security.totp_verify(user["totp_pending"], text(req, "code"))
        if not step:
            raise HttpError(400, "err.bad_code")
        codes = security.recovery_codes()
        with db.tx():
            db.execute("UPDATE users SET totp_secret = totp_pending, totp_pending = NULL, totp_last = ? WHERE id = ?",
                       (step, user["id"]))
            db.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user["id"],))
            for c in codes:
                db.execute("INSERT INTO recovery_codes (user_id, code_hash) VALUES (?, ?)",
                           (user["id"], security.recovery_hash(c)))
        app.end_sessions(user["id"], keep=req.session["id"])
        log(user["id"], "2fa_enabled", req)
        app.service_notify(user["id"], "svc.2fa_enabled")
        return {"recovery_codes": codes}

    @r("POST", "/api/2fa/disable")
    def disable_2fa(req):
        require_password(req)
        require_second_factor(req)
        with db.tx():
            db.execute("UPDATE users SET totp_secret = NULL, totp_pending = NULL WHERE id = ?", (req.user["id"],))
            db.execute("DELETE FROM recovery_codes WHERE user_id = ?", (req.user["id"],))
        log(req.user["id"], "2fa_disabled", req)
        app.service_notify(req.user["id"], "svc.2fa_disabled")
        return {"ok": True}

    # ------------------------------------------------------------ код-пароль (блокировка на сервере)
    @r("POST", "/api/passcode")
    def set_passcode(req):
        require_password(req)
        code, auto = text(req, "passcode"), int(req.body.get("auto_lock", 0))
        if auto not in AUTO_LOCK_CHOICES:
            raise HttpError(400, "err.bad_request")
        if code and not 4 <= len(code) <= 64:
            raise HttpError(400, "err.passcode_short")
        db.execute("UPDATE auth_sessions SET passcode_hash = ?, auto_lock = ?, lock_fails = 0 WHERE id = ?",
                   (security.hash_password(code) if code else None, auto if code else 0, req.session["id"]))
        return {"ok": True}

    @r("POST", "/api/lock")
    def lock(req):
        if not req.session["passcode_hash"]:
            raise HttpError(400, "err.no_passcode")
        db.execute("UPDATE auth_sessions SET locked = 1 WHERE id = ?", (req.session["id"],))
        app.hub.close_session(req.session["id"])
        return {"ok": True}

    @r("POST", "/api/unlock", locked_ok=True)
    def unlock(req):
        s = req.session
        with db.tx():       # попытка засчитывается до проверки: параллельными запросами лимит не обойти
            db.execute("UPDATE auth_sessions SET lock_fails = lock_fails + 1 WHERE id = ?", (s["id"],))
            row = db.one("SELECT lock_fails FROM auth_sessions WHERE id = ?", (s["id"],))
        fails = row["lock_fails"] if row else LOCK_FAILS + 1
        if fails <= LOCK_FAILS and s["passcode_hash"] \
                and security.verify_password(text(req, "passcode"), s["passcode_hash"]):
            db.execute("UPDATE auth_sessions SET locked = 0, lock_fails = 0, last_active = ? WHERE id = ?",
                       (time.time(), s["id"]))
            return {"ok": True}
        if fails >= LOCK_FAILS:
            app.end_sessions(req.user["id"], only=s["id"])
            log(req.user["id"], "passcode_failed", req)
            req.clear_session_cookie()
            raise HttpError(401, "err.auth_required")
        raise HttpError(400, "err.wrong_passcode")
