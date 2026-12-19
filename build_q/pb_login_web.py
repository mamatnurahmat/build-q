"""Halaman login web lokal untuk `bq auth login`.

bq menjalankan server kecil di 127.0.0.1 (port acak) lalu membuka browser ke halaman login
email/password akun `devops_users`. Form dikirim ke server lokal itu, yang meneruskannya ke
PocketBase (`auth-with-password`, HTTPS). Setelah berhasil: token disimpan, credential
(key/value collection `secrets`) diambil ke cache, browser menampilkan ringkasannya (nama key
saja, tanpa isi), lalu server berhenti.

Keamanan:
- listen hanya di 127.0.0.1, dan header Host wajib 127.0.0.1:<port> (anti DNS rebinding);
- token acak 256-bit di URL dan di form, plus cek Origin (situs lain tidak bisa mengirim form);
- tanpa JavaScript; CSP ketat, `no-store`, Referer hanya same-origin, tidak bisa di-iframe;
- password tidak disimpan maupun dicatat; isi credential tidak pernah ditampilkan.
"""
from __future__ import annotations

import hmac
import html
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TextIO

from .pb_api import AUTH_COLLECTION, PBAPIError

MAX_BODY = 8 * 1024
WIB = timezone(timedelta(hours=7), "WIB")

_HEADERS = (
    ("Cache-Control", "no-store"),
    ("Content-Security-Policy",
     ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
      "frame-ancestors 'none'; base-uri 'none'")),
    # Bukan `no-referrer`: dengan kebijakan itu browser mengirim `Origin: null` pada POST form,
    # sehingga cek Origin menolak login. `same-origin` tetap tidak membocorkan URL ke luar.
    ("Referrer-Policy", "same-origin"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
)

_CSS = """
:root{color-scheme:light dark;--brand:#3b5bdb;--bg:#f4f6fb;--card:#fff;--fg:#1c2333;
--muted:#5c667a;--line:#d9deea;--err:#c92a2a;--ok:#2b8a3e;--warn:#b35c00}
@media (prefers-color-scheme:dark){:root{--bg:#10131a;--card:#181c26;--fg:#e6e9f0;
--muted:#9aa3b5;--line:#2c3242;--err:#ff8787;--ok:#69db7c;--warn:#ffc078;--brand:#748ffc}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;
background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{width:100%;max-width:410px;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:28px}
h1{font-size:20px;margin:0 0 4px}
.sub{color:var(--muted);font-size:13px;margin:0 0 20px;overflow-wrap:anywhere}
label{display:block;font-weight:600;font-size:13px;margin:14px 0 6px}
input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;
background:transparent;color:inherit;font:inherit}
input:focus{outline:2px solid var(--brand);outline-offset:1px}
button{width:100%;margin-top:20px;padding:11px;border:0;border-radius:8px;background:var(--brand);
color:#fff;font:inherit;font-weight:600;cursor:pointer}
button.link{background:none;color:var(--brand);margin-top:10px;padding:6px;font-weight:500;font-size:13px}
.msg{border-radius:8px;padding:10px 12px;font-size:13px;margin:0 0 6px;border:1px solid}
.err{color:var(--err);border-color:var(--err)}
.info{color:var(--fg);border-color:var(--brand)}
.ok{color:var(--ok)}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:0;font-size:14px}
dt{color:var(--muted)}
dd{margin:0;overflow-wrap:anywhere}
ul{list-style:none;padding:0;margin:4px 0 0}
li{font-size:13px}
.miss{color:var(--warn)}
code{font:13px ui-monospace,SFMono-Regular,Menlo,monospace}
footer{margin-top:20px;color:var(--muted);font-size:12px}
"""


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def to_wib(iso_utc: str) -> str:
    """'2026-12-18T03:00:00Z' → '2026-12-18 10:00 WIB' (tetap string asal bila tidak terbaca)."""
    try:
        dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return iso_utc or "?"
    return dt.astimezone(WIB).strftime("%Y-%m-%d %H:%M WIB")


def _page(title: str, body: str) -> str:
    return (f'<!doctype html><html lang="id"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{_e(title)}</title><style>{_CSS}</style></head>"
            f"<body><main>{body}</main></body></html>")


class _Session:
    def __init__(self, base: str, email: str, attempts: int, timeout: int,
                 login: Callable[[str, str, str], dict], reset: Callable[[str, str], None],
                 after_login: Callable[[dict], dict]):
        self.base = base
        self.email = email
        self.attempts = attempts
        self.timeout = timeout
        self.login = login
        self.reset = reset
        self.after_login = after_login
        self.state = secrets.token_urlsafe(32)
        self.port = 0
        self.lock = threading.Lock()
        self.done = threading.Event()  # diset setelah halaman terakhir terkirim ke browser
        self.finished = False
        self.failures = 0
        self.auth: dict | None = None
        self.creds: dict | None = None
        self.error: PBAPIError | None = None

    def state_ok(self, value: str) -> bool:
        return hmac.compare_digest(value.encode(), self.state.encode())

    def hosts(self) -> tuple:
        return (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    # ── halaman ──────────────────────────────────────────────────────────
    def form_page(self, *, email: str = "", error: str = "", info: str = "") -> str:
        email = email or self.email
        msg = ""
        if error:
            msg = f'<p class="msg err" role="alert">{error}</p>'
        elif info:
            msg = f'<p class="msg info" role="status">{info}</p>'
        focus_email, focus_pw = ("", " autofocus") if email else (" autofocus", "")
        minutes = max(1, self.timeout // 60)
        return _page("Login bq · PocketBase devops", f"""
<h1>Login bq</h1>
<p class="sub">PocketBase devops · {_e(AUTH_COLLECTION)}<br>{_e(self.base)}</p>
{msg}
<form method="post" action="/login">
<input type="hidden" name="s" value="{_e(self.state)}">
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="username" required value="{_e(email)}"{focus_email}>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required{focus_pw}>
<button type="submit" name="action" value="login">Masuk</button>
<button class="link" type="submit" name="action" value="reset" formnovalidate>Lupa password? Kirim link reset ke email (butuh SMTP PocketBase)</button>
</form>
<footer>Halaman ini dilayani bq di komputer Anda (127.0.0.1) dan berakhir dalam {minutes} menit.
Password langsung diteruskan ke PocketBase lewat HTTPS dan tidak disimpan.</footer>""")

    def success_page(self) -> str:
        auth, creds = self.auth or {}, self.creds or {}
        rec = auth.get("record") or {}
        keys, missing = creds.get("keys") or [], set(creds.get("missing") or [])
        if creds.get("error"):
            cred_html = (f'<span class="miss">belum bisa diambil: {_e(creds["error"][:160])}</span><br>'
                         "bq akan mencoba lagi saat credential dibutuhkan.")
        else:
            items = "".join(
                f'<li class="miss">⚠️ <code>{_e(k)}</code> belum ada</li>' if k in missing
                else f"<li>✅ <code>{_e(k)}</code></li>"
                for k in creds.get("required") or [])
            cred_html = f"{len(keys)} key diambil" + (f"<ul>{items}</ul>" if items else "")
        return _page("Login berhasil · bq", f"""
<h1 class="ok">✅ Login berhasil</h1>
<p class="sub">{_e(self.base)}</p>
<dl>
<dt>Akun</dt><dd>{_e(rec.get("email") or rec.get("id") or "?")}</dd>
<dt>Role</dt><dd>{_e(rec.get("role") or "?")}</dd>
<dt>Berlaku s/d</dt><dd>{_e(to_wib(auth.get("expires_at") or ""))}</dd>
<dt>Credential</dt><dd>{cred_html}</dd>
</dl>
<footer>Silakan kembali ke terminal. Tab ini boleh ditutup.</footer>""")

    def stopped_page(self, reason: str) -> str:
        return _page("Login dihentikan · bq", f"""
<h1>Login dihentikan</h1>
<p class="msg err" role="alert">{reason}</p>
<footer>Jalankan <code>bq auth login</code> lagi di terminal untuk mencoba ulang.</footer>""")

    # ── aksi ─────────────────────────────────────────────────────────────
    def handle_login(self, email: str, password: str) -> str:
        if not email or not password:
            return self.form_page(email=email, error="Email dan password wajib diisi.")
        try:
            auth = self.login(self.base, email, password)
        except PBAPIError as e:
            if not str(e).startswith("HTTP 400"):
                return self.form_page(email=email, error=f"Gagal menghubungi PocketBase: {_e(e)}")
            self.failures += 1
            if self.failures >= self.attempts:
                self.error = PBAPIError(f"HTTP 400: email/password ditolak {self.attempts}x")
                self.finished = True
                return self.stopped_page(
                    f"Email/password ditolak {self.attempts}x. Akun lama dari SSO belum punya "
                    "password yang Anda ketahui: minta admin PocketBase menjalankan "
                    f"<code>bq auth user-passwd --email {_e(email)}</code>.")
            return self.form_page(email=email, error=(
                f"Email/password ditolak ({self.failures}/{self.attempts}). Akun lama dari SSO "
                "belum punya password: minta admin men-set lewat <code>bq auth user-passwd</code>."))
        self.auth = auth
        try:
            self.creds = self.after_login(auth)
        except Exception as e:  # noqa: BLE001 — login sudah berhasil, credential menyusul
            self.creds = {"keys": [], "required": [], "missing": [], "error": str(e)}
        self.finished = True
        return self.success_page()

    def handle_reset(self, email: str) -> str:
        if not email:
            return self.form_page(error="Isi email dulu, lalu klik kirim link reset.")
        try:
            self.reset(self.base, email)
        except PBAPIError as e:
            return self.form_page(email=email, error=f"Permintaan reset gagal: {_e(e)}")
        return self.form_page(email=email, info=(
            f"Bila <b>{_e(email)}</b> terdaftar dan SMTP PocketBase aktif, link reset password "
            "dikirim ke email itu. Per 2026-12 SMTP nonaktif: bila tidak ada email, minta admin "
            f"menjalankan <code>bq auth user-passwd --email {_e(email)}</code>."))


def _handler(sess: _Session):
    class Handler(BaseHTTPRequestHandler):
        server_version = "bq-login"
        sys_version = ""
        timeout = 15  # koneksi preconnect browser yang diam tidak menggantung thread

        def log_message(self, *args) -> None:  # jangan cetak request (berisi state)
            return

        def _send(self, code: int, body: str = "") -> None:
            data = body.encode("utf-8")
            self.send_response(code)
            for k, v in _HEADERS:
                self.send_header(k, v)
            if data:
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _plain(self, code: int, text: str) -> None:
            self._send(code, _page("bq login", f"<p>{_e(text)}</p>"))

        def _guard(self) -> urllib.parse.SplitResult | None:
            if self.headers.get("Host", "") not in sess.hosts():
                self._plain(421, "Host tidak dikenal.")
                return None
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/favicon.ico":
                self._send(204)
                return None
            if url.path != "/login":
                self._plain(404, "Tidak ditemukan.")
                return None
            return url

        def do_GET(self) -> None:
            url = self._guard()
            if url is None:
                return
            state = (urllib.parse.parse_qs(url.query).get("s") or [""])[0]
            if not sess.state_ok(state):
                return self._plain(403, "Tautan login tidak valid. Jalankan `bq auth login` lagi.")
            if sess.finished:
                return self._plain(410, "Sesi login ini sudah selesai. Tab ini boleh ditutup.")
            self._send(200, sess.form_page())

        def do_POST(self) -> None:
            if self._guard() is None:
                return
            origin = self.headers.get("Origin")
            if origin is not None and origin not in tuple(f"http://{h}" for h in sess.hosts()):
                return self._plain(403, f"Origin ditolak ({origin[:80]}). "
                                        "Jalankan `bq auth login` lagi.")
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= MAX_BODY:
                return self._plain(413, "Permintaan tidak valid.")
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))

            def field(name: str) -> str:
                return (form.get(name) or [""])[0]

            if not sess.state_ok(field("s")):
                return self._plain(403, "Tautan login tidak valid. Jalankan `bq auth login` lagi.")
            with sess.lock:  # satu percobaan sekaligus (mis. tombol diklik dua kali)
                if sess.finished:
                    return self._plain(410, "Sesi login ini sudah selesai. Tab ini boleh ditutup.")
                email = field("email").strip()
                if field("action") == "reset":
                    body = sess.handle_reset(email)
                else:
                    body = sess.handle_login(email, field("password"))
                try:
                    self._send(200, body)
                finally:
                    if sess.finished:  # terminal baru lanjut setelah browser menerima halaman ini
                        sess.done.set()

    return Handler


def _open_browser(url: str) -> bool:
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:  # noqa: BLE001 — tanpa browser: URL tetap dicetak
        return False


def run(base: str, *, login: Callable[[str, str, str], dict],
        reset: Callable[[str, str], None], after_login: Callable[[dict], dict],
        email: str = "", open_browser: bool = True, timeout: int = 300, attempts: int = 3,
        on_ready: Callable[[str], None] | None = None,
        out: TextIO | None = None) -> tuple:
    """Tampilkan halaman login di browser dan tunggu sampai login berhasil.

    Return (auth, creds). Raise PBAPIError bila waktu habis atau password ditolak `attempts`x;
    KeyboardInterrupt diteruskan (Ctrl+C di terminal membatalkan).
    """
    out = out or sys.stderr
    sess = _Session(base, email, attempts, timeout, login, reset, after_login)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(sess))
    sess.port = server.server_address[1]
    url = f"http://127.0.0.1:{sess.port}/login?s={sess.state}"
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                     daemon=True).start()
    try:
        print(f"🌐 Login web → {base} ({AUTH_COLLECTION})", file=out)
        if open_browser and _open_browser(url):
            print("   Browser dibuka. Bila halaman login tidak muncul, buka URL ini:", file=out)
        else:
            print("   Buka URL ini di browser (komputer yang sama):", file=out)
        print(f"   {url}", file=out)
        print(f"   Menunggu login, maks {max(1, timeout // 60)} menit (Ctrl+C untuk batal)…",
              file=out, flush=True)
        if on_ready:
            on_ready(url)
        deadline = time.monotonic() + timeout
        while not sess.done.wait(0.25):
            if time.monotonic() >= deadline:
                raise PBAPIError(f"timeout menunggu login web ({timeout}s)")
    finally:
        server.shutdown()
        server.server_close()
    if sess.error:
        raise sess.error
    return sess.auth, sess.creds
