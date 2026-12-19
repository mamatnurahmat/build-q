"""Test halaman login web lokal (`pb_login_web.run`) dengan server 127.0.0.1 sungguhan.

PocketBase tidak dipanggil: login/reset/after_login diganti fungsi palsu.
"""
from __future__ import annotations

import io
import queue
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from build_q import pb_login_web
from build_q.pb_api import PBAPIError

BASE = "https://pb.example/devops"
GOOD_PW = "benar-rahasia-123"
AUTH = {"pb_url": BASE, "token": "tok", "expires_at": "2026-12-18T03:00:00Z",
        "record": {"id": "u1", "email": "dev@qoin.id", "role": "view"}}
CREDS = {"keys": ["DOCKERHUB_TOKEN", "DOCKERHUB_USER", "EXTRA", "GITHUB_TOKEN"],
         "required": ["GITHUB_TOKEN", "DOCKERHUB_USER", "DOCKERHUB_TOKEN"],
         "missing": ["DOCKERHUB_TOKEN"], "cached": True, "error": ""}


class Harness:
    def __init__(self, *, timeout=20, attempts=3, email="dev@qoin.id", login_errors=(),
                 after_login=None):
        self.timeout, self.attempts, self.email = timeout, attempts, email
        self.login_errors = list(login_errors)  # error untuk percobaan dengan password benar
        self.after = after_login or (lambda auth: dict(CREDS))
        self.logins, self.resets = [], []
        self.result = self.exc = None
        self.out = io.StringIO()

    def _login(self, base, email, password):
        self.logins.append((base, email, password))
        if password != GOOD_PW:
            raise PBAPIError("HTTP 400: Failed to authenticate.")
        if self.login_errors:
            raise self.login_errors.pop(0)
        return dict(AUTH)

    def _reset(self, base, email):
        self.resets.append((base, email))

    def start(self):
        ready: queue.Queue[str] = queue.Queue()

        def target():
            try:
                self.result = pb_login_web.run(
                    BASE, login=self._login, reset=self._reset, after_login=self.after,
                    email=self.email, open_browser=False, timeout=self.timeout,
                    attempts=self.attempts, on_ready=ready.put, out=self.out)
            except BaseException as e:  # noqa: BLE001 — diperiksa test
                self.exc = e
                ready.put("")

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        self.url = ready.get(timeout=5)
        parts = urllib.parse.urlsplit(self.url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.state = urllib.parse.parse_qs(parts.query)["s"][0]
        return self

    def request(self, path_or_url, *, data=None, headers=None):
        url = path_or_url if path_or_url.startswith("http") else self.origin + path_or_url
        req = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers

    def post(self, fields, *, origin=None, headers=None):
        body = {"s": self.state, "action": "login", **fields}
        hdrs = {"Origin": origin or self.origin, **(headers or {})}
        return self.request("/login", data=urllib.parse.urlencode(body).encode(), headers=hdrs)

    def login(self, password=GOOD_PW, email="dev@qoin.id"):
        return self.post({"email": email, "password": password})

    def join(self):
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "run() tidak selesai"


@pytest.fixture
def harness():
    started = []

    def make(**kw):
        h = Harness(**kw).start()
        started.append(h)
        return h
    yield make
    for h in started:  # bereskan server yang belum selesai
        if h.thread.is_alive():
            h.login()
            h.join()


def test_form_page_prefills_email_and_sets_security_headers(harness):
    h = harness()
    code, body, headers = h.request(h.url)
    assert code == 200
    assert 'value="dev@qoin.id"' in body and 'type="password"' in body
    assert "<script" not in body.lower()
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert "form-action 'self'" in headers["Content-Security-Policy"]
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Frame-Options"] == "DENY"
    # `no-referrer` membuat browser mengirim `Origin: null` pada POST form → login selalu ditolak.
    assert headers["Referrer-Policy"] == "same-origin"
    assert h.url.startswith("http://127.0.0.1:") and h.url in h.out.getvalue()


def test_rejects_bad_state_host_origin_and_paths(harness):
    h = harness()
    assert h.request("/login")[0] == 403
    assert h.request("/login?s=salah")[0] == 403
    assert h.request(h.url, headers={"Host": "evil.example"})[0] == 421
    assert h.request("/lain")[0] == 404
    assert h.request("/favicon.ico")[0] == 204
    assert h.post({"email": "dev@qoin.id", "password": GOOD_PW}, origin="https://evil.example")[0] == 403
    assert h.post({"s": "salah", "email": "dev@qoin.id", "password": GOOD_PW})[0] == 403
    assert h.post({"email": "dev@qoin.id", "password": GOOD_PW}, origin="null")[0] == 403
    assert h.logins == []  # tidak satu pun sampai ke PocketBase


def test_wrong_password_then_success_returns_auth_and_credentials(harness):
    h = harness()
    code, body, _ = h.login("salah")
    assert code == 200 and "ditolak (1/3)" in body and 'value="dev@qoin.id"' in body
    code, body, _ = h.login()
    assert code == 200 and "Login berhasil" in body
    assert "2026-12-18 10:00 WIB" in body and "4 key diambil" in body
    assert "GITHUB_TOKEN" in body and "DOCKERHUB_TOKEN</code> belum ada" in body
    assert GOOD_PW not in body
    h.join()
    assert h.exc is None and h.result == (AUTH, CREDS)
    assert h.logins == [(BASE, "dev@qoin.id", "salah"), (BASE, "dev@qoin.id", GOOD_PW)]
    with pytest.raises(urllib.error.URLError):  # server sudah berhenti
        urllib.request.urlopen(h.url, timeout=2)


def test_three_rejections_stop_with_http_400(harness):
    h = harness()
    for _ in range(2):
        assert "ditolak" in h.login("salah")[1]
    body = h.login("salah")[1]
    assert "Login dihentikan" in body and "bq auth user-passwd" in body
    h.join()
    assert isinstance(h.exc, PBAPIError) and str(h.exc).startswith("HTTP 400")


def test_reset_link_requested_and_login_still_open(harness):
    h = harness()
    code, body, _ = h.post({"action": "reset", "email": "baru@qoin.id"})
    assert code == 200 and "link reset password" in body and "baru@qoin.id" in body
    assert "bq auth user-passwd --email baru@qoin.id" in body
    assert h.resets == [(BASE, "baru@qoin.id")] and h.thread.is_alive()
    assert "Isi email dulu" in h.post({"action": "reset", "email": ""})[1]
    assert len(h.resets) == 1


def test_network_error_is_shown_and_not_counted(harness):
    h = harness(attempts=1, login_errors=[PBAPIError("network: timed out")])
    body = h.login()[1]
    assert "Gagal menghubungi PocketBase" in body and h.thread.is_alive()
    assert "Login berhasil" in h.login()[1]
    h.join()
    assert h.result[0] == AUTH


def test_credential_failure_keeps_login_successful(harness):
    def boom(auth):
        raise RuntimeError("secrets 403")
    h = harness(after_login=boom)
    body = h.login()[1]
    assert "Login berhasil" in body and "belum bisa diambil" in body
    h.join()
    assert h.result[1]["error"] == "secrets 403"


def test_html_is_escaped(harness):
    h = harness(email='x"><script>alert(1)</script>@a.b')
    body = h.request(h.url)[1]
    assert "<script>" not in body and "&quot;&gt;&lt;script&gt;" in body


def test_timeout_raises():
    h = Harness(timeout=1).start()
    h.join()
    assert isinstance(h.exc, PBAPIError) and "timeout" in str(h.exc)


def test_to_wib():
    assert pb_login_web.to_wib("2026-12-18T20:30:00Z") == "2026-12-19 03:30 WIB"
    assert pb_login_web.to_wib("") == "?"
    assert pb_login_web.to_wib("bukan-tanggal") == "bukan-tanggal"
