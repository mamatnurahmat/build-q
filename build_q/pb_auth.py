"""`bq auth` — login PocketBase devops (email/password), simpan token ke ~/.build-q/auth.json.

Kondisi PocketBase per 2026-12 (dicek 2026-12-19):
- Login hanya **email/password** (basic auth `auth-with-password`). SSO OAuth2 "GitHub (Dex)"
  sudah mati (Dex ArgoCD hw-general dinonaktifkan, INC-2026-11-12-01 / argocd#96) dan jalur
  SSO dihapus dari bq (v0.2.10). `--sso` / `--provider` kini menolak dengan pesan.
- Akun `devops_users` lama yang dibuat lewat SSO belum punya password yang diketahui user.
  SMTP PocketBase nonaktif, jadi `reset-password` tidak mengirim email: admin (superuser)
  men-set password lewat `bq auth user-passwd --email <e>`. Pendaftaran mandiri juga tertutup
  (createRule hanya OAuth2), user baru dibuat admin: `bq auth user-add --email <e>`.

Urutan login `bq auth login`:
  1. Env `PB_EMAIL` + `PB_PASS` (alias `PB_PASSWORD`), mis. `export` di ~/.zshrc (method
     `password-env`): collection `devops_users` dulu, lalu `_superusers` bila ditolak (pasangan
     di ~/.zshrc umumnya superuser PB untuk pb-seed dkk.; sesi superuser melihat semua secret).
     Batasi: `BQ_LOGIN_COLLECTION=devops_users`. Abaikan: `--no-env` / `BQ_LOGIN_ENV=0`.
  2. Halaman login web lokal (default): server kecil di 127.0.0.1 (port acak) membuka form
     email/password yang diteruskan ke PocketBase. Detail: `pb_login_web.py`.
  3. `--cli` (otomatis di sesi SSH): prompt email & password di terminal (3x percobaan).
     Paksa lewat env `BQ_LOGIN_MODE=web|cli`.
Setelah login, key/value credential (collection `secrets`: GITHUB_TOKEN, DOCKERHUB_USER,
DOCKERHUB_TOKEN, …) diambil ke cache ~/.build-q/.pb-cache.json.

Gate login: bila sesi habis saat menjalankan perintah `bq`, env PB_EMAIL/PB_PASS dipakai lebih
dulu (juga tanpa TTY: agent, MCP, pipe). Tanpa env, terminal interaktif membuka halaman login;
tanpa TTY perintah berhenti dengan pesan. Token (umur 5 hari) di-refresh otomatis;
`bq auth refresh` login ulang dari env bila token lama ditolak.

    bq auth login                                # env PB_EMAIL + PB_PASS bila terisi
    bq auth login --env | --no-env               # paksa env / abaikan env
    bq auth login [--email <e>] [--no-browser]   # halaman login web (default tanpa env)
    bq auth login --cli [--email <e>]            # prompt email & password di terminal
    bq auth status | refresh | logout
    bq auth list                                 # key credential yang boleh diakses (tanpa isi)
    bq auth get <KEY> [--scope S] [--env E] [--raw] > <lokasi>
    bq auth passwd [--email <e>] [--stdin]       # ganti password sendiri (mis. password sementara)
    bq auth reset-password [--email <e>]         # hanya berguna bila SMTP PocketBase aktif

  Admin (butuh sesi superuser: login env superuser, atau env PB_EMAIL/PB_PASS superuser):
    bq auth users                                # daftar devops_users (+ tanda akun lama SSO)
    bq auth user-add --email <e> [--name N] [--role view] [--password-stdin]
    bq auth user-passwd --email <e> [--password-stdin]
"""
from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from . import pb_api
from .pb_api import AUTH_COLLECTION, PBAPIError

LOGIN_TIMEOUT = 300
USER_ROLES = ("view", "admin", "incident_support", "incident_owner")  # select `role` devops_users
SSO_REMOVED_MSG = ("SSO PocketBase sudah dihapus dari bq (Dex nonaktif). Login pakai email/password: "
                   "`bq auth login` (env PB_EMAIL/PB_PASS, halaman web, atau --cli).")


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
    """Minta PocketBase mengirim email reset password.

    Server selalu menjawab 204, terdaftar atau tidak, sehingga hasilnya tidak bisa dipakai menebak akun.
    Email hanya terkirim bila SMTP PocketBase aktif (per 2026-12 nonaktif → pakai `bq auth user-passwd`).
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
    return ("   Email/password salah, atau akun lama dari SSO yang belum punya password.\n"
            "   Minta admin PocketBase men-set password: `bq auth user-passwd --email <email>`.")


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


# ── Admin (superuser): kelola akun devops_users tanpa SSO & tanpa SMTP ─────────────

_EMAIL_RE = re.compile(r"^[^\s\"'\\@]+@[^\s\"'\\@]+$")
MIN_PASSWORD = 8  # minimum default auth collection PocketBase


def _superuser_token(base: str) -> str:
    """Token superuser tanpa mengubah sesi tersimpan: sesi `_superusers` aktif, lalu env PB_EMAIL/PB_PASS."""
    auth = pb_api.read_auth()
    if (auth and auth.get("collection") == SUPERUSER_COLLECTION
            and (auth.get("pb_url") or "").rstrip("/") == base
            and (auth.get("exp") or 0) > time.time()):
        return auth["token"]
    cred = env_credentials()
    if cred:
        pb_api.require_secure_url(base)
        try:
            resp = pb_api._http_json(
                "POST", f"{base}/api/collections/{SUPERUSER_COLLECTION}/auth-with-password",
                body={"identity": cred[0], "password": cred[1]})
        except PBAPIError as e:
            if not str(e).startswith("HTTP 400"):
                raise
        else:
            if resp.get("token"):
                return resp["token"]
    raise PBAPIError("perintah admin butuh akun superuser PocketBase: isi env PB_EMAIL/PB_PASS akun "
                     "_superusers, atau minta admin PocketBase")


def _check_email(email: str) -> str:
    email = (email or "").strip()
    if not _EMAIL_RE.match(email):
        raise PBAPIError(f"email tidak valid: {email!r}")
    return email


def _admin_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def find_user(base: str, token: str, email: str) -> dict:
    flt = urllib.parse.quote(f'email="{_check_email(email)}"', safe="")
    resp = pb_api._http_json(
        "GET", f"{base}/api/collections/{AUTH_COLLECTION}/records?perPage=1&skipTotal=1&filter={flt}",
        headers=_admin_headers(token))
    items = resp.get("items") or []
    if not items:
        raise PBAPIError(f"user {email} tidak ada di {AUTH_COLLECTION} (buat: `bq auth user-add --email {email}`)")
    return items[0]


def list_users(base: str, token: str) -> list:
    """User devops_users + `sso_legacy` (punya tautan OAuth2 lama → belum tentu punya password)."""
    users = pb_api._http_json(
        "GET", f"{base}/api/collections/{AUTH_COLLECTION}/records?perPage=500&skipTotal=1&sort=email"
               "&fields=id,email,full_name,role,verified", headers=_admin_headers(token)).get("items") or []
    try:
        links = pb_api._http_json(
            "GET", f"{base}/api/collections/_externalAuths/records?perPage=500&skipTotal=1"
                   "&fields=recordRef,provider", headers=_admin_headers(token)).get("items") or []
    except PBAPIError:
        links = []
    linked = {}
    for x in links:
        linked.setdefault(x.get("recordRef"), []).append(x.get("provider") or "?")
    for u in users:
        u["sso_legacy"] = ",".join(linked.get(u.get("id"), []))
    return users


def _new_password(from_stdin: bool) -> tuple:
    """(password, generated). Dari stdin (satu baris) atau acak bila tidak diberi."""
    if from_stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
        if len(pw) < MIN_PASSWORD:
            raise PBAPIError(f"password dari stdin minimal {MIN_PASSWORD} karakter")
        return pw, False
    import secrets as _secrets
    return _secrets.token_urlsafe(15), True


def add_user(base: str, token: str, email: str, password: str, *, name: str = "",
             role: str = "view") -> dict:
    if role not in USER_ROLES:
        raise PBAPIError(f"role tidak dikenal: {role} (pilih: {', '.join(USER_ROLES)})")
    body = {"email": _check_email(email), "password": password, "passwordConfirm": password,
            "role": role, "verified": True, "emailVisibility": False}
    if name:
        body["full_name"] = name
    return pb_api._http_json("POST", f"{base}/api/collections/{AUTH_COLLECTION}/records",
                             body=body, headers=_admin_headers(token))


def set_password(base: str, token: str, user_id: str, password: str) -> dict:
    """Ganti password (PocketBase sekaligus membatalkan token lama user itu)."""
    return pb_api._http_json("PATCH", f"{base}/api/collections/{AUTH_COLLECTION}/records/{user_id}",
                             body={"password": password, "passwordConfirm": password},
                             headers=_admin_headers(token))


def _print_new_password(email: str, password: str, generated: bool) -> None:
    if not generated:
        print(f"   Password untuk {email} di-set dari stdin.", file=sys.stderr)
        return
    print(f"🔑 Password sementara {email} (tampil sekali; serahkan lewat jalur aman). User login "
          f"`bq auth login`, lalu ganti sendiri: `bq auth passwd`:", file=sys.stderr)
    print(password)


def _role(auth: dict, server_rec: Optional[dict] = None) -> str:
    """Role untuk tampilan: record server → record tersimpan → `superuser` (record _superusers tanpa role)."""
    role = (server_rec or {}).get("role") or (auth.get("record") or {}).get("role")
    if not role and auth.get("collection") == SUPERUSER_COLLECTION:
        return "superuser"
    return role or "?"


# ── Ganti password sendiri (akun devops_users) ─────────────────────────────────

def change_password(base: str, email: str, old: str, new: str) -> dict:
    """Ganti password akun devops_users sendiri → sesi baru tersimpan.

    PocketBase membatalkan semua token lama akun itu saat password berubah, jadi bq langsung
    login ulang dengan password baru. Password lama diverifikasi lewat auth-with-password.
    """
    pb_api.require_secure_url(base)
    if len(new) < MIN_PASSWORD:
        raise PBAPIError(f"password baru minimal {MIN_PASSWORD} karakter")
    if new == old:
        raise PBAPIError("password baru sama dengan password lama")
    try:
        resp = pb_api._http_json("POST", f"{base}/api/collections/{AUTH_COLLECTION}/auth-with-password",
                                 body={"identity": email, "password": old})
    except PBAPIError as e:
        if str(e).startswith("HTTP 400"):
            raise PBAPIError(f"HTTP 400: email/password lama ditolak untuk {email}") from e
        raise
    rid = (resp.get("record") or {}).get("id")
    if not resp.get("token") or not rid:
        raise PBAPIError("auth response missing 'token'")
    pb_api._http_json("PATCH", f"{base}/api/collections/{AUTH_COLLECTION}/records/{rid}",
                      body={"oldPassword": old, "password": new, "passwordConfirm": new},
                      headers={"Authorization": f"Bearer {resp['token']}"})
    return login_password(base, email, new)


def _passwd_email(given: Optional[str], use_stdin: bool) -> str:
    """Email untuk `passwd`: --email → email sesi terakhir devops_users → prompt (bukan mode --stdin)."""
    if given:
        return _check_email(given)
    store = pb_api.read_store()
    last = "" if store.get("collection") == SUPERUSER_COLLECTION else _last_email()
    if use_stdin:
        if not last:
            raise PBAPIError("--email wajib dengan --stdin (belum ada sesi devops_users)")
        return last
    return _check_email(_prompt(f"Email{f' [{last}]' if last else ''}: ") or last)


def _read_passwords(use_stdin: bool) -> tuple:
    """(lama, baru). --stdin: 2 baris (lama, baru); selain itu getpass + konfirmasi."""
    if use_stdin:
        old, new = (sys.stdin.readline().rstrip("\r\n") for _ in range(2))
        if not old or not new:
            raise PBAPIError("--stdin butuh 2 baris: password lama lalu password baru")
        return old, new
    old = getpass.getpass("Password lama / sementara: ", stream=sys.stderr)
    new = getpass.getpass(f"Password baru (min {MIN_PASSWORD} karakter): ", stream=sys.stderr)
    if new != getpass.getpass("Ulangi password baru: ", stream=sys.stderr):
        raise PBAPIError("konfirmasi password baru tidak sama")
    return old, new


def _describe(auth: dict) -> str:
    rec = auth.get("record") or {}
    from .pb_login_web import to_wib

    return (f"{rec.get('email') or rec.get('id')} (role={_role(auth)}) "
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
    p_login.add_argument("--sso", action="store_true", help=argparse.SUPPRESS)  # dihapus v0.2.10
    p_login.add_argument("--provider", default="", help=argparse.SUPPRESS)  # dihapus v0.2.10
    p_login.add_argument("--no-browser", action="store_true",
                         help="Jangan buka browser otomatis; URL halaman login dicetak saja")
    p_login.add_argument("--url", help="PocketBase URL (default PB_API_URL)")
    p_reset = sub.add_parser("reset-password",
                             help="Minta link reset password via email (hanya bila SMTP PocketBase aktif)")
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
    p_passwd = sub.add_parser("passwd", help="Ganti password sendiri (mis. password sementara dari admin)")
    p_passwd.add_argument("--email", help="Email akun devops_users (default: email sesi terakhir / prompt)")
    p_passwd.add_argument("--stdin", action="store_true",
                          help="Baca 2 baris dari stdin: password lama, lalu password baru (tanpa prompt)")
    p_passwd.add_argument("--url", help="PocketBase URL (default PB_API_URL)")
    p_users = sub.add_parser("users", help="[admin] Daftar akun devops_users (tanda akun lama SSO)")
    p_uadd = sub.add_parser("user-add", help="[admin] Buat akun devops_users email/password")
    p_uadd.add_argument("--email", required=True)
    p_uadd.add_argument("--name", default="", help="full_name")
    p_uadd.add_argument("--role", default="view", choices=USER_ROLES)
    p_upw = sub.add_parser("user-passwd", help="[admin] Set password akun devops_users (mis. akun lama SSO)")
    p_upw.add_argument("--email", required=True)
    for sp in (p_uadd, p_upw):
        sp.add_argument("--password-stdin", action="store_true",
                        help="Baca password dari stdin (default: buat password acak, tampil sekali)")
    for sp in (p_users, p_uadd, p_upw):
        sp.add_argument("--url", help="PocketBase URL (default PB_API_URL)")
    args = parser.parse_args(argv)

    if ENV_FILE.exists():
        _load_dotenv(ENV_FILE)  # hanya PB_API_URL dkk — tanpa hydrate secrets

    try:
        if args.cmd == "reset-password":
            base = (args.url or pb_api._base_url()).rstrip("/")
            email = _ask_email(args.email)
            request_password_reset(base, email)
            print(f"📧 Permintaan reset dikirim untuk {email}. Email hanya terkirim bila akun terdaftar")
            print("   dan SMTP PocketBase aktif (per 2026-12 SMTP nonaktif). Tidak ada email? Minta admin:")
            print(f"   `bq auth user-passwd --email {email}`.")
            return 0

        if args.cmd == "passwd":
            base = (args.url or pb_api._base_url()).rstrip("/")
            if not args.stdin and not sys.stdin.isatty():
                print("❌ Ganti password butuh terminal interaktif, atau --stdin "
                      "(2 baris: password lama, password baru).", file=sys.stderr)
                return 1
            email = _passwd_email(args.email, args.stdin)
            old, new = _read_passwords(args.stdin)
            auth = change_password(base, email, old, new)
            creds = pull_credentials(auth)
            print(f"✅ Password diganti. Token lama akun ini batal; sesi baru: {_describe(auth)}")
            _print_credentials(creds)
            env = env_credentials()
            if env and env[0].lower() == email.lower():
                print("⚠️  Env PB_EMAIL menunjuk akun ini: perbarui PB_PASS (mis. di ~/.zshrc) "
                      "dengan password baru.", file=sys.stderr)
            return 0

        if args.cmd in ("users", "user-add", "user-passwd"):
            base = (args.url or pb_api._base_url()).rstrip("/")
            token = _superuser_token(base)
            if args.cmd == "users":
                users = list_users(base, token)
                for u in users:
                    flag = f"sso-lama({u['sso_legacy']})" if u.get("sso_legacy") else "-"
                    print(f"{u.get('email') or '-':36} role={u.get('role') or '-':17} "
                          f"verified={'ya' if u.get('verified') else 'tidak':5} {flag}")
                n_legacy = sum(1 for u in users if u.get("sso_legacy"))
                print(f"({len(users)} user; {n_legacy} akun lama SSO: pastikan sudah diberi password "
                      f"lewat `bq auth user-passwd`)", file=sys.stderr)
                return 0
            password, generated = _new_password(args.password_stdin)
            if args.cmd == "user-add":
                rec = add_user(base, token, args.email, password, name=args.name, role=args.role)
                print(f"✅ User dibuat: {rec.get('email') or args.email} role={rec.get('role') or args.role}",
                      file=sys.stderr)
            else:
                user = find_user(base, token, args.email)
                set_password(base, token, user["id"], password)
                print(f"✅ Password {user.get('email') or args.email} diganti (token lama user ini batal).",
                      file=sys.stderr)
            _print_new_password(args.email, password, generated)
            return 0

        if args.cmd == "login":
            if args.sso or args.provider:
                print(f"❌ {SSO_REMOVED_MSG}", file=sys.stderr)
                return 2
            base = (args.url or pb_api._base_url()).rstrip("/")
            mode = login_mode(cli=args.cli, web=args.web)
            auth = creds = None
            # Env PB_EMAIL/PB_PASS dipakai otomatis kecuali user memilih cara lain secara eksplisit.
            explicit = args.no_env or args.cli or args.web or args.email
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
        print(f"✅ Token valid (server): {rec.get('email')} role={_role(auth, rec)}")
        return 0
    except PBAPIError as e:
        print(f"❌ {e}", file=sys.stderr)
        if str(e).startswith(("HTTP 401", "HTTP 403")):
            print("   Token ditolak server — jalankan `bq auth login`", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n⏹️  Dibatalkan.", file=sys.stderr)
        return 130
