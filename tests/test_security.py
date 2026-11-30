"""Автотесты безопасности. Запуск:  py -m unittest discover -s tests -v

Поднимают настоящий сервер на временной базе и проверяют его по HTTP, как это делал бы злоумышленник.
"""
import base64
import http.client
import json
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
import unittest

os.environ["REGISTER_PER_HOUR"] = "1000"
from core import security  # noqa: E402
from core import auth as auth_module  # noqa: E402
from core.db import DB  # noqa: E402
from core.http import create_server  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 50
KEY = base64.b64encode(b"\x04" + os.urandom(64)).decode()
PASSWORD = "correct-horse-7"


class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def raw(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = dict(headers or {})
        if self.cookie and "Cookie" not in h:
            h["Cookie"] = self.cookie
        c.request(method, path, body, h)
        r = c.getresponse()
        data = r.read()
        for name, value in r.getheaders():
            if name == "Set-Cookie":
                self.set_cookie = value
                self.cookie = value.split(";")[0]
        c.close()
        return r, data

    def call(self, method, path, body=None, ok=True, **headers):
        h = {"X-Requested-With": "messenger", "X-Lang": "en", **{k.replace("_", "-"): v for k, v in headers.items()}}
        r, data = self.raw(method, path, json.dumps(body) if body is not None else None, h)
        out = json.loads(data)
        if ok and r.status != 200:
            raise AssertionError(f"{method} {path}: {r.status} {out}")
        return out if ok else (r.status, out)

    def upload(self, data, name="a.png", ok=True):
        r, out = self.raw("POST", "/api/upload", data, {
            "X-Requested-With": "messenger", "X-File-Name": name, "Content-Type": "image/png"})
        return json.loads(out) if ok else r.status


class Base(unittest.TestCase):
    n = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.app, cls.server = create_server("127.0.0.1", 0, cls.tmp.name)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.app.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.app.db.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.app.limits._hits.clear()

    def user(self, prefix="user"):
        Base.n += 1
        c = Client(self.port)
        c.name = f"{prefix}{Base.n}"
        c.id = c.call("POST", "/api/register", {"username": c.name, "password": PASSWORD})["user"]["id"]
        return c

    def login(self, c, **extra):
        d = Client(self.port)
        d.call("POST", "/api/login", {"username": c.name, "password": PASSWORD, **extra})
        d.id, d.name = c.id, c.name
        return d

    def private(self, a, b):
        return a.call("POST", "/api/chats", {"type": "private", "user_id": b.id, "username": b.name})["id"]

    def say(self, c, chat, text="hi", **kw):
        return c.call("POST", f"/api/chats/{chat}/messages", {"text": text, **kw})

    def status(self, c, method, path, body=None, **h):
        return c.call(method, path, body, ok=False, **h)[0]


class Primitives(unittest.TestCase):
    def test_totp_rfc6238_vectors(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        for now, code in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
            self.assertEqual(security.totp_code(secret, now // 30), code)
            self.assertEqual(security.totp_verify(secret, code, now=now), now // 30)
        self.assertIsNone(security.totp_verify(secret, "287082", last_step=1, now=59))

    def test_passwords(self):
        h = security.hash_password("secret-пароль")
        self.assertTrue(security.verify_password("secret-пароль", h))
        self.assertFalse(security.verify_password("x", h))
        self.assertFalse(security.verify_password("", "!"))
        for weak in ("short", "password", "12345678", "aaaaaaaa", "qwerty123"):
            self.assertIsNotNone(security.password_problem(weak))

    def test_legacy_hash_still_works(self):
        import hashlib
        salt = os.urandom(16)
        old = salt.hex() + "$" + hashlib.scrypt(b"old-pass", salt=salt, n=2**14, r=8, p=1).hex()
        self.assertTrue(security.verify_password("old-pass", old))
        self.assertTrue(security.needs_rehash(old))

    def test_names_cannot_hide_text(self):
        self.assertEqual(security.clean_name("a\u202eb\u200b\n c\0", 64), "ab c")
        self.assertEqual(security.clean_filename("../../etc/pa\"ss\r\nwd"), "_.._etc_pa_sswd")

    def test_unknown_content_is_just_a_file(self):
        for data in (b"", b"<html>", b"<svg xmlns=", b"%PDF-1.7", b"MZ", b"GIF", b"RIFF1234XXXX"):
            self.assertEqual(security.sniff_mime(data), "application/octet-stream")

    def test_rate_limiter_is_atomic(self):
        lim, passed = security.RateLimiter(), []
        ts = [threading.Thread(target=lambda: passed.append(lim.hit("k", 5, 60) == 0)) for _ in range(40)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sum(passed), 5)

    def test_ip_buckets(self):
        self.assertEqual(security.ip_bucket("2001:db8::1"), security.ip_bucket("2001:db8::ffff"))
        self.assertEqual(security.ip_bucket("::ffff:10.0.0.1"), "10.0.0.1")

    def test_old_database_is_migrated(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            p = os.path.join(d, "m.db")
            c = sqlite3.connect(p)
            c.executescript("""
                CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL COLLATE NOCASE,
                  display_name TEXT NOT NULL, password_hash TEXT NOT NULL, is_bot INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
                CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id INTEGER, created_at REAL);
                CREATE TABLE chats (id INTEGER PRIMARY KEY, type TEXT, title TEXT, created_by INTEGER, created_at REAL);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, text TEXT, type TEXT,
                  meta TEXT DEFAULT '{}', deleted INTEGER DEFAULT 0, created_at REAL);
                INSERT INTO users VALUES (1,'bob','Bob','a$b',0,0);
                INSERT INTO sessions VALUES ('plain-token',1,0);
                INSERT INTO chats VALUES (1,'group','g',1,0);
                INSERT INTO messages VALUES (1,1,1,'erased','text','{}',1,0),(2,1,1,'kept','text','{}',0,0);""")
            c.commit()
            c.close()
            db = DB(p)
            self.assertEqual([m["text"] for m in db.all("SELECT * FROM messages")], ["kept"])
            self.assertIsNone(db.one("SELECT 1 AS x FROM sqlite_master WHERE name = 'sessions'"))
            self.assertEqual(db.one("SELECT privacy FROM users")["privacy"], "{}")
            db.close()


class Sessions(Base):
    def test_cookie_flags_and_hashed_storage(self):
        c = self.user()
        self.assertIn("HttpOnly", c.set_cookie)
        self.assertIn("SameSite=Strict", c.set_cookie)
        token = c.cookie.split("=", 1)[1]
        stored = [s["token_hash"] for s in self.app.db.all("SELECT token_hash FROM auth_sessions")]
        self.assertNotIn(token, stored)
        self.assertIn(security.token_hash(token), stored)

    def test_csrf_is_rejected(self):
        c = self.user()
        body = json.dumps({"bio": "hacked"})
        for headers in ({}, {"X-Requested-With": "messenger", "Origin": "https://evil.example"},
                        {"X-Requested-With": "messenger", "Sec-Fetch-Site": "cross-site"},
                        {"X-Requested-With": "messenger", "Origin": "null"}):
            r, _ = c.raw("PATCH", "/api/me", body, headers)
            self.assertEqual(r.status, 403, headers)
        self.assertEqual(c.call("GET", "/api/me")["bio"], "")
        r, _ = c.raw("GET", "/api/me", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 403)

    def test_all_private_routes_need_login(self):
        c = Client(self.port)
        for m, rx, fn, auth, raw, locked_ok in self.app.routes:
            if auth:
                path = re.sub(r"\(\?P<\w+>\[\^/\]\+\)", "1", rx.pattern)
                self.assertEqual(self.status(c, m, path), 401, path)
        for method, path in (("GET", "/api/me"), ("GET", "/api/chats"), ("GET", "/api/users?q=abc"), ("GET", "/api/events"),
                             ("GET", "/api/config"), ("POST", "/api/upload"), ("GET", "/files/aaaaaaaaaaaaaaaa"),
                             ("GET", "/api/sessions"), ("POST", "/api/secret"), ("POST", "/api/plugins/reactions/toggle")):
            self.assertEqual(self.status(c, method, path), 401, path)
        public = {rx.pattern for m, rx, fn, auth, raw, l in self.app.routes if not auth}
        self.assertEqual(public, {"/api/session", "/api/register", "/api/login", "/api/locales", "/api/locales/(?P<code>[^/]+)"})

    def test_logout_and_remote_end(self):
        a = self.user()
        b = self.login(a)
        sid = next(s["id"] for s in b.call("GET", "/api/sessions") if not s["current"])
        b.call("DELETE", f"/api/sessions/{sid}")
        self.assertEqual(self.status(a, "GET", "/api/me"), 401)
        old = b.cookie
        b.call("POST", "/api/logout")
        b.cookie = old
        self.assertEqual(self.status(b, "GET", "/api/me"), 401)

    def test_cannot_end_foreign_session(self):
        a, b = self.user(), self.user()
        sid = a.call("GET", "/api/sessions")[0]["id"]
        self.assertEqual(self.status(b, "DELETE", f"/api/sessions/{sid}"), 404)
        a.call("GET", "/api/me")

    def test_password_change_ends_other_sessions(self):
        a = self.user()
        b = self.login(a)
        self.assertEqual(self.status(a, "POST", "/api/me/password", {"old_password": "x", "new_password": "new-horse-99"}), 400)
        a.call("POST", "/api/me/password", {"old_password": PASSWORD, "new_password": "new-horse-99"})
        self.assertEqual(self.status(b, "GET", "/api/me"), 401)
        a.call("GET", "/api/me")

    def test_idle_session_expires(self):
        a = self.user()
        self.app.db.execute("UPDATE auth_sessions SET last_active = ? WHERE user_id = ?",
                            (time.time() - auth_module.SESSION_IDLE - 10, a.id))
        self.assertEqual(self.status(a, "GET", "/api/me"), 401)

    def test_stream_closes_when_session_ends(self):
        a = self.user()
        b = self.login(a)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/api/events", headers={"Cookie": a.cookie})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        b.call("POST", "/api/sessions/end_others")
        data = r.read()          # вернётся только после закрытия потока сервером
        self.assertNotIn(b"message:new", data)
        c.close()

    def test_new_login_is_reported(self):
        a = self.user()
        self.login(a)
        chat = next(c for c in a.call("GET", "/api/chats") if c["peer"] and c["peer"]["username"] == "messenger_service")
        self.assertEqual(chat["last_message"]["meta"]["i18n"], "svc.new_login")
        self.assertEqual(self.status(a, "DELETE", f"/api/chats/{chat['id']}"), 400)

    def test_banned_user(self):
        a = self.user()
        self.app.db.execute("UPDATE users SET banned = 1 WHERE id = ?", (a.id,))
        self.assertEqual(self.status(a, "GET", "/api/me"), 401)
        self.assertEqual(self.status(Client(self.port), "POST", "/api/login", {"username": a.name, "password": PASSWORD}), 403)


class BruteForce(Base):
    def test_login_is_limited_even_with_right_password(self):
        a = self.user()
        c = Client(self.port)
        codes = [self.status(c, "POST", "/api/login", {"username": a.name, "password": "wrong-pass"}) for _ in range(10)]
        self.assertEqual(codes[:8], [401] * 8)
        self.assertEqual(codes[8:], [429] * 2)
        self.assertEqual(self.status(c, "POST", "/api/login", {"username": a.name, "password": PASSWORD}), 429)

    def test_unknown_user_looks_the_same(self):
        a = self.user()
        c = Client(self.port)
        x = c.call("POST", "/api/login", {"username": a.name, "password": "wrong-pass"}, ok=False)
        y = c.call("POST", "/api/login", {"username": "no_such_user", "password": "wrong-pass"}, ok=False)
        self.assertEqual(x, y)

    def test_weak_passwords_and_reserved_names(self):
        c = Client(self.port)
        for body in ({"username": "okname1", "password": "12345678"}, {"username": "okname1", "password": "short"},
                     {"username": "admin", "password": PASSWORD}, {"username": "messenger_service", "password": PASSWORD},
                     {"username": "deleted_5", "password": PASSWORD}, {"username": "a b", "password": PASSWORD},
                     {"username": ["x"], "password": {"a": 1}}):
            self.assertEqual(self.status(c, "POST", "/api/register", body), 400, body)

    def test_bot_cannot_log_in(self):
        self.assertEqual(self.status(Client(self.port), "POST", "/api/login", {"username": "dicebot", "password": "!"}), 401)

    def test_message_flood(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        codes = [self.status(a, "POST", f"/api/chats/{chat}/messages", {"text": "x"}) for _ in range(45)]
        self.assertIn(429, codes)


class TwoFactor(Base):
    def enable(self, a):
        secret = a.call("POST", "/api/2fa/setup", {"password": PASSWORD})["secret"]
        code = security.totp_code(secret, int(time.time() // 30))
        codes = a.call("POST", "/api/2fa/enable", {"code": code})["recovery_codes"]
        return secret, code, codes

    def test_full_cycle(self):
        a = self.user()
        self.assertEqual(self.status(a, "POST", "/api/2fa/setup", {"password": "nope"}), 400)
        secret, used, codes = self.enable(a)
        c = Client(self.port)
        st, out = c.call("POST", "/api/login", {"username": a.name, "password": PASSWORD}, ok=False)
        self.assertEqual((st, out.get("code_required")), (401, True))
        self.assertIsNone(c.cookie)
        # использованный код второй раз не подходит
        self.assertEqual(self.status(c, "POST", "/api/login", {"username": a.name, "password": PASSWORD, "code": used}), 401)
        self.app.db.execute("UPDATE users SET totp_last = 0 WHERE id = ?", (a.id,))
        code = security.totp_code(secret, int(time.time() // 30))
        self.login(a, code=code)
        self.assertEqual(self.status(c, "POST", "/api/login", {"username": a.name, "password": PASSWORD, "code": code}), 401)
        self.login(a, code=codes[0].upper())
        self.assertEqual(self.status(c, "POST", "/api/login", {"username": a.name, "password": PASSWORD, "code": codes[0]}), 401)
        # отключить нельзя без кода
        self.assertEqual(self.status(a, "POST", "/api/2fa/disable", {"password": PASSWORD}), 400)
        a.call("POST", "/api/2fa/disable", {"password": PASSWORD, "code": codes[1]})
        self.login(a)

    def test_code_guessing_is_limited(self):
        a = self.user()
        self.enable(a)
        c = Client(self.port)
        out = []
        for _ in range(12):
            self.app.limits.reset(f"login:127.0.0.1:{a.name}")
            out.append(self.status(c, "POST", "/api/login", {"username": a.name, "password": PASSWORD, "code": "000000"}))
        self.assertEqual(out[-1], 429)

    def test_wrong_password_does_not_reveal_2fa(self):
        a = self.user()
        self.enable(a)
        st, out = Client(self.port).call("POST", "/api/login", {"username": a.name, "password": "wrong-pass"}, ok=False)
        self.assertNotIn("code_required", out)


class Passcode(Base):
    def test_lock_is_enforced_by_server(self):
        a = self.user()
        f = a.upload(PNG)
        a.call("POST", "/api/passcode", {"password": PASSWORD, "passcode": "4321", "auto_lock": 60})
        a.call("POST", "/api/lock")
        for method, path in (("GET", "/api/chats"), ("GET", "/api/me"), ("GET", "/api/events"), ("GET", f["url"]),
                             ("POST", "/api/passcode"), ("POST", "/api/upload")):
            self.assertEqual(self.status(a, method, path), 423, path)
        self.assertEqual(self.status(a, "POST", "/api/unlock", {"passcode": "0000"}), 400)
        a.call("POST", "/api/unlock", {"passcode": "4321"})
        a.call("GET", "/api/chats")

    def test_five_wrong_attempts_end_session(self):
        a = self.user()
        a.call("POST", "/api/passcode", {"password": PASSWORD, "passcode": "4321"})
        a.call("POST", "/api/lock")
        codes = [self.status(a, "POST", "/api/unlock", {"passcode": "0000"}) for _ in range(5)]
        self.assertEqual(codes, [400] * 4 + [401])
        self.assertEqual(self.status(a, "POST", "/api/unlock", {"passcode": "4321"}), 401)

    def test_auto_lock(self):
        a = self.user()
        a.call("POST", "/api/passcode", {"password": PASSWORD, "passcode": "4321", "auto_lock": 60})
        self.app.db.execute("UPDATE auth_sessions SET last_active = ? WHERE user_id = ?", (time.time() - 500, a.id))
        self.assertEqual(self.status(a, "GET", "/api/me"), 423)


class Access(Base):
    """Чужие чаты, сообщения и файлы недоступны."""

    def test_outsider_cannot_touch_chat(self):
        a, b, x = self.user(), self.user(), self.user()
        chat = self.private(a, b)
        m = self.say(a, chat, "private")["id"]
        own = self.private(x, a)
        for method, path, body in (
                ("GET", f"/api/chats/{chat}", None), ("GET", f"/api/chats/{chat}/messages", None),
                ("GET", f"/api/chats/{chat}/search?q=private", None), ("POST", f"/api/chats/{chat}/messages", {"text": "x"}),
                ("POST", f"/api/chats/{chat}/pin", {"message_id": m}), ("POST", f"/api/chats/{chat}/ttl", {"ttl": 86400}),
                ("DELETE", f"/api/chats/{chat}", None), ("POST", f"/api/chats/{chat}/typing", {}),
                ("POST", f"/api/chats/{chat}/read", {"message_id": m}),
                ("PATCH", f"/api/messages/{m}", {"text": "x"}), ("DELETE", f"/api/messages/{m}", None),
                ("POST", f"/api/messages/{m}/forward", {"chat_id": own}),
                ("POST", "/api/plugins/reactions/toggle", {"message_id": m, "emoji": "🔥"})):
            self.assertEqual(self.status(x, method, path, body), 404, path)
        # ответ на чужое сообщение не раскрывает его текст
        self.assertIsNone(self.say(x, own, "q", reply_to=m)["reply"])

    def test_cannot_edit_or_delete_others(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        m = self.say(a, chat)["id"]
        self.assertEqual(self.status(b, "PATCH", f"/api/messages/{m}", {"text": "x"}), 403)
        self.assertEqual(self.status(b, "DELETE", f"/api/messages/{m}"), 403)

    def test_removed_member_loses_everything(self):
        a, b = self.user(), self.user()
        self.private(a, b)
        g = a.call("POST", "/api/chats", {"type": "group", "title": "g", "member_ids": [b.id]})["id"]
        m = self.say(b, g, "mine")["id"]
        f = a.upload(PNG)
        self.say(a, g, "", file_id=f["id"])
        self.assertEqual(b.raw("GET", f["url"])[0].status, 200)
        a.call("DELETE", f"/api/chats/{g}/members/{b.id}")
        self.assertEqual(self.status(b, "PATCH", f"/api/messages/{m}", {"text": "x"}), 404)
        self.assertEqual(self.status(b, "GET", f"/api/chats/{g}/messages"), 404)
        self.assertEqual(b.raw("GET", f["url"])[0].status, 404)

    def test_files_need_access(self):
        a, b, x = self.user(), self.user(), self.user()
        f = a.upload(PNG)
        self.say(a, self.private(a, b), "", file_id=f["id"])
        self.assertEqual(b.raw("GET", f["url"])[0].status, 200)
        self.assertEqual(x.raw("GET", f["url"])[0].status, 404)
        self.assertEqual(Client(self.port).raw("GET", f["url"])[0].status, 401)
        # чужой файл нельзя отправить от себя или поставить на аватар
        self.assertEqual(self.status(x, "POST", f"/api/chats/{self.private(x, a)}/messages", {"file_id": f["id"]}), 404)
        self.assertEqual(self.status(x, "PATCH", "/api/me", {"avatar_file_id": f["id"]}), 404)

    def test_group_owner_rights(self):
        a, b, c = self.user(), self.user(), self.user()
        self.private(a, b), self.private(a, c)
        g = a.call("POST", "/api/chats", {"type": "group", "title": "g", "member_ids": [b.id, c.id]})["id"]
        for method, path, body in (("PATCH", f"/api/chats/{g}", {"title": "x"}), ("DELETE", f"/api/chats/{g}", None),
                                   ("DELETE", f"/api/chats/{g}/members/{c.id}", None),
                                   ("POST", f"/api/chats/{g}/ttl", {"ttl": 86400})):
            self.assertEqual(self.status(b, method, path, body), 403)
        a.call("POST", f"/api/chats/{g}/leave")
        self.assertIn(b.call("GET", f"/api/chats/{g}")["owner_id"], (b.id, c.id))

    def test_users_cannot_be_enumerated(self):
        a, b = self.user("zzalpha"), self.user("zzbeta")
        names = {u["username"] for u in a.call("GET", "/api/users?q=")}
        self.assertNotIn(b.name, names)
        self.assertEqual(a.call("GET", "/api/users?q=%25"), [])
        self.assertEqual(a.call("GET", "/api/users?q=___"), [])
        self.assertEqual(self.status(a, "GET", f"/api/users/{b.id}"), 404)
        self.assertIn(b.name, {u["username"] for u in a.call("GET", f"/api/users?q={b.name}")})

    def test_deleted_message_is_really_gone(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        f = a.upload(PNG + os.urandom(8))
        m = self.say(a, chat, "top-secret-text", file_id=f["id"])["id"]
        path = os.path.join(self.app.upload_dir, f["url"].split("/")[-1])
        self.assertTrue(os.path.exists(path))
        a.call("DELETE", f"/api/messages/{m}")
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(self.app.db.one("SELECT 1 AS x FROM messages WHERE text LIKE '%top-secret-text%'"))

    def test_forward_drops_service_fields(self):
        a = self.user()
        b = self.login(a)
        chat = next(c for c in b.call("GET", "/api/chats") if c["peer"] and c["peer"]["username"] == "messenger_service")
        saved = b.call("POST", "/api/chats", {"type": "saved"})["id"]
        out = b.call("POST", f"/api/messages/{chat['last_message']['id']}/forward", {"chat_id": saved})
        self.assertEqual(out["meta"], {})
        self.assertEqual(self.status(b, "PATCH", f"/api/messages/{out['id']}", {"text": "fake"}), 403)


class Privacy(Base):
    def test_block(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        self.say(a, chat)
        m = self.say(b, chat)["id"]
        a.call("POST", f"/api/blocks/{b.id}")
        for method, path, body in (("POST", f"/api/chats/{chat}/messages", {"text": "x"}),
                                   ("PATCH", f"/api/messages/{m}", {"text": "x"}),
                                   ("POST", f"/api/chats/{chat}/pin", {"message_id": m}),
                                   ("POST", "/api/secret", {"user_id": a.id, "key": KEY}),
                                   ("POST", "/api/chats", {"type": "group", "title": "g", "member_ids": [a.id]})):
            self.assertEqual(self.status(b, method, path, body), 403, path)
        seen = b.call("GET", f"/api/users/{a.id}")
        self.assertTrue(seen["last_seen_hidden"])
        self.assertFalse(seen["online"])
        self.assertEqual(b.call("GET", f"/api/users?q={a.name}"), [])
        self.assertEqual(self.status(a, "POST", f"/api/chats/{chat}/messages", {"text": "x"}), 403)
        a.call("DELETE", f"/api/blocks/{b.id}")
        self.say(b, chat)

    def test_photo_rule_covers_file_itself(self):
        a, b = self.user(), self.user()
        self.private(a, b)
        f = a.upload(PNG)
        a.call("PATCH", "/api/me", {"avatar_file_id": f["id"]})
        self.assertEqual(b.raw("GET", f["url"])[0].status, 200)
        a.call("POST", "/api/me/privacy", {"key": "photo", "value": "nobody"})
        self.assertIsNone(b.call("GET", f"/api/users/{a.id}")["avatar"])
        self.assertEqual(b.raw("GET", f["url"])[0].status, 404)

    def test_last_seen_is_mutual(self):
        a, b = self.user(), self.user()
        self.private(a, b)
        a.call("POST", "/api/me/privacy", {"key": "last_seen", "value": "nobody"})
        self.assertTrue(b.call("GET", f"/api/users/{a.id}")["last_seen_hidden"])
        self.assertTrue(a.call("GET", f"/api/users/{b.id}")["last_seen_hidden"])

    def test_messages_and_groups_from_contacts_only(self):
        a, b = self.user(), self.user()
        chat = self.private(b, a)
        a.call("POST", "/api/me/privacy", {"key": "messages", "value": "contacts"})
        a.call("POST", "/api/me/privacy", {"key": "groups", "value": "contacts"})
        self.assertEqual(self.status(b, "POST", f"/api/chats/{chat}/messages", {"text": "spam"}), 403)
        self.assertEqual(self.status(b, "POST", "/api/chats", {"type": "group", "title": "g", "member_ids": [a.id]}), 403)
        self.say(a, chat)          # написав первым, человек делает собеседника контактом
        self.say(b, chat)

    def test_auto_delete(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        self.assertEqual(self.status(a, "POST", f"/api/chats/{chat}/ttl", {"ttl": 7}), 400)
        a.call("POST", f"/api/chats/{chat}/ttl", {"ttl": 86400})
        m = self.say(a, chat)
        self.assertAlmostEqual(m["expires_at"], time.time() + 86400, delta=5)
        self.app.db.execute("UPDATE messages SET expires_at = 1 WHERE id = ?", (m["id"],))
        self.app.erase_expired()
        self.assertNotIn(m["id"], [x["id"] for x in a.call("GET", f"/api/chats/{chat}/messages")])

    def test_account_deletion(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        self.say(a, chat, "bye")
        g = a.call("POST", "/api/chats", {"type": "group", "title": "g", "member_ids": [b.id]})["id"]
        self.assertEqual(self.status(a, "POST", "/api/me/delete", {"password": "x"}), 400)
        a.call("POST", "/api/me/delete", {"password": PASSWORD})
        self.assertEqual(self.status(Client(self.port), "POST", "/api/login", {"username": a.name, "password": PASSWORD}), 401)
        self.assertEqual(b.call("GET", f"/api/chats/{g}")["owner_id"], b.id)
        peer = b.call("GET", f"/api/chats/{chat}")["peer"]
        self.assertTrue(peer["is_deleted"])
        self.assertEqual(peer["display_name"], "")
        self.assertEqual(self.status(b, "POST", f"/api/chats/{chat}/messages", {"text": "x"}), 403)

    def test_inactive_account_cleanup(self):
        a, b = self.user(), self.user()
        for c, days in ((a, 30), (b, 0)):
            c.call("POST", "/api/me/delete_after", {"days": days})
            self.app.db.execute("UPDATE users SET created_at = 1, last_seen = 1 WHERE id = ?", (c.id,))
            self.app.db.execute("UPDATE auth_sessions SET last_active = ? WHERE user_id = ?", (time.time() - 40 * 86400, c.id))
        self.app.hourly()
        self.assertEqual(self.app.get_user(a.id)["deleted"], 1)
        self.assertEqual(self.app.get_user(b.id)["deleted"], 0)


class Secret(Base):
    def chat(self):
        a, b = self.user(), self.user()
        self.private(a, b)
        cid = a.call("POST", "/api/secret", {"user_id": b.id, "key": KEY})["id"]
        b.call("POST", f"/api/secret/{cid}/accept", {"key": KEY})
        return a, b, cid

    def body(self, n=1, **kw):
        return {"n": n, "iv": base64.b64encode(os.urandom(12)).decode(), "ct": base64.b64encode(os.urandom(64)).decode(), **kw}

    def test_only_two_devices(self):
        a, b, cid = self.chat()
        a2, b2 = self.login(a), self.login(b)
        a.call("POST", f"/api/secret/{cid}/messages", self.body())
        for other in (a2, b2, self.user()):
            self.assertEqual(self.status(other, "GET", f"/api/chats/{cid}/messages"), 404)
            self.assertEqual(self.status(other, "POST", f"/api/secret/{cid}/messages", self.body()), 404)
            self.assertNotIn(cid, [c["id"] for c in other.call("GET", "/api/chats")])
        self.assertEqual(len(b.call("GET", f"/api/chats/{cid}/messages")), 1)

    def test_plain_operations_are_refused(self):
        a, b, cid = self.chat()
        m = a.call("POST", f"/api/secret/{cid}/messages", self.body())["id"]
        dst = a.call("POST", "/api/chats", {"type": "saved"})["id"]
        for method, path, body in (("POST", f"/api/chats/{cid}/messages", {"text": "plain"}),
                                   ("POST", f"/api/messages/{m}/forward", {"chat_id": dst}),
                                   ("PATCH", f"/api/messages/{m}", {"text": "x"}),
                                   ("POST", f"/api/chats/{cid}/pin", {"message_id": m}),
                                   ("GET", f"/api/chats/{cid}/search?q=a", None),
                                   ("POST", "/api/plugins/reactions/toggle", {"message_id": m, "emoji": "🔥"})):
            self.assertIn(self.status(a, method, path, body), (400, 403, 404), path)

    def test_server_stores_only_ciphertext(self):
        a, b, cid = self.chat()
        a.call("POST", f"/api/secret/{cid}/messages", self.body(text="leak", plain="leak"))
        row = self.app.db.one("SELECT * FROM messages WHERE chat_id = ?", (cid,))
        self.assertEqual(row["text"], "")
        self.assertEqual(set(json.loads(row["meta"])), {"enc"})

    def test_self_destruct_starts_on_read(self):
        a, b, cid = self.chat()
        a.call("POST", f"/api/secret/{cid}/ttl", {"ttl": 5})
        m = a.call("POST", f"/api/secret/{cid}/messages", self.body())
        self.assertIsNone(m["expires_at"])
        a.call("POST", f"/api/chats/{cid}/read", {"message_id": m["id"]})
        self.assertIsNone(self.app.db.one("SELECT expires_at FROM messages WHERE id = ?", (m["id"],))["expires_at"])
        b.call("POST", f"/api/chats/{cid}/read", {"message_id": m["id"]})
        self.app.db.execute("UPDATE messages SET expires_at = expires_at - 6 WHERE id = ?", (m["id"],))
        self.app.erase_expired()
        self.assertEqual(a.call("GET", f"/api/chats/{cid}/messages"), [])

    def test_logout_destroys_chat(self):
        a, b, cid = self.chat()
        b.call("POST", "/api/logout")
        self.assertIsNone(self.app.get_chat(cid))
        self.assertEqual(self.status(a, "GET", f"/api/chats/{cid}"), 404)

    def test_chat_of_vanished_device_is_erased(self):
        a, b, cid = self.chat()
        self.app.db.execute("DELETE FROM auth_sessions WHERE user_id = ?", (b.id,))
        self.app.hourly()
        self.assertIsNone(self.app.get_chat(cid))

    def test_accept_only_once_and_only_by_peer(self):
        a, b = self.user(), self.user()
        self.private(a, b)
        cid = a.call("POST", "/api/secret", {"user_id": b.id, "key": KEY})["id"]
        self.assertEqual(self.status(a, "POST", f"/api/secret/{cid}/accept", {"key": KEY}), 409)
        self.assertEqual(self.status(self.user(), "POST", f"/api/secret/{cid}/accept", {"key": KEY}), 404)
        b.call("POST", f"/api/secret/{cid}/accept", {"key": KEY})
        self.assertEqual(self.status(b, "POST", f"/api/secret/{cid}/accept", {"key": KEY}), 409)
        for bad in ("", "AAAA", None, 5, base64.b64encode(b"\x02" + b"1" * 64).decode()):
            self.assertEqual(self.status(a, "POST", "/api/secret", {"user_id": b.id, "key": bad}), 400)


class Protocol(Base):
    """HTTP-уровень: заголовки, загрузки, мусорные запросы."""

    def test_security_headers(self):
        r, body = Client(self.port).raw("GET", "/")
        csp = r.getheader("Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe", csp)
        for h in ("X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy", "Permissions-Policy"):
            self.assertTrue(r.getheader(h), h)
        self.assertNotIn("Python", r.getheader("Server"))
        self.assertNotIn(b"<script>", body)
        self.assertNotIn(b" style=", body)

    def test_html_and_svg_are_never_shown(self):
        a = self.user()
        for data, name in ((b"<script>alert(1)</script>", "x.png"), (b"<svg onload=alert(1)>", "x.svg"),
                           (b"<!doctype html>", "x.html")):
            f = a.upload(data, name)
            r, _ = a.raw("GET", f["url"])
            self.assertEqual(r.getheader("Content-Type"), "application/octet-stream")
            self.assertTrue(r.getheader("Content-Disposition").startswith("attachment"))
            self.assertIn("sandbox", r.getheader("Content-Security-Policy"))
            self.assertEqual(self.status(a, "PATCH", "/api/me", {"avatar_file_id": f["id"]}), 400)

    def test_filename_cannot_inject_headers(self):
        a = self.user()
        f = a.upload(PNG, "a%0d%0aX-Evil:%201%22.png")
        r, _ = a.raw("GET", f["url"])
        self.assertIsNone(r.getheader("X-Evil"))

    def test_range(self):
        a = self.user()
        f = a.upload(PNG)
        r, d = a.raw("GET", f["url"], headers={"Range": "bytes=0-3"})
        self.assertEqual((r.status, d), (206, PNG[:4]))
        self.assertEqual(a.raw("GET", f["url"], headers={"Range": "bytes=9999-"})[0].status, 416)
        etag = a.raw("GET", f["url"])[0].getheader("ETag")
        self.assertEqual(a.raw("GET", f["url"], headers={"If-None-Match": etag})[0].status, 304)
        self.assertEqual(Client(self.port).raw("GET", f["url"], headers={"If-None-Match": etag})[0].status, 401)

    def test_path_traversal(self):
        c = Client(self.port)
        for p in ("/../server.py", "/..%2fserver.py", "/%2e%2e/core/app.py", "/plugins/../server.py", "/plugins/dice_bot.py",
                  "/..\\server.py", "/C:/Windows/win.ini", "//etc/passwd", "/files/../messenger.db", "/data/messenger.db"):
            self.assertIn(c.raw("GET", p)[0].status, (400, 401, 404), p)

    def test_garbage_never_crashes(self):
        a = self.user()
        for method, path, body in (
                ("GET", "/api/users/99999999999999999999999", None), ("GET", "/api/chats/abc", None),
                ("POST", "/api/chats", {"type": "group", "title": {"a": 1}, "member_ids": "zzz"}),
                ("POST", "/api/chats", {"type": "private", "user_id": None}), ("PATCH", "/api/me", {"display_name": "\u200b"}),
                ("PATCH", "/api/me", {"avatar_file_id": "x"}), ("POST", "/api/me/privacy", {"key": "x", "value": []}),
                ("POST", "/api/passcode", {"password": PASSWORD, "passcode": "4321", "auto_lock": "x"}),
                ("GET", "/api/chats/1/messages?limit=-5&before=x", None), ("POST", "/api/secret", {"user_id": [], "key": 1})):
            self.assertIn(self.status(a, method, path, body), (400, 404), path)
        r, _ = a.raw("POST", "/api/chats", b"[" * 100000, {"X-Requested-With": "messenger"})
        self.assertEqual(r.status, 400)

    def raw_socket(self, data):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(data)
        out = s.recv(4096)
        s.close()
        return out.split(b"\r\n")[0]

    def test_request_smuggling_shapes(self):
        base = b"POST /api/login HTTP/1.1\r\nHost: localhost\r\nX-Requested-With: messenger\r\n"
        self.assertIn(b"411", self.raw_socket(base + b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"))
        self.assertIn(b"400", self.raw_socket(base + b"Content-Length: 2\r\nContent-Length: 3\r\n\r\n{}"))
        self.assertIn(b"400", self.raw_socket(base + b"Content-Length: -1\r\n\r\n"))
        self.assertIn(b"413", self.raw_socket(base + b"Content-Length: 99999999999\r\n\r\n"))

    def test_upload_needs_login_before_body(self):
        line = self.raw_socket(b"POST /api/upload HTTP/1.1\r\nHost: localhost\r\nX-Requested-With: messenger\r\nContent-Length: 20000000\r\n\r\n")
        self.assertIn(b"401", line)      # тело ещё не отправлено, а отказ уже пришёл

    def test_quota(self):
        import core.app
        a, old = self.user(), core.app.USER_QUOTA
        core.app.USER_QUOTA = 100
        try:
            self.assertEqual(a.upload(PNG + b"0" * 100, ok=False), 413)
        finally:
            core.app.USER_QUOTA = old

    def test_orphan_files_are_collected(self):
        a = self.user()
        f = a.upload(PNG)
        self.app.collect_files(older_than=-1)
        self.assertEqual(a.raw("GET", f["url"])[0].status, 404)


class FoundByAttack(Base):
    """Дыры, найденные при попытке взлома. Каждая атака когда-то удалась."""

    def test_ids_cannot_be_walked(self):
        a, b = self.user(), self.user()
        for body in ({"type": "private", "user_id": b.id}, {"type": "private", "user_id": b.id, "username": "guess"},
                     {"type": "group", "title": "g", "member_ids": [b.id]}):
            self.assertEqual(self.status(a, "POST", "/api/chats", body), 404, body)
        g = a.call("POST", "/api/chats", {"type": "group", "title": "g", "member_ids": []})["id"]
        self.assertEqual(self.status(a, "POST", f"/api/chats/{g}/members", {"user_id": b.id}), 404)
        self.private(a, b)

    def test_one_message_cannot_hang_server(self):
        a = self.user()
        saved = a.call("POST", "/api/chats", {"type": "saved"})["id"]
        t0 = time.time()
        self.say(a, saved, ("http://" + "a" * 1300) * 3)
        self.assertLess(time.time() - t0, 2)
        self.assertEqual(self.status(a, "POST", f"/api/chats/{saved}/messages", {"text": "http://a " * 4}), 400)

    def test_ban_from_outside_cuts_open_stream(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("GET", "/api/events", headers={"Cookie": a.cookie})
        r = c.getresponse()
        self.app.db.execute("UPDATE users SET banned = 1 WHERE id = ?", (a.id,))      # как manage.py: мимо хаба
        self.say(b, chat, "not-for-banned")
        self.assertNotIn(b"not-for-banned", r.read())
        c.close()

    def test_idle_stream_obeys_auto_lock(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        a.call("POST", "/api/passcode", {"password": PASSWORD, "passcode": "4321", "auto_lock": 60})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("GET", "/api/events", headers={"Cookie": a.cookie})
        r = c.getresponse()
        self.app.db.execute("UPDATE auth_sessions SET last_active = 1 WHERE user_id = ?", (a.id,))
        self.say(b, chat, "not-for-locked")
        self.assertNotIn(b"not-for-locked", r.read())
        c.close()

    def test_blocked_cannot_react(self):
        a, b = self.user(), self.user()
        m = self.say(a, self.private(a, b))["id"]
        a.call("POST", f"/api/blocks/{b.id}")
        self.assertEqual(self.status(b, "POST", "/api/plugins/reactions/toggle", {"message_id": m, "emoji": "🔥"}), 403)

    def test_floods_are_limited(self):
        a, b = self.user(), self.user()
        chat = self.private(a, b)
        m = self.say(a, chat)["id"]
        for path, method, body, n in (("/api/me", "PATCH", {"bio": "x"}, 35), ("/api/me/privacy", "POST", {"key": "photo", "value": "everyone"}, 35),
                                      ("/api/plugins/reactions/toggle", "POST", {"message_id": m, "emoji": "🔥"}, 65),
                                      (f"/api/blocks/{b.id}", "DELETE", None, 65)):
            self.assertIn(429, [self.status(a, method, path, body) for _ in range(n)], path)
        sent = []
        real, self.app.hub.send_many = self.app.hub.send_many, lambda *x: sent.append(x)
        try:
            for _ in range(120):
                a.call("POST", f"/api/chats/{chat}/typing", {})
        finally:
            self.app.hub.send_many = real
        self.assertEqual(len(sent), 90)

    def test_login_alert_contains_no_attacker_text(self):
        a = self.user()
        c = Client(self.port)
        c.call("POST", "/api/login", {"username": a.name, "password": PASSWORD}, User_Agent="Call https://evil.example Chrome")
        chat = next(x for x in a.call("GET", "/api/chats") if x["peer"] and x["peer"]["username"] == "messenger_service")
        self.assertNotIn("evil", json.dumps(chat["last_message"]))
        self.assertEqual(chat["last_message"]["meta"]["params"]["device"], "Chrome")

    def test_cannot_pose_as_service(self):
        a = self.user()
        for name in ("Messenger", "MESSENGER", "M e s s e n g e r", "Mеssеngеr", "Mess3nger", "Мессенджер", "Support",
                     "Поддержка", "Ａdmin", "Mes\u200bsenger"):
            self.assertEqual(self.status(a, "PATCH", "/api/me", {"display_name": name}), 400, name)
        self.assertEqual(self.status(Client(self.port), "POST", "/api/register",
                                     {"username": "posing1", "password": PASSWORD, "display_name": "Messenger"}), 400)
        for name in ("Анна", "Messi", "Борис Админов"):
            a.call("PATCH", "/api/me", {"display_name": name})

    def test_owner_cannot_be_locked_out(self):
        import core.http as h
        a = self.user()
        h.TRUST_PROXY = True
        try:
            self.app.db.execute("UPDATE security_events SET ip = '10.0.0.1' WHERE user_id = ?", (a.id,))
            bad = [self.status(Client(self.port), "POST", "/api/login", {"username": a.name, "password": "bad"},
                               X_Forwarded_For=f"10.9.{i}.1") for i in range(105)]
            self.assertEqual(bad[-1], 429)
            Client(self.port).call("POST", "/api/login", {"username": a.name, "password": PASSWORD}, X_Forwarded_For="10.0.0.1")
        finally:
            h.TRUST_PROXY = False

    def test_dns_rebinding(self):
        for host in ("evil.example", "evil.example:8000", "127.0.0.1.evil.example", "localhost.evil.example", ""):
            r, _ = Client(self.port).raw("GET", "/api/session", headers={"Host": host})
            self.assertEqual(r.status, 421, host)
        for host in ("localhost", "127.0.0.1:8000", "[::1]:8000", "LOCALHOST:1"):
            r, _ = Client(self.port).raw("GET", "/api/session", headers={"Host": host})
            self.assertEqual(r.status, 200, host)

    def test_parallel_uploads_are_bounded(self):
        a = self.user()
        socks = []
        for _ in range(6):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            s.sendall(b"POST /api/upload HTTP/1.0\r\nHost: localhost\r\nX-Requested-With: messenger\r\nCookie: "
                      + a.cookie.encode() + b"\r\nContent-Length: 1000000\r\n\r\n")
            socks.append(s)
        time.sleep(1)
        refused = 0
        for s in socks:
            s.settimeout(0.5)
            try:
                refused += b" 429 " in s.recv(100)
            except TimeoutError:
                pass
            s.close()
        self.assertEqual(refused, 4)
        time.sleep(0.5)
        a.upload(PNG)               # места освободились

    def test_slow_headers_are_cut(self):
        import core.http as h
        old, h.HEADER_DEADLINE = h.HEADER_DEADLINE, 1
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            s.sendall(b"GET / HTTP/1.1\r\nHost: local")
            cut = False
            for _ in range(8):
                time.sleep(0.5)
                try:
                    s.sendall(b"x")          # капаем по байту, чтобы обычный тайм-аут не сработал
                except OSError:
                    cut = True
                    break
            s.settimeout(2)
            try:
                cut = cut or s.recv(100) == b""
            except ConnectionError:
                cut = True
            self.assertTrue(cut)
        finally:
            h.HEADER_DEADLINE = old

    def test_slow_connections_do_not_shut_out_visitors(self):
        import core.http as h
        old, h.MAX_CONNECTIONS = h.MAX_CONNECTIONS, 20
        socks = []
        try:
            for _ in range(20):
                s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                s.sendall(b"GET / HTTP/1.1\r\nX: ")
                socks.append(s)
            time.sleep(0.5)
            for _ in range(5):
                self.assertEqual(Client(self.port).raw("GET", "/api/session")[0].status, 200)
        finally:
            h.MAX_CONNECTIONS = old
            for s in socks:
                s.close()

    def test_too_big_body_gets_an_answer(self):
        r, data = Client(self.port).raw("POST", "/api/login", b"x" * 1_500_000, {"X-Requested-With": "messenger"})
        self.assertEqual(r.status, 413)


if __name__ == "__main__":
    unittest.main()
