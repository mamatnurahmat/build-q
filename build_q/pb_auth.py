"""`bq auth` — login ke PocketBase devops, simpan token ke ~/.build-q/auth.json.

Default: **halaman login web**. bq menjalankan server kecil di 127.0.0.1 (port acak), membuka
browser ke form email/password akun collection `devops_users`, dan meneruskan form itu ke
PocketBase (`auth-with-password`). Setelah berhasil, token disimpan dan key/value credential
yang diperlukan bq (collection `secrets`: GITHUB_TOKEN, DOCKERHUB_USER, DOCKERHUB_TOKEN, …)
langsung diambil ke cache ~/.build-q/.pb-cache.json. Detail halaman: `pb_login_web.py`.

Gate login: bila sesi kedaluwarsa saat menjalankan perintah `bq` di terminal interaktif,
halaman login yang sama dibuka lalu perintahnya dilanjutkan. Tanpa TTY (MCP stdio, pipe, CI)
gate tidak pernah menunggu login: perintah berhenti dengan pesan.

Mode terminal (`--cli`, atau otomatis di sesi SSH tempat browser lokal tidak menjangkau
127.0.0.1 mesin ini): prompt email & password (password tidak tampil, 3x percobaan).
Paksa mode lewat env `BQ_LOGIN_MODE=web|cli`.

Login dari env (tanpa prompt/browser): bila `PB_EMAIL` dan `PB_PASS` (alias `PB_PASSWORD`)
terisi, mis. `export` di ~/.zshrc, `bq auth login` memakainya langsung (method
`password-env`): collection `devops_users` dulu, lalu `_superusers` bila ditolak (pasangan
di ~/.zshrc umumnya superuser PB untuk pb-seed dkk.; sesi superuser = jalur legacy
PB_API_USER, melihat semua secret aktif). Batasi: `BQ_LOGIN_COLLECTION=devops_users`.
Gate login juga memakainya saat sesi habis, termasuk tanpa TTY (agent, MCP, pipe), lalu
perintah dilanjutkan; `bq auth refresh` login ulang dari env bila token lama
ditolak. Abaikan env: `bq auth login --no-env`, atau `BQ_LOGIN_ENV=0` untuk semua perintah.
Paksa env tanpa fallback interaktif: `bq auth login --env`.

Kondisi per 2026-12: SSO provider `oidc` "GitHub (Dex)" menunjuk ke Dex ArgoCD
hw-general, yang sudah dinonaktifkan (INC-2026-11-12-01, dibersihkan 2026-12-07 di
argocd#96). Karena itu SSO kini opsional (`--sso`). Alurnya sama dengan PocketBase JS
SDK `authWithOAuth2()` (all-in-one):

  0. Cek halaman authorize tiap provider dulu. Provider yang mati dilewati; bila semua
     mati, beralih ke login web alih-alih membuka halaman mati 5 menit.
  1. GET  /api/realtime                → event PB_CONNECT {clientId}
  2. POST /api/realtime                  subscribe topik `@oauth2`
  3. Browser → authURL + redirect_uri={PB}/api/oauth2-redirect, state=clientId
  4. PB mengirim {state, code} lewat realtime `@oauth2`
  5. POST /api/collections/devops_users/auth-with-oauth2 (code + PKCE verifier)

Token (umur 5 hari) dipakai `pb_api.get_token()` untuk semua request PB dan
di-refresh otomatis.

    bq auth login                                # env PB_EMAIL + PB_PASS bila terisi
    bq auth login --env | --no-env               # paksa env / abaikan env
    bq auth login [--email <e>] [--no-browser]   # halaman login web (default tanpa env)
    bq auth login --cli [--email <e>]            # prompt email & password di terminal
    bq auth login --sso [--provider <nama>] [--no-browser]
    bq auth reset-password [--email <e>]   # kirim link set/reset password ke email
    bq auth status
    bq auth refresh
    bq auth logout
    bq auth list                         # key credential yang boleh diakses (tanpa isi)
    bq auth get <KEY> [--scope S] [--env E] [--raw] > <lokasi>
"""
from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import json
import os
import re
import queue
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Optional

from . import pb_api
from .pb_api import AUTH_COLLECTION, PBAPIError

LOGIN_TIMEOUT = 300
PROBE_TIMEOUT = 10
NEW_USER_ROLE = "view"  # createRule devops_users mewajibkan role=view saat daftar via OAuth2


class SSOUnavailable(PBAPIError):
    """Tidak ada provider OAuth2 yang bisa dipakai, mis. Dex ArgoCD sudah dimatikan."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # 3xx → HTTPError, tidak diikuti
        return None


def _label(provider: dict) -> str:
    return provider.get("displayName") or provider.get("name") or "?"


def _auth_url(provider: dict, redirect_url: str, state: str) -> str:
    """authURL dari PocketBase (berakhiran `redirect_uri=`) + redirect_uri + state."""
    parts = urllib.parse.urlsplit(provider["authURL"] + urllib.parse.quote(redirect_url, safe=""))
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query["state"] = state
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _probe_auth_url(url: str) -> Optional[str]:
    """Cek halaman authorize provider tanpa mengikuti redirect.

    None bila sehat (2xx/3xx). Selain itu alasan singkat, mis. `HTTP 404`
    (Dex dimatikan) atau `HTTP 400` (redirect_uri tidak terdaftar).
    """
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"Accept": "text/html"})
    try:
        with opener.open(req, timeout=PROBE_TIMEOUT) as resp:
            code = resp.status
    except urllib.error.HTTPError as e:
        code = e.code
    except (urllib.error.URLError, OSError) as e:
        return f"tidak terjangkau ({getattr(e, 'reason', e)})"
    return None if code < 400 else f"HTTP {code}"


def _pick_provider(base: str, collection: str, wanted: str = "") -> dict:
    """Provider OAuth2 pertama yang halaman authorize-nya hidup (`oidc` dicoba lebih dulu)."""
    methods = pb_api._http_json("GET", f"{base}/api/collections/{collection}/auth-methods")
    providers = (methods.get("oauth2") or {}).get("providers") or []
    if wanted:
        providers = [p for p in providers if p.get("name") == wanted]
        if not providers:
            raise SSOUnavailable(f"provider OAuth2 '{wanted}' tidak ada di collection {collection}")
    if not providers:
        raise SSOUnavailable(f"collection {collection} tidak punya provider OAuth2")
    providers = sorted(providers, key=lambda p: p.get("name") != "oidc")
    redirect_url = f"{base}/api/oauth2-redirect"
    failed = []
    for p in providers:
        reason = _probe_auth_url(_auth_url(p, redirect_url, "probe"))
        if reason is None:
            return p
        failed.append(f"{_label(p)} → {reason}")
    raise SSOUnavailable("SSO tidak tersedia: " + "; ".join(failed))


def _realtime_reader(base: str, events: "queue.Queue", stop: threading.Event) -> None:
    """Baca SSE /api/realtime → queue (event, data). Berhenti bila `stop` diset."""
    req = urllib.request.Request(f"{base}/api/realtime", headers={"Accept": "text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=LOGIN_TIMEOUT + 30) as resp:
            event, data = "", []
            for raw in resp:
                if stop.is_set():
                    return
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if event or data:
                        events.put((event, "\n".join(data)))
                    event, data = "", []
                elif line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].strip())
    except Exception as e:  # noqa: BLE001 — diteruskan ke thread utama
        events.put(("__error__", str(e)))


def _wait_event(events: "queue.Queue", name: str, deadline: float) -> dict:
    while True:
        left = deadline - time.time()
        if left <= 0:
            raise PBAPIError(f"timeout menunggu {name} ({LOGIN_TIMEOUT}s)")
        try:
            event, data = events.get(timeout=left)
        except queue.Empty:
            continue
        if event == "__error__":
            raise PBAPIError(f"koneksi realtime terputus: {data}")
        if event == name:
            try:
                return json.loads(data or "{}")
            except ValueError as e:
                raise PBAPIError(f"payload {name} bukan JSON") from e


def login_sso(base: str, collection: str = AUTH_COLLECTION, *, open_browser: bool = True,
              provider_name: str = "") -> dict:
    provider = _pick_provider(base, collection, provider_name)  # SSOUnavailable sebelum menunggu
    events: "queue.Queue" = queue.Queue()
    stop = threading.Event()
    threading.Thread(target=_realtime_reader, args=(base, events, stop), daemon=True).start()
    deadline = time.time() + LOGIN_TIMEOUT
    try:
        client_id = _wait_event(events, "PB_CONNECT", deadline).get("clientId")
        if not client_id:
            raise PBAPIError("PB_CONNECT tanpa clientId")
        pb_api._http_json("POST", f"{base}/api/realtime",
                          body={"clientId": client_id, "subscriptions": ["@oauth2"]})

        redirect_url = f"{base}/api/oauth2-redirect"
        auth_url = _auth_url(provider, redirect_url, client_id)

        print(f"🔐 Login SSO {_label(provider)} → {base} ({collection})")
        print(f"   Buka URL berikut bila browser tidak terbuka otomatis:\n   {auth_url}")
        if open_browser:
            webbrowser.open(auth_url)

        msg = _wait_event(events, "@oauth2", deadline)
    finally:
        stop.set()

    if msg.get("error"):
        raise PBAPIError(f"OAuth2 ditolak: {msg['error']}")
    if msg.get("state") != client_id:
        raise PBAPIError("state OAuth2 tidak cocok — login dibatalkan")
    resp = pb_api._http_json(
        "POST", f"{base}/api/collections/{collection}/auth-with-oauth2",
        body={"provider": provider["name"], "code": msg.get("code"),
              "codeVerifier": provider.get("codeVerifier"), "redirectURL": redirect_url,
              "createData": {"role": NEW_USER_ROLE}},
    )
    if not resp.get("token"):
        raise PBAPIError("auth-with-oauth2 response missing 'token'")
    return pb_api.save_auth(base, resp["token"], resp.get("record") or {},
                            method=provider["name"], collection=collection)


def login_password(base: str, email: str, password: str, collection: str = AUTH_COLLECTION,
                   *, method: str = "password") -> dict:
    pb_api.require_secure_url(base)
    resp = pb_api._http_json("POST", f"{base}/api/collections/{collection}/auth-with-password",
                             body={"identity": email, "password": password})
    if not resp.get("token"):
        raise PBAPIError("auth response missing 'token'")
    return pb_api.save_auth(base, resp["token"], resp.get("record") or {},
                            method=method, collection=collection)


def request_password_reset(base: str, email: str, collection: str = AUTH_COLLECTION) -> None:
    """Minta PocketBase mengirim email reset password (juga untuk akun SSO yang belum punya password).

    Server selalu menjawab 204, terdaftar atau tidak, sehingga hasilnya tidak bisa dipakai menebak akun.
    """
    pb_api.require_secure_url(base)
    pb_api._http_json("POST", f"{base}/api/collections/{collection}/request-password-reset",
                      body={"email": email})


MAX_PASSWORD_ATTEMPTS = 3


def _last_email() -> str:
    """Email sesi terakhir (meski token sudah kedaluwarsa), untuk default prompt."""
    return str((pb_api.read_store().get("record") or {}).get("email") or "")


def _prompt(text: str) -> str:
    """Baca satu baris; prompt ke stderr agar stdout perintah (mis. `> file`) tetap bersih."""
    sys.stderr.write(text)
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.strip()


def _ask_email(given: Optional[str]) -> str:
    if given:
        return given
    default = _last_email()
    email = _prompt(f"Email{f' [{default}]' if default else ''}: ") or default
    if not email:
        raise PBAPIError("email kosong")
    return email


def prompt_password_login(base: str, email: str = "", *,
                          attempts: int = MAX_PASSWORD_ATTEMPTS) -> dict:
    """Login email/password akun devops_users lewat prompt (password tidak tampil).

    Password yang ditolak (HTTP 400) boleh diulang sampai `attempts` kali; error lain langsung naik.
    """
    print(f"🔐 Login email/password → {base} ({AUTH_COLLECTION})", file=sys.stderr)
    email = _ask_email(email)
    for i in range(1, attempts + 1):
        password = getpass.getpass("Password: ", stream=sys.stderr)
        if not password:
            raise PBAPIError("password kosong")
        try:
            return login_password(base, email, password)
        except PBAPIError as e:
            if not str(e).startswith("HTTP 400") or i == attempts:
                raise
            print(f"❌ Email/password ditolak ({i}/{attempts}), coba lagi.", file=sys.stderr)
    raise PBAPIError("login gagal")  # tidak tercapai (attempts >= 1)


def _password_hint() -> str:
    return ("   Email/password salah, atau akun dibuat lewat SSO dan belum punya password.\n"
            "   Set password lewat email: `bq auth reset-password`, atau minta admin PocketBase.")


# ── Login tanpa interaksi dari env: PB_EMAIL + PB_PASS (mis. export di ~/.zshrc) ──

#: Nama env yang dibaca, urut prioritas. PB_PASSWORD = alias PB_PASS.
ENV_EMAIL_KEYS = ("PB_EMAIL",)
ENV_PASS_KEYS = ("PB_PASS", "PB_PASSWORD")
ENV_LOGIN_METHOD = "password-env"
SUPERUSER_COLLECTION = "_superusers"
#: Collection yang dicoba berurutan. PB_EMAIL/PB_PASS di ~/.zshrc umumnya superuser PocketBase
#: (dipakai pb-seed, pb-webhook-batch, …), jadi `_superusers` jadi fallback bila akun bukan
#: devops_users. Batasi lewat env BQ_LOGIN_COLLECTION=devops_users|_superusers.
ENV_LOGIN_COLLECTIONS = (AUTH_COLLECTION, SUPERUSER_COLLECTION)
_ENV_OFF = ("0", "false", "no", "off")


def env_credentials() -> Optional[tuple]:
    """(email, password) dari env bila keduanya terisi; None bila kosong atau BQ_LOGIN_ENV=0.

    Password tidak di-strip (spasi bisa bagian dari password) dan tidak pernah dicetak.
    """
    if (os.getenv("BQ_LOGIN_ENV") or "").strip().lower() in _ENV_OFF:
        return None
    email = next((os.environ[k].strip() for k in ENV_EMAIL_KEYS if (os.environ.get(k) or "").strip()), "")
    password = next((os.environ[k] for k in ENV_PASS_KEYS if os.environ.get(k)), "")
    if not email or not password:
        return None
    return email, password


def _env_names() -> str:
    return f"{'/'.join(ENV_EMAIL_KEYS)} + {'/'.join(ENV_PASS_KEYS)}"


def _env_collections() -> tuple:
    wanted = (os.getenv("BQ_LOGIN_COLLECTION") or "").strip()
    if not wanted:
        return ENV_LOGIN_COLLECTIONS
    if wanted not in ENV_LOGIN_COLLECTIONS:
        raise PBAPIError(f"BQ_LOGIN_COLLECTION={wanted!r} tidak dikenal "
                         f"(pilih: {', '.join(ENV_LOGIN_COLLECTIONS)})")
    return (wanted,)


def login_env(base: str) -> tuple:
    """Login email/password dari env tanpa prompt/browser → (auth, creds).

    Mencoba `devops_users`, lalu `_superusers` bila ditolak (HTTP 400). Raise PBAPIError bila
    env belum di-set, ditolak di semua collection, atau error lain (jaringan, 5xx).
    """
    pair = env_credentials()
    if not pair:
        raise PBAPIError(f"env {_env_names()} belum di-set")
    rejected = None
    for col in _env_collections():
        try:
            auth = login_password(base, pair[0], pair[1], col, method=ENV_LOGIN_METHOD)
        except PBAPIError as e:
            if not str(e).startswith("HTTP 400"):
                raise
            rejected = e
            continue
        if col == SUPERUSER_COLLECTION and not (auth.get("record") or {}).get("role"):
            auth["record"] = {**(auth.get("record") or {}), "role": "superuser"}
            pb_api.write_auth(auth)
        return auth, pull_credentials(auth)
    raise rejected


def _env_hint(err: Exception) -> str:
    if str(err).startswith("HTTP 400"):
        return (f"   Email/password dari env ditolak. Periksa {_env_names()} (mis. di ~/.zshrc),\n"
                "   lalu buka terminal baru atau `source ~/.zshrc`.")
    return ""


# ── Setelah login: ambil key/value credential yang diperlukan bq ─────────

#: Key yang dipakai perintah inti bq (repo GitHub, push image Docker Hub).
REQUIRED_KEYS = ("GITHUB_TOKEN", "DOCKERHUB_USER", "DOCKERHUB_TOKEN")


def pull_credentials(auth: dict) -> dict:
    """Ambil key/value collection `secrets` dengan token baru, simpan ke cache .pb-cache.json.

    Ringkasan tanpa isi: {keys, required, missing, cached, error}. Tidak pernah raise: login
    tetap sah walau credential gagal diambil (perintah bq mencoba lagi saat butuh).
    """
    base = (auth.get("pb_url") or "").rstrip("/")
    summary = {"keys": [], "required": list(REQUIRED_KEYS), "missing": list(REQUIRED_KEYS),
               "cached": False, "error": ""}
    pb_api.clear_cache()  # cache identitas lama tidak boleh terpakai
    try:
        found = pb_api.fetch_secrets(base, auth["token"])
    except (PBAPIError, KeyError, ValueError) as e:
        summary["error"] = str(e)
        return summary
    summary["keys"] = sorted(found)
    summary["missing"] = [k for k in REQUIRED_KEYS if not found.get(k)]
    if base == pb_api._base_url():  # cache hanya untuk PocketBase yang dipakai perintah bq
        pb_api._write_cache(found)
        summary["cached"] = True
    return summary


def _print_credentials(creds: dict, stream=None) -> None:
    stream = stream or sys.stdout
    if creds.get("error"):
        print(f"⚠️  Credential belum bisa diambil: {creds['error'][:160]}", file=stream)
        print("   Perintah bq akan mencoba lagi saat credential dibutuhkan.", file=stream)
        return
    where = f" → {pb_api.CACHE_FILE}" if creds.get("cached") else " (tidak di-cache: bukan PB_API_URL)"
    print(f"🔑 Credential: {len(creds.get('keys') or [])} key diambil{where}", file=stream)
    missing = set(creds.get("missing") or [])
    marks = "  ".join(f"{k} {'⚠️ belum ada' if k in missing else '✅'}"
                      for k in creds.get("required") or [])
    if marks:
        print(f"   Wajib: {marks}", file=stream)
    if missing:
        print("   Key yang belum ada: minta admin PocketBase menambahkannya di collection `secrets`.",
              file=stream)


def _remote_session() -> bool:
    """Sesi SSH: browser di laptop tidak menjangkau 127.0.0.1 mesin ini."""
    return bool(os.getenv("SSH_CONNECTION") or os.getenv("SSH_TTY"))


def login_mode(cli: bool = False, web: bool = False) -> str:
    """'web' (default) atau 'cli'. Flag menang atas env BQ_LOGIN_MODE, env menang atas deteksi SSH."""
    if cli:
        return "cli"
    if web:
        return "web"
    env = (os.getenv("BQ_LOGIN_MODE") or "").strip().lower()
    if env in ("web", "cli"):
        return env
    return "cli" if _remote_session() else "web"


def login_web(base: str, email: str = "", *, open_browser: bool = True) -> tuple:
    """Halaman login web lokal → (auth, creds). Lihat `pb_login_web`."""
    from . import pb_login_web

    pb_api.require_secure_url(base)
    return pb_login_web.run(base, email=email or _last_email(), open_browser=open_browser,
                            timeout=LOGIN_TIMEOUT, attempts=MAX_PASSWORD_ATTEMPTS,
                            login=login_password, reset=request_password_reset,
                            after_login=pull_credentials)


def interactive_login(base: str, email: str = "", *, mode: str = "web",
                      open_browser: bool = True) -> tuple:
    """Login sesuai mode → (auth, creds). Mode cli butuh TTY (dicek pemanggil)."""
    if mode == "cli":
        auth = prompt_password_login(base, email)
        return auth, pull_credentials(auth)
    return login_web(base, email, open_browser=open_browser)


def verify(auth: dict) -> dict:
    """Validasi token ke server (read-only): GET record milik user sendiri."""
    col = auth.get("collection") or AUTH_COLLECTION
    rid = (auth.get("record") or {}).get("id", "")
    return pb_api._http_json("GET", f"{auth['pb_url']}/api/collections/{col}/records/{rid}",
                             headers={"Authorization": f"Bearer {auth['token']}"})


_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")


def list_secrets(base: str, token: str, fields: str = "key,scope,env,type,owner,tags,description") -> list:
    """Credential yang boleh dibaca user ini (aturan server), langsung dari server."""
    resp = pb_api._http_json(
        "GET", f"{base}/api/collections/secrets/records?perPage=500&sort=key&fields={fields}",
        headers={"Authorization": f"Bearer {token}"})
    return resp.get("items") or []


def get_secret(base: str, token: str, key: str, scope: str = "", env: str = "") -> dict:
    """Satu record credential berdasarkan key (+ scope/env bila ambigu)."""
    if not _KEY_RE.match(key) or any(v and not _KEY_RE.match(v) for v in (scope, env)):
        raise PBAPIError(f"key/scope/env tidak valid: {key!r}")
    flt = f"key='{key}'" + (f" && scope='{scope}'" if scope else "") + (f" && env='{env}'" if env else "")
    resp = pb_api._http_json(
        "GET", f"{base}/api/collections/secrets/records?perPage=50&filter={urllib.parse.quote(flt)}",
        headers={"Authorization": f"Bearer {token}"})
    items = resp.get("items") or []
    if not items:
        raise PBAPIError(f"credential {key} tidak ditemukan (atau bukan milik Anda)")
    if len(items) > 1:
        opts = ", ".join(f"--scope {i.get('scope')} --env {i.get('env')}" for i in items)
        raise PBAPIError(f"{key} ada {len(items)} record — pilih salah satu: {opts}")
    return items[0]


def secret_bytes(record: dict, *, raw: bool = False) -> bytes:
    """Isi credential. Key berakhiran _B64 / tag `base64` di-decode kecuali `raw`."""
    value = str(record.get("value") or "")
    tags = record.get("tags") or []
    if not raw and (record.get("key", "").upper().endswith("_B64") or "base64" in tags):
        try:
            return base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as e:
            raise PBAPIError(f"{record.get('key')}: value bukan base64 valid (pakai --raw)") from e
    return value.encode("utf-8")


# ── Gate login: setiap perintah bq wajib login & token harus valid ───────

LOGIN_VERIFY_TTL = 3600  # verifikasi ke server di-cache 1 jam
_EXEMPT_FLAGS = {"-h", "--help", "--version", "--doctor"}


def requires_login(argv: list) -> bool:
    """Perlu login? Tidak untuk --help/--version/--doctor (--doctor melaporkan statusnya).

    Mode lokal (BUILD_Q_DISABLE_PB_API=true di ~/.build-q/.env): kredensial di-hardcode di .env,
    tidak bergantung PocketBase, sehingga gate login dilewati.
    """
    from .config import ENV_FILE, _load_dotenv
    _load_dotenv(ENV_FILE)  # gate berjalan sebelum config dimuat; isi hanya key yang belum ada
    if pb_api.is_disabled_by_env():
        return False
    return not any(a in _EXEMPT_FLAGS for a in argv)


def check_login() -> tuple[bool, str]:
    """Status login bq: (ok, pesan). Memperpanjang token bila perlu, dan memverifikasi ke server.

    - Tidak ada token / kedaluwarsa / ditolak server → ok=False.
    - Server tidak bisa dijangkau → ok=True dengan catatan (token lokal masih berlaku).
    """
    auth = pb_api.read_auth()
    if not auth:
        return False, "belum login — jalankan `bq auth login`"
    if (auth.get("exp") or 0) <= time.time():
        return False, "sesi kedaluwarsa — jalankan `bq auth login`"
    try:
        token = pb_api.user_token(auth.get("pb_url"))
    except pb_api.PBAPIError:
        token = auth.get("token")
    if not token:
        return False, "token ditolak server / tidak valid — jalankan `bq auth login`"
    auth = pb_api.read_auth() or auth  # mungkin sudah di-refresh
    if time.time() - auth.get("verified_at", 0) < LOGIN_VERIFY_TTL:
        return True, _describe(auth)
    try:
        verify(auth)
    except pb_api.PBAPIError as e:
        msg = str(e)
        if msg.startswith(("HTTP 401", "HTTP 403", "HTTP 404")):
            return False, "token ditolak server — jalankan `bq auth login`"
        return True, f"server tidak terjangkau ({msg[:80]}); memakai sesi lokal — {_describe(auth)}"
    auth["verified_at"] = int(time.time())
    pb_api.write_auth(auth)
    return True, _describe(auth)


def _gate_env_login() -> bool:
    """Gate: coba login dari env PB_EMAIL/PB_PASS (tanpa TTY pun). True bila berhasil."""
    if not env_credentials():
        return False
    try:
        auth, creds = login_env(pb_api._base_url())
    except PBAPIError as e:
        print(f"⚠️  Login otomatis dari env gagal: {e}", file=sys.stderr)
        hint = _env_hint(e)
        if hint:
            print(hint, file=sys.stderr)
        return False
    print(f"🔐 Login otomatis dari env ({_env_names()}): {_describe(auth)}", file=sys.stderr)
    _print_credentials(creds, sys.stderr)
    return True


def require_login() -> None:
    """Gate CLI: bila belum login / token tidak valid, login otomatis dari env PB_EMAIL/PB_PASS
    bila ada (juga tanpa TTY), selain itu buka halaman login web (atau prompt di terminal pada
    mode cli) lalu lanjutkan perintah. Tanpa TTY (MCP, pipe, CI) dan tanpa env → hentikan."""
    ok, msg = check_login()
    if not ok:
        if _gate_env_login():
            return
        if not sys.stdin.isatty():
            print(f"🔒 bq membutuhkan login: {msg}", file=sys.stderr)
            sys.exit(1)
        print(f"🔒 bq membutuhkan login: {msg.split(' — ')[0]}", file=sys.stderr)
        try:
            auth, creds = interactive_login(pb_api._base_url(), mode=login_mode())
        except PBAPIError as e:
            print(f"❌ {e}", file=sys.stderr)
            if str(e).startswith("HTTP 400"):
                print(_password_hint(), file=sys.stderr)
            sys.exit(1)
        except (KeyboardInterrupt, EOFError):
            print("\n⏹️  Login dibatalkan.", file=sys.stderr)
            sys.exit(130)
        print(f"✅ Login berhasil: {_describe(auth)}", file=sys.stderr)
        _print_credentials(creds, sys.stderr)
        return
    if msg.startswith("server tidak terjangkau"):
        print(f"⚠️  {msg}", file=sys.stderr)


def _describe(auth: dict) -> str:
    rec = auth.get("record") or {}
    from .pb_login_web import to_wib

    return (f"{rec.get('email') or rec.get('id')} (role={rec.get('role') or '?'}) "
            f"via {auth.get('method')} — berlaku s/d {to_wib(auth.get('expires_at') or '')}")


def cli_main(argv: Optional[list] = None) -> int:
    from .config import ENV_FILE, _load_dotenv

    parser = argparse.ArgumentParser(prog="bq auth", description="Login PocketBase devops")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_login = sub.add_parser("login", help="Login lewat halaman web lokal, simpan token & ambil credential")
    p_login.add_argument("--email", help="Email akun devops_users (default: email sesi terakhir)")
    mode = p_login.add_mutually_exclusive_group()
    mode.add_argument("--cli", action="store_true",
                      help="Prompt email & password di terminal, tanpa browser")
    mode.add_argument("--password", dest="cli", action="store_true",
                      help=argparse.SUPPRESS)  # alias lama untuk prompt terminal
    mode.add_argument("--web", action="store_true",
                      help="Paksa halaman login web walau sesi SSH / BQ_LOGIN_MODE=cli")
    env_mode = p_login.add_mutually_exclusive_group()
    env_mode.add_argument("--env", dest="use_env", action="store_true",
                          help="Pakai email/password dari env PB_EMAIL + PB_PASS tanpa fallback "
                               "(default bila keduanya terisi)")
    env_mode.add_argument("--no-env", action="store_true",
                          help="Abaikan env PB_EMAIL/PB_PASS, login interaktif")
    p_login.add_argument("--sso", action="store_true",
                         help="Login SSO via browser (provider OAuth2 PocketBase yang hidup)")
    p_login.add_argument("--provider", default="",
                         help="Dengan --sso: nama provider OAuth2 (default: yang pertama hidup)")
    p_login.add_argument("--no-browser", action="store_true",
                         help="Jangan buka browser otomatis; URL login dicetak saja")
    p_login.add_argument("--url", help="PocketBase URL (default PB_API_URL)")
    p_reset = sub.add_parser("reset-password",
                             help="Kirim link set/reset password akun devops_users ke email")
    p_reset.add_argument("--email", help="Email akun (default: prompt)")
    p_reset.add_argument("--url", help="PocketBase URL (default PB_API_URL)")
    sub.add_parser("status", help="Tampilkan & validasi token tersimpan")
    sub.add_parser("refresh", help="Perpanjang token (auth-refresh)")
    sub.add_parser("logout", help="Hapus token & cache secrets")
    sub.add_parser("list", help="Daftar credential yang boleh diakses (tanpa isi)")
    p_get = sub.add_parser("get", help="Tulis isi credential ke stdout, mis. `bq auth get KEY > lokasi`")
    p_get.add_argument("key", help="Nama key credential")
    p_get.add_argument("--scope", default="", help="Pilih scope bila key ada di beberapa scope")
    p_get.add_argument("--env", default="", help="Pilih env bila key ada di beberapa env")
    p_get.add_argument("--raw", action="store_true", help="Jangan decode base64 (key _B64 / tag base64)")
    args = parser.parse_args(argv)

    if ENV_FILE.exists():
        _load_dotenv(ENV_FILE)  # hanya PB_API_URL dkk — tanpa hydrate secrets

    try:
        if args.cmd == "reset-password":
            base = (args.url or pb_api._base_url()).rstrip("/")
            email = _ask_email(args.email)
            request_password_reset(base, email)
            print(f"📧 Permintaan reset dikirim untuk {email}. Bila akun terdaftar dan SMTP PocketBase aktif,")
            print("   link set password masuk ke email itu. Setelah itu: `bq auth login`.")
            return 0

        if args.cmd == "login":
            base = (args.url or pb_api._base_url()).rstrip("/")
            mode = login_mode(cli=args.cli, web=args.web)
            auth = creds = None
            # Env PB_EMAIL/PB_PASS dipakai otomatis kecuali user memilih cara lain secara eksplisit.
            explicit = args.no_env or args.cli or args.web or args.sso or args.provider or args.email
            if args.use_env or (not explicit and env_credentials()):
                try:
                    auth, creds = login_env(base)
                    print(f"🔐 Login memakai env {_env_names()}", file=sys.stderr)
                except PBAPIError as e:
                    print(f"❌ Login dari env gagal: {e}", file=sys.stderr)
                    hint = _env_hint(e)
                    if hint:
                        print(hint, file=sys.stderr)
                    if args.use_env or not sys.stdin.isatty():
                        return 1
                    print("   → Beralih ke login interaktif.", file=sys.stderr)
                    auth = creds = None
            if auth is None and (args.sso or args.provider):
                try:
                    auth = login_sso(base, open_browser=not args.no_browser,
                                     provider_name=args.provider)
                except SSOUnavailable as e:
                    print(f"⚠️  {e}", file=sys.stderr)
                    if mode == "cli" and not sys.stdin.isatty():
                        print("   Login: `bq auth login`", file=sys.stderr)
                        return 1
                    print(f"   → Beralih ke login {'email/password' if mode == 'cli' else 'web'}.",
                          file=sys.stderr)
            if auth is None:
                if mode == "cli" and not sys.stdin.isatty():
                    print("❌ Login email/password butuh terminal interaktif: jalankan `bq auth login` "
                          "langsung di terminal, atau tanpa --cli untuk halaman login web.",
                          file=sys.stderr)
                    return 1
                if mode == "cli" and _remote_session() and not args.cli:
                    print("ℹ️  Sesi SSH terdeteksi → prompt terminal (pakai --web untuk halaman login).",
                          file=sys.stderr)
                try:
                    auth, creds = interactive_login(base, args.email or "", mode=mode,
                                                    open_browser=not args.no_browser)
                except PBAPIError as e:
                    if str(e).startswith("HTTP 400"):
                        print(f"❌ {e}", file=sys.stderr)
                        print(_password_hint(), file=sys.stderr)
                        return 1
                    raise
                except EOFError:
                    print("\n⏹️  Dibatalkan.", file=sys.stderr)
                    return 130
            if creds is None:
                creds = pull_credentials(auth)
            print(f"✅ Login berhasil: {_describe(auth)}")
            print(f"   Token disimpan di {pb_api.AUTH_FILE} (perm 600)")
            _print_credentials(creds)
            return 0

        if args.cmd == "logout":
            removed = pb_api.clear_auth()
            pb_api.clear_cache()
            print("🧹 Token & cache PB dihapus." if removed else "ℹ️  Belum ada token tersimpan.")
            return 0

        auth = pb_api.read_auth()
        if not auth:
            print("❌ Belum login — jalankan `bq auth login`", file=sys.stderr)
            return 1
        if args.cmd in ("list", "get"):
            token = pb_api.get_token(auth["pb_url"])
            if args.cmd == "list":
                items = list_secrets(auth["pb_url"], token)
                for i in items:
                    print(f"{i.get('key'):32} scope={i.get('scope'):9} env={i.get('env') or '-':10} "
                          f"type={i.get('type'):14} owner={i.get('owner') or '-'}")
                print(f"({len(items)} credential)", file=sys.stderr)
                return 0
            data = secret_bytes(get_secret(auth["pb_url"], token, args.key, args.scope, args.env),
                                raw=args.raw)
            if sys.stdout.isatty():
                print(f"⚠️  Isi {args.key} tampil di layar — arahkan ke file: "
                      f"bq auth get {args.key} > <lokasi>", file=sys.stderr)
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            return 0

        if args.cmd == "refresh":
            try:
                auth = pb_api.refresh_auth(auth)
            except PBAPIError as e:
                # Token lama sudah mati: login ulang dari env bila tersedia.
                if not (str(e).startswith(("HTTP 401", "HTTP 403")) and env_credentials()):
                    raise
                auth, creds = login_env(auth.get("pb_url") or pb_api._base_url())
                print(f"✅ Token lama ditolak → login ulang dari env {_env_names()}: {_describe(auth)}")
                _print_credentials(creds)
                return 0
            print(f"✅ Token diperpanjang: {_describe(auth)}")
            return 0

        # status
        print(f"   URL   : {auth.get('pb_url')} ({auth.get('collection')})")
        print(f"   User  : {_describe(auth)}")
        if (auth.get("exp") or 0) <= time.time():
            print("❌ Token kedaluwarsa — jalankan `bq auth login`", file=sys.stderr)
            return 1
        rec = verify(auth)
        role = rec.get("role") or (auth.get("record") or {}).get("role")
        print(f"✅ Token valid (server): {rec.get('email')} role={role}")
        return 0
    except PBAPIError as e:
        print(f"❌ {e}", file=sys.stderr)
        if str(e).startswith(("HTTP 401", "HTTP 403")):
            print("   Token ditolak server — jalankan `bq auth login`", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n⏹️  Dibatalkan.", file=sys.stderr)
        return 130
