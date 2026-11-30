# Security

**English** | [Русский](SECURITY.ru.md)

## Reporting a vulnerability

Please do not open a public issue. Use **Security → Report a vulnerability** on the repository page;
if that button is missing, open an issue without details and ask for a private contact.

## What is protected

| Area | Protection |
|---|---|
| Passwords | scrypt (32 MB), at least 8 characters, common passwords rejected, constant-time check |
| Login | rate limits per address, per address + login, and per login; a failed login does not reveal whether the account exists (registration does say if a name is taken) |
| Two-factor | TOTP (RFC 6238), each code works once, 8 one-time recovery codes |
| Sessions | HttpOnly + SameSite=Strict cookie (`__Host-` and Secure over HTTPS), only a hash is stored, list and remote termination, idle expiry, notification about every new login, security log |
| Passcode | enforced by the server, 5 wrong attempts end the session, auto-lock |
| Secret chats | end-to-end encryption in the browser, self-destruct timer, no forwarding, bound to one device on each side |
| Files | served only to people who have access; type detected by content; HTML and SVG are never displayed; photo metadata (location) is removed before upload |
| Deletion | messages and files are really erased (SQLite `secure_delete`), auto-delete timers, account deletion |
| Privacy | who sees online time and photo, who may message you and add you to groups; blocking; strangers are found only by the start of their @username (3+ letters, rate-limited) |
| Web | strict CSP without `unsafe-*`, CSRF protection, anti-clickjacking, no `innerHTML` |
| Server | refuses to serve the network without HTTPS, TLS 1.2+, limits on connections, request size and time, storage quota |

The automated tests in `tests/` check these rules against a real running server.

### Secret chat protocol

Each side generates a fresh ECDH P-256 key pair. The shared secret goes through HKDF-SHA-256 (salted with a hash
of the chat id and both public keys) into two AES-256-GCM keys, one per direction. The chat id, direction and
message number are authenticated, so forged, replayed, reordered-to-another-number or moved messages are rejected.
Private keys are non-extractable and are erased once the message keys are derived. Files are encrypted with their
own random key. To rule out interception, compare the 256-bit key shown in the chat info with the other person.

## Limits: please read

- **There has been no independent security audit.** Do not rely on this project where someone's life or freedom is at stake.
- **Ordinary chats and groups are not end-to-end encrypted**, just like cloud chats in Telegram. The server owner can read them.
- **Data at rest is not encrypted by the application.** Use an encrypted disk for `data/` and for backups.
- **The web page itself comes from the server.** A hacked or dishonest server could send modified code and get
  the messages from a secret chat. This affects every web messenger; only a separately installed app solves it.
- Secret chats have **no per-message ratchet**: whoever takes over an unlocked device can read the messages
  that still exist in that chat. Delete the chat or use the timer.
- The server sees metadata: who talks to whom, when, message sizes, IP addresses.
- **Plugins are fully trusted code.** Server plugins do not receive secret chats, but a plugin's browser script
  runs on the same page and could read them. Install only plugins you have reviewed.
- There is no password recovery by e-mail or SMS; the administrator resets passwords with `manage.py`.
- Nothing prevents screenshots, or the other person keeping a copy.
- A large distributed attack can still make the site unavailable; behind Caddy (`docker compose`) slow connections
  never reach the application. Rate limits live in memory and reset when the server restarts. Volumetric DDoS must be stopped in front of the server.

## Checklist for administrators

1. Run over HTTPS: `DOMAIN=chat.example.com docker compose up -d`, or set `TLS_CERT` and `TLS_KEY`.
2. Set `ALLOWED_HOSTS`. Set `TRUST_PROXY=1` **only** behind your own proxy that overwrites `X-Forwarded-For`.
3. If the messenger is not public, set `REGISTRATION=invite` with a long `INVITE_CODE`, or `closed`.
4. Keep `data/` on an encrypted disk; make backups with `python manage.py backup file.zip` and store them encrypted.
5. Remove plugins you do not need and keep Python up to date.
