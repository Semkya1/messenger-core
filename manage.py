"""Администрирование:  py manage.py <команда>

  users                    список пользователей
  reset-password <логин>   новый случайный пароль, все сеансы завершаются
  disable-2fa <логин>      отключить двухфакторную защиту (потерян телефон и коды)
  ban <логин> / unban <логин>
  backup <файл.zip>        резервная копия базы и файлов (можно при работающем сервере)
"""
import os
import secrets
import sqlite3
import sys
import tempfile
import zipfile

from core import security
from core.db import DB

DATA = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))


def main(argv):
    if not argv:
        return print(__doc__)
    cmd, arg = argv[0], argv[1] if len(argv) > 1 else None
    path = os.path.join(DATA, "messenger.db")
    if not os.path.exists(path):
        sys.exit(f"База не найдена: {path}")
    db = DB(path)
    if cmd == "users":
        for u in db.all("SELECT * FROM users WHERE is_bot = 0 AND deleted = 0 ORDER BY id"):
            print(u["id"], u["username"], u["display_name"], "[2FA]" if u["totp_secret"] else "",
                  "[заблокирован]" if u["banned"] else "")
        return
    if cmd == "backup" and arg:
        os.umask(0o077)
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(arg, "x", zipfile.ZIP_DEFLATED) as z:
            copy = os.path.join(tmp, "messenger.db")
            target = sqlite3.connect(copy)
            with db.lock:
                db.conn.backup(target)
            target.close()
            z.write(copy, "messenger.db")
            uploads = os.path.join(DATA, "uploads")
            for name in os.listdir(uploads) if os.path.isdir(uploads) else ():
                z.write(os.path.join(uploads, name), f"uploads/{name}")
        return print(f"Готово: {arg}. Внутри все переписки — храните копию в зашифрованном месте.")
    user = db.one("SELECT * FROM users WHERE username = ? AND is_bot = 0 AND deleted = 0", (arg or "",))
    if cmd not in ("reset-password", "disable-2fa", "ban", "unban"):
        sys.exit(__doc__)
    if not user:
        sys.exit("Пользователь не найден")
    if cmd == "reset-password":
        password = secrets.token_urlsafe(12)
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (security.hash_password(password), user["id"]))
        print("Новый пароль:", password)
    elif cmd == "disable-2fa":
        db.execute("UPDATE users SET totp_secret = NULL, totp_pending = NULL WHERE id = ?", (user["id"],))
        db.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user["id"],))
    else:
        db.execute("UPDATE users SET banned = ? WHERE id = ?", (int(cmd == "ban"), user["id"]))
    if cmd != "unban":
        db.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user["id"],))
    print("Готово")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    main(sys.argv[1:])
