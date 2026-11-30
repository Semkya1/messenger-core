"""Тонкая обёртка над SQLite: потокобезопасные запросы, транзакции, схема ядра и миграции."""
import contextlib
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL COLLATE NOCASE,
    display_name  TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_bot        INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    type       TEXT NOT NULL CHECK (type IN ('private', 'group')),
    title      TEXT,
    created_by INTEGER REFERENCES users(id),
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_members (
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id    INTEGER REFERENCES users(id),      -- NULL = системное сообщение
    text       TEXT NOT NULL,
    type       TEXT NOT NULL DEFAULT 'text',      -- text | voice | image | video | file | system | secret
    meta       TEXT NOT NULL DEFAULT '{}',        -- JSON: вложение, шифротекст, данные плагинов
    deleted    INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
CREATE INDEX IF NOT EXISTS idx_members_user ON chat_members(user_id);
CREATE TABLE IF NOT EXISTS files (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    token      TEXT UNIQUE NOT NULL,              -- имя файла на диске и часть URL
    owner_id   INTEGER NOT NULL REFERENCES users(id),
    name       TEXT NOT NULL,
    mime       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    created_at REAL NOT NULL
);
-- в каких сообщениях есть файл: по этой таблице решается, кому его можно отдать
CREATE TABLE IF NOT EXISTS message_files (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    file_id    INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    PRIMARY KEY (message_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_message_files_file ON message_files(file_id);
-- сессии: хранится только хэш токена
CREATE TABLE IF NOT EXISTS auth_sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash    TEXT UNIQUE NOT NULL,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at    REAL NOT NULL,
    last_active   REAL NOT NULL,
    ip            TEXT NOT NULL DEFAULT '',
    agent         TEXT NOT NULL DEFAULT '',
    passcode_hash TEXT,
    auto_lock     INTEGER NOT NULL DEFAULT 0,     -- секунды бездействия, 0 = выключено
    locked        INTEGER NOT NULL DEFAULT 0,
    lock_fails    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
CREATE TABLE IF NOT EXISTS recovery_codes (
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    PRIMARY KEY (user_id, code_hash)
);
CREATE TABLE IF NOT EXISTS blocks (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    blocked_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, blocked_id)
);
CREATE TABLE IF NOT EXISTS security_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event      TEXT NOT NULL,
    ip         TEXT NOT NULL DEFAULT '',
    agent      TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_security_events_user ON security_events(user_id, id);
-- секретный чат привязан к одной сессии (устройству) с каждой стороны; здесь только открытые ключи
CREATE TABLE IF NOT EXISTS secret_chats (
    chat_id       INTEGER PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
    initiator_id  INTEGER NOT NULL,
    initiator_sid INTEGER NOT NULL,
    initiator_key TEXT NOT NULL,
    peer_id       INTEGER NOT NULL,
    peer_sid      INTEGER,
    peer_key      TEXT,
    status        TEXT NOT NULL                   -- pending | active
);
"""

# Колонки, добавленные после первой версии. Для старых баз добавляются автоматически.
COLUMNS = [
    ("users", "bio", "TEXT NOT NULL DEFAULT ''"),
    ("users", "avatar", "TEXT"),                       # token файла
    ("users", "last_seen", "REAL"),
    ("users", "privacy", "TEXT NOT NULL DEFAULT '{}'"),
    ("users", "totp_secret", "TEXT"),
    ("users", "totp_pending", "TEXT"),
    ("users", "totp_last", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "banned", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "deleted", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "delete_after_days", "INTEGER NOT NULL DEFAULT 0"),   # удалить при бездействии, 0 = никогда
    ("chats", "avatar", "TEXT"),
    ("chats", "pinned_message_id", "INTEGER"),
    ("chats", "ttl", "INTEGER NOT NULL DEFAULT 0"),    # автоудаление, секунды
    ("chats", "secret", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_members", "last_read_id", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_members", "muted", "INTEGER NOT NULL DEFAULT 0"),
    ("messages", "reply_to", "INTEGER"),
    ("messages", "edited_at", "REAL"),
    ("messages", "forwarded_from", "TEXT"),
    ("messages", "ttl", "INTEGER NOT NULL DEFAULT 0"),
    ("messages", "expires_at", "REAL"),
]


class DB:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._depth = 0
        with self.lock:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA secure_delete = ON")     # удалённое затирается нулями
            self.conn.executescript(SCHEMA)
            for table, column, ddl in COLUMNS:
                self.ensure_column(table, column, ddl)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_expires ON messages(expires_at)")
            self._migrate()
            self.conn.commit()

    def _migrate(self):
        # в первых версиях токены сессий лежали в открытом виде — удаляем, всем нужно войти заново
        self.conn.execute("DROP TABLE IF EXISTS sessions")
        # раньше удалённые сообщения только помечались — стираем их по-настоящему
        self.conn.execute("DELETE FROM messages WHERE deleted = 1")
        self.conn.execute(
            """INSERT OR IGNORE INTO message_files (message_id, file_id)
               SELECT m.id, f.id FROM messages m JOIN files f ON f.id = json_extract(m.meta, '$.file.id')
               WHERE m.meta LIKE '%"file"%'"""
        )

    def ensure_column(self, table, column, ddl):
        """Добавить колонку, если её нет. Удобно и для плагинов."""
        with self.lock:
            existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    @contextlib.contextmanager
    def tx(self):
        """Несколько запросов как одно целое: либо все, либо ни одного."""
        with self.lock:
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self.conn.rollback()
                raise
            else:
                self._depth -= 1
                if self._depth == 0:
                    self.conn.commit()

    def execute(self, sql, params=()):
        """INSERT/UPDATE/DELETE/CREATE. Возвращает курсор (cur.lastrowid, cur.rowcount)."""
        with self.lock:
            try:
                cur = self.conn.execute(sql, params)
            except sqlite3.Error:
                if self._depth == 0:
                    self.conn.rollback()
                raise
            if self._depth == 0:
                self.conn.commit()
            return cur

    def one(self, sql, params=()):
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def all(self, sql, params=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def close(self):
        with self.lock:
            self.conn.close()
