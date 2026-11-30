"""Запуск мессенджера:  py server.py   (потом открыть http://localhost:8000)

Переменные окружения:
  HOST, PORT         адрес и порт (127.0.0.1:8000 — доступ только с этого компьютера)
  TLS_CERT, TLS_KEY  сертификат и ключ: сервер сам работает по HTTPS
  TRUST_PROXY=1      сервер стоит за своим прокси (Caddy, nginx), который добавляет X-Forwarded-*
  ALLOWED_HOSTS      разрешённые имена сайта через запятую
  DATA_DIR           папка для базы и загруженных файлов (./data)
  REGISTRATION       open | invite (нужен INVITE_CODE) | closed
  MAX_UPLOAD_MB, USER_QUOTA_MB, SESSION_DAYS, REGISTER_PER_HOUR, DEFAULT_LANG
  ALLOW_INSECURE=1   разрешить доступ по сети без HTTPS (пароли пойдут открытым текстом!)
"""
import ipaddress
import os
import sys

from core.http import create_server


def is_loopback(host):
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    env = os.environ.get
    host, port = env("HOST", "127.0.0.1"), int(env("PORT", "8000"))
    cert, key = env("TLS_CERT"), env("TLS_KEY")
    if not is_loopback(host) and not cert and env("TRUST_PROXY") != "1" and env("ALLOW_INSECURE") != "1":
        sys.exit("Отказ: доступ по сети без HTTPS. Задайте TLS_CERT и TLS_KEY, поставьте прокси (docker compose up)\n"
                 "или, если понимаете риск, ALLOW_INSECURE=1. / Refusing to serve the network without HTTPS.")
    os.umask(0o077)     # файлы базы и вложений доступны только этому пользователю системы
    data_dir = env("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))

    app, server = create_server(host, port, data_dir, cert, key)
    print(f"Мессенджер запущен: {'https' if cert else 'http'}://localhost:{port}  (Ctrl+C — остановить)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлен")
    finally:
        app.stop()
