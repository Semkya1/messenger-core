"""Примитивы безопасности: пароли, TOTP, лимиты запросов, проверка файлов и имён.

Только стандартная библиотека. Собственных шифров здесь нет: scrypt, HMAC и
случайные числа берутся из hashlib/hmac/secrets.
"""
import base64
import collections
import hashlib
import hmac
import ipaddress
import re
import secrets
import struct
import threading
import time
import unicodedata

# ------------------------------------------------------------------ пароли
SCRYPT_LN, SCRYPT_R, SCRYPT_P = 15, 8, 1          # 32 МБ памяти на одну проверку
_scrypt_slots = threading.BoundedSemaphore(4)      # не даём исчерпать память параллельными входами

COMMON_PASSWORDS = frozenset("""
password password1 password12 password123 passw0rd 12345678 123456789 1234567890 11111111 00000000
87654321 qwerty123 qwertyuiop qwerty12 1q2w3e4r 1q2w3e4r5t 1qaz2wsx zaq12wsx iloveyou princess
football baseball superman sunshine trustno1 letmein1 welcome1 admin123 administrator abc12345
abcd1234 aa123456 a1234567 asdfghjkl asdf1234 zxcvbnm1 dragon123 monkey123 michelle jennifer
internet computer whatever starwars testtest test1234 changeme qazwsxedc 147258369 987654321
12341234 11223344 88888888 66666666 99999999 12121212 pass1234 parolparol parol123 пароль123
йцукенгш йцукен123 qwertyqwerty telegram messenger messenger1
""".split())


def _scrypt(password, salt, ln, r, p):
    with _scrypt_slots:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**ln, r=r, p=p,
                              maxmem=256 * 2**ln * r, dklen=64)


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_LN, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_LN}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    """Сравнение за постоянное время. Понимает и старый формат «соль$хэш»."""
    if len(password) > 1024:
        return False
    parts = (stored or "").split("$")
    try:
        if len(parts) == 6 and parts[0] == "scrypt":
            ln, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt, digest = bytes.fromhex(parts[4]), bytes.fromhex(parts[5])
        elif len(parts) == 2:
            ln, r, p = 14, 8, 1
            salt, digest = bytes.fromhex(parts[0]), bytes.fromhex(parts[1])
        else:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(_scrypt(password, salt, ln, r, p), digest)


def needs_rehash(stored):
    return not (stored or "").startswith(f"scrypt${SCRYPT_LN}${SCRYPT_R}${SCRYPT_P}$")


# Сверяем с ним, если пользователя нет: время ответа не выдаёт, существует ли логин
DUMMY_HASH = hash_password(secrets.token_hex(16))


def password_problem(password, username=""):
    """Ключ ошибки или None, если пароль подходит."""
    if len(password) < 8:
        return "err.password_short"
    if len(password) > 128:
        return "err.password_long"
    low = password.lower()
    if low in COMMON_PASSWORDS or len(set(low)) < 4 or (username and low == username.lower()):
        return "err.password_weak"
    return None


# ------------------------------------------------------------------ токены
def new_token():
    return secrets.token_urlsafe(32)


def token_hash(token):
    """В базе хранится только хэш: утечка базы не даёт войти в чужие сессии."""
    return hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()


# ------------------------------------------------------------------ TOTP (RFC 6238)
def totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp_code(secret, step):
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 15
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def totp_verify(secret, code, last_step=0, now=None):
    """Номер шага, если код верный и ещё не использован, иначе None."""
    code = re.sub(r"\s", "", str(code or ""))
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    current = int((time.time() if now is None else now) // 30)
    found = None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(totp_code(secret, step), code) and step > last_step:
            found = step
    return found


def recovery_codes(n=8):
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    raw = ["".join(secrets.choice(alphabet) for _ in range(12)) for _ in range(n)]
    return [f"{c[:4]}-{c[4:8]}-{c[8:]}" for c in raw]


def recovery_hash(code):
    return hashlib.sha256(re.sub(r"[^a-z0-9]", "", str(code).lower()).encode()).hexdigest()


# ------------------------------------------------------------------ лимиты
class RateLimiter:
    """Скользящее окно в памяти. hit() считает попытку ДО проверки, поэтому параллельные запросы не обходят лимит."""

    MAX_KEYS = 100_000

    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()

    def hit(self, key, limit, window):
        """0 — можно; иначе через сколько секунд повторить."""
        now = time.monotonic()
        with self._lock:
            q, _ = self._hits.get(key, (None, 0))
            if q is None:
                if len(self._hits) >= self.MAX_KEYS:
                    self._prune(now)
                q = collections.deque()
            while q and q[0] <= now - window:
                q.popleft()
            self._hits[key] = (q, window)
            if len(q) >= limit:
                return max(1, int(q[0] + window - now) + 1)
            q.append(now)
            return 0

    def reset(self, key):
        with self._lock:
            self._hits.pop(key, None)

    def _prune(self, now):
        for key in [k for k, (q, w) in self._hits.items() if not q or q[-1] <= now - w]:
            del self._hits[key]
        # под атакой с огромного числа адресов выкидываем самые старые записи
        for key in list(self._hits)[:max(0, len(self._hits) - self.MAX_KEYS + 1)]:
            del self._hits[key]

    def prune(self):
        with self._lock:
            self._prune(time.monotonic())


def ip_bucket(ip):
    """IPv6 считаем подсетями /64: у одного человека их адресов миллиарды."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip.split('%')[0]}/64", strict=False).network_address)
    return str(addr)


# ------------------------------------------------------------------ тексты и файлы
MAX_INPUT = 20_000        # длиннее не обрабатываем вовсе: посимвольная очистка мегабайтов — способ загрузить сервер
_FORBIDDEN = {"Cc", "Cs", "Co", "Cn"}
_INVISIBLE = set("​‎‏⁠﻿­؜᠎") | {chr(c) for c in range(0x202A, 0x202F)} | {
    chr(c) for c in range(0x2066, 0x206A)}


def clean_name(value, limit):
    """Имя без управляющих, невидимых и разворачивающих текст символов (защита от подделки имён)."""
    text = unicodedata.normalize("NFC", str(value or "")[:MAX_INPUT])
    text = "".join(ch for ch in text if ch not in _INVISIBLE and unicodedata.category(ch) not in _FORBIDDEN)
    return " ".join(text.split())[:limit].strip()


def clean_text(value):
    """Текст сообщения: оставляем переводы строк, убираем управляющие символы и одиночные суррогаты."""
    return "".join(ch for ch in str(value or "")[:MAX_INPUT] if ch in "\n\t" or unicodedata.category(ch) not in {"Cc", "Cs"}).strip()


_LOOKALIKE = str.maketrans("асеорхуіјѕԁмтнвк0135$", "aceopxyijsdmthbkoiess")
_OFFICIAL = {"messenger", "messengerservice", "messengersupport", "messengersecurity", "support", "security",
             "admin", "administrator", "telegram"}
_OFFICIAL_RU = {"мессенджер", "поддержка", "техподдержка", "службабезопасности", "администратор", "администрация", "админ"}


def is_official_name(name):
    """Имя, под которым мошенник мог бы выдать себя за службу (в том числе похожими буквами)."""
    low = "".join(ch for ch in unicodedata.normalize("NFKD", name).casefold() if ch.isalnum() or ch == "$")
    plain = "".join(ch for ch in unicodedata.normalize("NFKC", name).casefold() if ch.isalnum())
    return low.translate(_LOOKALIKE) in _OFFICIAL or plain in _OFFICIAL_RU


def device_name(agent):
    """Короткое название устройства. В уведомления попадает только оно: текст User-Agent пишет сам входящий."""
    def first(table):
        return next((name for mark, name in table if mark in agent), "")
    browser = first((("Edg/", "Edge"), ("OPR/", "Opera"), ("YaBrowser", "Yandex"), ("Firefox", "Firefox"),
                     ("Chrome", "Chrome"), ("Safari", "Safari")))
    system = first((("Android", "Android"), ("iPhone", "iOS"), ("iPad", "iOS"), ("Windows", "Windows"),
                    ("Mac OS", "macOS"), ("Linux", "Linux")))
    return ", ".join(x for x in (browser, system) if x) or "?"


def clean_filename(value):
    name = clean_name(re.sub(r"[\\/:*?\"<>|]", "_", str(value or "")), 200).lstrip(".")
    return name or "file"


def sniff_mime(data):
    """Тип по содержимому, а не по словам клиента. Неизвестное — просто файл для скачивания."""
    head = data[:64]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    if head.startswith(b"OggS"):
        return "audio/ogg"
    if head[4:8] == b"ftyp":
        return "audio/mp4" if head[8:11] == b"M4A" else "video/mp4"
    if head.startswith(b"ID3") or (head[:1] == b"\xff" and len(head) > 1 and head[1] & 0xE6 in (0xE2, 0xE4)):
        return "audio/mpeg"
    return "application/octet-stream"
