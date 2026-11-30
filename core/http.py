"""HTTP-сервер: cookie-сессии, защита от CSRF, заголовки безопасности, лимиты соединений, TLS, файлы и SSE."""
import contextlib
import json
import os
import queue
import re
import socket
import sqlite3
import ssl
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

from . import i18n, security
from .app import MAX_UPLOAD, PLUGINS_DIR, STATIC_DIR, Messenger
from .auth import SESSION_IDLE
from .errors import HttpError
from .events import CLOSE
from .plugins import PluginError

TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}
MAX_JSON = 1_000_000
MAX_CONNECTIONS = 512
MAX_CONNECTIONS_PER_IP = 64
SOCKET_TIMEOUT = 30
HEADER_DEADLINE = 15       # на рукопожатие и заголовки целиком, даже если байты капают по одному
JSON_DEADLINE = 20
UPLOAD_DEADLINE = 180

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{10,64}")
INLINE_MIME = re.compile(r"(image/(png|jpeg|gif|webp)|audio/[\w.+-]+|video/(mp4|webm|ogg|quicktime))")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
    ".ico": "image/x-icon", ".json": "application/json; charset=utf-8",
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; "
       "connect-src 'self'; font-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'; "
       "object-src 'none'")
FILE_CSP = "default-src 'none'; sandbox; frame-ancestors 'none'"


class Request:
    """То, что видит обработчик маршрута."""

    def __init__(self, handler, method, path, query, body, raw, user, session, params):
        self._handler = handler
        self.method, self.path, self.query, self.params = method, path, query, params
        self.body = body              # dict из JSON
        self.raw = raw                # bytes (для эндпоинтов с raw=True, например загрузки файлов)
        self.user, self.session = user, session
        self.headers = handler.headers
        self.ip = handler.client_ip
        self.ip_key = security.ip_bucket(self.ip)
        self.agent = security.clean_name(handler.headers.get("User-Agent"), 200)

    def set_session_cookie(self, token):
        self._handler.session_cookie = (token, SESSION_IDLE)

    def clear_session_cookie(self):
        self._handler.session_cookie = ("", 0)


class Handler(BaseHTTPRequestHandler):
    app: Messenger = None
    timeout = SOCKET_TIMEOUT
    server_version = "Messenger"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def setup(self):
        super().setup()
        self.session_cookie = None

    def __getattr__(self, name):
        if name.startswith("do_") and name[3:] in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return lambda: self.dispatch(name[3:])
        raise AttributeError(name)

    # ------------------------------------------------------------ соединение
    @property
    def client_ip(self):
        if TRUST_PROXY:     # последний адрес дописал наш прокси, остальные мог подделать клиент
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            if forwarded:
                return forwarded[:64]
        return self.client_address[0]

    @property
    def secure(self):
        return isinstance(self.connection, ssl.SSLSocket) or (
            TRUST_PROXY and self.headers.get("X-Forwarded-Proto") == "https")

    @property
    def cookie_name(self):
        return "__Host-mcsid" if self.secure else "mcsid"

    def session_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.cookie_name:
                return value
        return ""

    def load_session(self):
        """(пользователь, сессия) по cookie. Просроченные сессии завершает, простаивающие — блокирует."""
        token = self.session_token()
        if not token or len(token) > 128:
            return None, None
        s = self.app.db.one("SELECT * FROM auth_sessions WHERE token_hash = ?", (security.token_hash(token),))
        if not s:
            return None, None
        now, user = time.time(), self.app.get_user(s["user_id"])
        if now - s["last_active"] > SESSION_IDLE or not user or user["banned"] or user["deleted"]:
            self.app.end_sessions(s["user_id"], only=s["id"])
            return None, None
        if s["auto_lock"] and s["passcode_hash"] and not s["locked"] and now - s["last_active"] > s["auto_lock"] + 60:
            self.app.db.execute("UPDATE auth_sessions SET locked = 1 WHERE id = ?", (s["id"],))
            self.app.hub.close_session(s["id"])
            s["locked"] = 1
        if not s["locked"] and (now - s["last_active"] > 30 or s["ip"] != self.client_ip):
            self.app.db.execute("UPDATE auth_sessions SET last_active = ?, ip = ? WHERE id = ?",
                                (now, self.client_ip, s["id"]))
        return user, s

    # ------------------------------------------------------------ ответы
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "microphone=(self), camera=(), geolocation=(), payment=(), usb=()")
        if self.secure:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        if self.session_cookie is not None:
            value, age = self.session_cookie
            self.send_header("Set-Cookie", f"{self.cookie_name}={value}; Path=/; HttpOnly; SameSite=Strict; "
                                           f"Max-Age={age}{'; Secure' if self.secure else ''}")
            self.session_cookie = None
        super().end_headers()

    def send_json(self, status, data, retry_after=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8", "replace")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", FILE_CSP)
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        """Ошибки самого HTTP-разбора — без подробностей о сервере."""
        try:
            self.send_response_only(code)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            BaseHTTPRequestHandler.end_headers(self)
        except OSError:
            pass

    def fail(self, e):
        self.send_json(e.status, {"error": e.message, **e.extra}, e.extra.get("retry_after"))

    # ------------------------------------------------------------ тело запроса
    def read_raw(self, limit, seconds):
        if self.headers.get("Transfer-Encoding"):
            raise HttpError(411, "err.bad_request")
        lengths = self.headers.get_all("Content-Length") or ["0"]
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0].strip()):
            raise HttpError(400, "err.bad_request")
        length = int(lengths[0])
        if length > limit:
            self.connection.settimeout(1)
            end, left = time.monotonic() + 3, min(length, 2_000_000)
            try:
                while left > 0 and time.monotonic() < end:     # дочитать немного, чтобы клиент увидел ответ
                    chunk = self.rfile.read1(65536)
                    left = left - len(chunk) if chunk else 0
            except OSError:
                pass
            self.connection.settimeout(SOCKET_TIMEOUT)
            raise HttpError(413, "err.file_too_big", mb=max(1, limit // 1024 // 1024))
        chunks, left, deadline = [], length, time.monotonic() + seconds
        while left:
            chunk = self.rfile.read1(min(left, 65536))
            if not chunk or time.monotonic() > deadline:
                raise HttpError(400, "err.bad_request")
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def read_json(self):
        data = self.read_raw(MAX_JSON, JSON_DEADLINE)
        if not data:
            return {}
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            raise HttpError(400, "err.bad_json")
        return parsed if isinstance(parsed, dict) else {}

    # ------------------------------------------------------------ проверки источника
    def check_origin(self, method):
        """Чужой сайт не может выполнить запрос от имени пользователя (CSRF)."""
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            raise HttpError(403, "err.cross_site")
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            raise HttpError(403, "err.cross_site")
        # свой заголовок чужая страница не добавит без разрешения CORS, а его мы не даём никому
        if method != "GET" and self.headers.get("X-Requested-With") != "messenger":
            raise HttpError(403, "err.cross_site")

    def dispatch(self, method):
        self.server.headers_done(self.connection)
        self.app.current_session = None
        i18n.set_lang(i18n.pick(self.headers.get("X-Lang") or self.headers.get("Accept-Language")))
        try:
            url = urlsplit(self.path)
            path = url.path
            query = {k: v[0] for k, v in parse_qs(url.query, max_num_fields=20).items()}
            host = (self.headers.get("Host") or "").lower()
            allowed = self.server.allowed_hosts       # чужое имя в Host — подмена DNS или ошибка настройки
            if allowed and host not in allowed and re.sub(r":[0-9]+$", "", host) not in allowed:
                raise HttpError(421, "err.not_found")
            if path.startswith(("/api/", "/files/")):
                self.app.limit(f"ip:{security.ip_bucket(self.client_ip)}", 1500, 60)
            if path.startswith("/api/"):
                return self.serve_api(method, path, query)
            if method != "GET":
                raise HttpError(405, "err.not_found")
            if path.startswith("/files/"):
                return self.serve_file(path[len("/files/"):])
            return self.serve_static(path)
        except HttpError as e:
            self.safe(lambda: self.fail(e))
        except PluginError as e:
            error = i18n.t(str(e))
            self.safe(lambda: self.send_json(400, {"error": error}))
        except (ValueError, TypeError, OverflowError, sqlite3.DataError):
            self.safe(lambda: self.send_json(400, {"error": i18n.t("err.bad_request")}))
        except OSError:
            pass                     # клиент отключился
        except Exception:
            traceback.print_exc()    # подробности только в журнал сервера
            self.safe(lambda: self.send_json(500, {"error": i18n.t("err.internal")}))

    @staticmethod
    def safe(fn):
        try:
            fn()
        except OSError:
            pass

    def serve_api(self, method, path, query):
        self.check_origin(method)
        user, session = self.load_session()
        self.app.current_session = session["id"] if session else None
        if method == "GET" and path == "/api/events":
            self.require(user, session)
            return self.sse(user, session)
        for m, rx, fn, auth, raw, locked_ok in self.app.routes:
            match = rx.fullmatch(path) if m == method else None
            if not match:
                continue
            if auth:
                self.require(user, session, locked_ok)
            elif session and session["locked"] and not locked_ok:
                raise HttpError(423, "err.locked")
            if raw:
                uid = user["id"] if user else 0
                self.app.limit(f"upload:{uid}", 60, 600)       # до чтения тела
                slot = self.app.upload_slot(uid)
            else:
                slot = contextlib.nullcontext()
            with slot:
                body, data = ({}, self.read_raw(MAX_UPLOAD, UPLOAD_DEADLINE)) if raw else (self.read_json(), None)
                req = Request(self, method, path, query, body, data, user, session, match.groupdict())
                result = fn(req, **match.groupdict())
            status, answer = result if isinstance(result, tuple) else (200, result)
            return self.send_json(status, answer)
        raise HttpError(404, "err.not_found")

    @staticmethod
    def require(user, session, locked_ok=False):
        if not user:
            raise HttpError(401, "err.auth_required")
        if session["locked"] and not locked_ok:
            raise HttpError(423, "err.locked", extra={"locked": True})

    # ------------------------------------------------------------ статика и файлы
    def serve_static(self, path):
        if path.startswith("/plugins/"):
            name = path[len("/plugins/"):]
            if name not in self.app.plugins.client_scripts + self.app.plugins.client_styles:
                raise HttpError(404, "err.not_found")
            root, rel = PLUGINS_DIR, name
        else:
            root, rel = STATIC_DIR, "index.html" if path in ("", "/") else path.lstrip("/")
        if "\0" in rel:
            raise HttpError(404, "err.not_found")
        file_path = os.path.realpath(os.path.join(root, rel))
        if not file_path.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(file_path):
            raise HttpError(404, "err.not_found")
        with open(file_path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(os.path.splitext(file_path)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def serve_file(self, token):
        """Файл отдаётся только вошедшему пользователю, у которого есть к нему доступ."""
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            raise HttpError(403, "err.cross_site")
        user, session = self.load_session()
        self.require(user, session)
        self.app.current_session = session["id"]
        f = self.app.db.one("SELECT * FROM files WHERE token = ?", (token,)) if TOKEN_RE.fullmatch(token) else None
        path = os.path.join(self.app.upload_dir, f["token"]) if f else ""
        if not f or not self.app.can_read_file(f, user["id"]) or not os.path.isfile(path):
            raise HttpError(404, "err.file_not_found")
        size, etag = os.path.getsize(path), f'"{f["token"][:16]}"'
        start, end, status = 0, size - 1, 200
        m = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", (self.headers.get("Range") or "").strip())
        if m and (m[1] or m[2]):
            if m[1]:
                start, end = int(m[1]), min(int(m[2]), size - 1) if m[2] else size - 1
            else:
                start = max(0, size - int(m[2]))
            status = 206
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
        elif self.headers.get("If-None-Match") == etag:      # доступ уже проверен, файл в кэше браузера актуален
            self.send_response(304)
            self.send_header("ETag", etag)
            return self.end_headers()
        inline = bool(INLINE_MIME.fullmatch(f["mime"]))
        self.send_response(status)
        self.send_header("Content-Type", f["mime"] if inline else "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition",
                         f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(f['name'], safe='')}")
        self.send_header("Content-Security-Policy", FILE_CSP)
        self.send_header("Cache-Control", "private, no-cache")     # при каждом показе доступ проверяется заново
        self.send_header("ETag", etag)
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # ------------------------------------------------------------ события
    def stream_alive(self, user_id, session_id):
        s = self.app.db.one(
            """SELECT s.* FROM auth_sessions s JOIN users u ON u.id = s.user_id
               WHERE s.id = ? AND u.id = ? AND s.locked = 0 AND u.banned = 0 AND u.deleted = 0""", (session_id, user_id))
        return bool(s) and not (s["auto_lock"] and s["passcode_hash"]
                                and time.time() - s["last_active"] > s["auto_lock"] + 60)

    def sse(self, user, session):
        q, became_online = self.app.hub.subscribe(user["id"], session["id"])
        if q is None:
            raise HttpError(429, "err.flood", seconds=30)
        try:
            # сессию могли завершить между проверкой и подпиской
            if not self.stream_alive(user["id"], session["id"]):
                raise HttpError(401, "err.auth_required")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            if became_online:
                self.app.set_presence(user["id"], True)
            self.wfile.write(b": connected\n\n")
            while True:
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    item = None
                # сессию могли завершить, запереть или заблокировать в обход этого процесса (manage.py)
                if item == CLOSE or not self.stream_alive(user["id"], session["id"]):
                    return
                if item is None:
                    self.wfile.write(b": ping\n\n")
                    continue
                payload = json.dumps({"event": item[0], "data": item[1]}, ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8", "replace"))
        finally:
            if self.app.hub.unsubscribe(user["id"], q):
                self.app.set_presence(user["id"], False)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = os.name != "nt"      # в Windows этот флаг позволил бы двум программам занять один порт

    def __init__(self, address, handler, tls=None, allowed_hosts=frozenset()):
        self.tls = tls
        self.allowed_hosts = allowed_hosts
        self._waiting = {}          # соединения, которые ещё не прислали заголовки: сокет -> срок
        self._waiting_lock = threading.Lock()
        self._conn_lock = threading.Lock()
        self._conns = {}
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        ip = security.ip_bucket(client_address[0])
        with self._conn_lock:
            busy = not TRUST_PROXY and self._conns.get(ip, 0) >= MAX_CONNECTIONS_PER_IP
            if not busy and sum(self._conns.values()) >= MAX_CONNECTIONS:
                busy = not self._evict_waiting()      # освобождаем место за счёт того, кто тянет время
            if not busy:
                self._conns[ip] = self._conns.get(ip, 0) + 1
        if busy:
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(ip)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(security.ip_bucket(client_address[0]))

    def _release(self, ip):
        with self._conn_lock:
            self._conns[ip] = self._conns.get(ip, 1) - 1
            if self._conns[ip] <= 0:
                del self._conns[ip]

    def finish_request(self, request, client_address):
        if not self.tls:
            return self._serve(request, client_address)
        request.settimeout(10)           # рукопожатие в потоке соединения, чтобы никто не остановил приём остальных
        with self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as secure:
            self._serve(secure, client_address, handshake=True)

    def _serve(self, sock, client_address, handshake=False):
        with self._waiting_lock:
            self._waiting[sock] = time.monotonic() + HEADER_DEADLINE
        try:
            if handshake:
                sock.do_handshake()
            super().finish_request(sock, client_address)
        finally:
            self.headers_done(sock)

    def _evict_waiting(self):
        """Разорвать самое старое соединение без заголовков. Обычный браузер присылает их сразу."""
        with self._waiting_lock:
            if not self._waiting:
                return False
            sock = min(self._waiting, key=self._waiting.get)
            del self._waiting[sock]
        self._cut(sock)
        return True

    @staticmethod
    def _cut(sock):
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    def headers_done(self, sock):
        with self._waiting_lock:
            self._waiting.pop(sock, None)

    def service_actions(self):
        """Вызывается из serve_forever дважды в секунду: рвём соединения, которые тянут время."""
        now = time.monotonic()
        with self._waiting_lock:
            late = [s for s, end in self._waiting.items() if end < now]
            for s in late:
                del self._waiting[s]
        for s in late:
            self._cut(s)

    def handle_error(self, request, client_address):
        pass                             # обрывы и неудачные рукопожатия — обычное дело


def create_server(host, port, data_dir, tls_cert=None, tls_key=None):
    i18n.load()
    app = Messenger(data_dir)

    # встроенная команда /help — список всех команд, включая команды плагинов
    def help_cmd(ctx):
        lines = [i18n.t("sys.help_title")]
        for name, c in sorted(app.plugins.commands.items()):
            desc = i18n.t(f"cmd.{name}")
            desc = c["description"] if desc == f"cmd.{name}" else desc
            lines.append(f"/{name} — {desc}" if desc else f"/{name}")
        return "\n".join(lines)

    app.plugins.commands["help"] = {"fn": help_cmd, "description": "Commands list", "plugin": "core"}
    app.plugins.load_all(PLUGINS_DIR)

    tls = None
    if tls_cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(tls_cert, tls_key)
    handler = type("BoundHandler", (Handler,), {"app": app})
    allowed = ALLOWED_HOSTS
    if not allowed and not TRUST_PROXY and host in ("127.0.0.1", "localhost", "::1"):
        allowed = {"localhost", "127.0.0.1", "[::1]"}
    server = Server((host, port), handler, tls, frozenset(allowed))
    app.start_janitor()
    return app, server
