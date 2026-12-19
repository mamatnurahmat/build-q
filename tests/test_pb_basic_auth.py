"""PocketBase tanpa SSO (v0.2.10): admin user/password, fallback env di get_token, UI serve.

Tanpa jaringan: `_http_json` diganti server palsu.
"""
from __future__ import annotations

import base64
import io
import json
import time

import pytest

from build_q import pb_api, pb_auth

BASE = "https://pb.example/devops"
SU_EMAIL = "su@pb.example"
SU_PASS = "su-pass-123"


def _jwt(exp: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


TOKEN = _jwt(int(time.time()) + 5 * 86400)
USERS = [
    {"id": "u1", "email": "a@qoin.id", "full_name": "A", "role": "admin", "verified": True},
    {"id": "u2", "email": "b@qoin.id", "full_name": "B", "role": "view", "verified": True},
]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(pb_api, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pb_api, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(pb_api, "CACHE_FILE", tmp_path / ".pb-cache.json")
    monkeypatch.setattr("build_q.config.ENV_FILE", tmp_path / "nope.env")
    monkeypatch.setenv("PB_API_URL", BASE)
    monkeypatch.setattr(pb_api, "fetch_secrets", lambda base, token: {"GITHUB_TOKEN": "x"})

    def no_http(*a, **k):
        raise AssertionError("HTTP sungguhan dipanggil dalam test")
    monkeypatch.setattr(pb_api, "_http_json", no_http)


class FakePB:
    """Server PocketBase palsu: superuser login, list/cari/buat/ubah devops_users."""

    def __init__(self, monkeypatch, *, su_ok=True):
        self.calls = []
        self.su_ok = su_ok
        monkeypatch.setattr(pb_api, "_http_json", self)

    def __call__(self, method, url, body=None, headers=None, timeout=10):
        self.calls.append((method, url, body, headers))
        assert url.startswith(BASE + "/api/collections/")
        path = url[len(BASE + "/api/collections/"):]
        if path == "_superusers/auth-with-password":
            if not self.su_ok:
                raise pb_api.PBAPIError("HTTP 400: Failed to authenticate.")
            return {"token": "SU", "record": {"id": "su1", "email": body["identity"]}}
        assert headers == {"Authorization": "Bearer SU"}, "perintah admin wajib token superuser"
        if path.startswith("devops_users/records?") and "filter=" in path:
            email = "b@qoin.id" if "b%40qoin.id" in path else ""
            return {"items": [u for u in USERS if u["email"] == email]}
        if path.startswith("devops_users/records?"):
            return {"items": [dict(u) for u in USERS]}
        if path.startswith("_externalAuths/records?"):
            return {"items": [{"recordRef": "u2", "provider": "oidc"}]}
        if path == "devops_users/records" and method == "POST":
            return {"id": "u3", "email": body["email"], "role": body["role"]}
        if path.startswith("devops_users/records/") and method == "PATCH":
            return {"id": path.rsplit("/", 1)[1]}
        raise AssertionError(f"endpoint tak terduga: {method} {path}")

    def sent(self, method):
        return [(u, b) for m, u, b, _ in self.calls if m == method]


@pytest.fixture
def su_env(monkeypatch):
    monkeypatch.setenv("PB_EMAIL", SU_EMAIL)
    monkeypatch.setenv("PB_PASS", SU_PASS)


# ── Admin: users / user-add / user-passwd ──────────────────────────────────

def test_users_marks_legacy_sso_accounts(monkeypatch, capsys, su_env):
    FakePB(monkeypatch)
    assert pb_auth.cli_main(["users"]) == 0
    out, err = capsys.readouterr()
    rows = {line.split()[0]: line for line in out.splitlines()}
    assert "sso-lama(oidc)" in rows["b@qoin.id"] and "sso-lama" not in rows["a@qoin.id"]
    assert "2 user; 1 akun lama SSO" in err


def test_admin_does_not_overwrite_saved_session(monkeypatch, capsys, su_env):
    saved = pb_api.save_auth(BASE, TOKEN, USERS[0], method="password", collection="devops_users")
    FakePB(monkeypatch)
    assert pb_auth.cli_main(["users"]) == 0
    assert pb_api.read_auth()["token"] == saved["token"]


def test_saved_superuser_session_is_reused_without_login(monkeypatch, capsys):
    pb_api.save_auth(BASE, "SU", {"id": "su1", "email": SU_EMAIL}, method="password-env",
                     collection="_superusers")
    pb = FakePB(monkeypatch)
    pb_api.write_auth({**pb_api.read_auth(), "exp": int(time.time()) + 3600})
    assert pb_auth.cli_main(["users"]) == 0
    assert not any("auth-with-password" in u for _, u, _, _ in pb.calls)


def test_admin_without_superuser_is_refused(monkeypatch, capsys):
    pb_api.save_auth(BASE, TOKEN, USERS[0], method="password", collection="devops_users")
    FakePB(monkeypatch)
    assert pb_auth.cli_main(["user-passwd", "--email", "b@qoin.id"]) == 1
    assert "butuh akun superuser" in capsys.readouterr().err


def test_admin_env_not_superuser_is_refused(monkeypatch, capsys, su_env):
    FakePB(monkeypatch, su_ok=False)
    assert pb_auth.cli_main(["users"]) == 1
    assert "butuh akun superuser" in capsys.readouterr().err


def test_user_passwd_generates_password_printed_once(monkeypatch, capsys, su_env):
    pb = FakePB(monkeypatch)
    assert pb_auth.cli_main(["user-passwd", "--email", "b@qoin.id"]) == 0
    out, err = capsys.readouterr()
    (url, body), = pb.sent("PATCH")
    assert url.endswith("/devops_users/records/u2")
    assert body["password"] == body["passwordConfirm"] and len(body["password"]) >= 16
    assert out.strip() == body["password"]          # stdout = password saja (bisa di-pipe)
    assert "tampil sekali" in err and body["password"] not in err


def test_user_passwd_from_stdin_is_not_echoed(monkeypatch, capsys, su_env):
    pb = FakePB(monkeypatch)
    monkeypatch.setattr(pb_auth.sys, "stdin", io.StringIO("Rahasia-Baru-9\n"))
    assert pb_auth.cli_main(["user-passwd", "--email", "b@qoin.id", "--password-stdin"]) == 0
    out, err = capsys.readouterr()
    assert pb.sent("PATCH")[0][1]["password"] == "Rahasia-Baru-9"
    assert "Rahasia-Baru-9" not in out + err


def test_short_stdin_password_rejected_before_request(monkeypatch, capsys, su_env):
    pb = FakePB(monkeypatch)
    monkeypatch.setattr(pb_auth.sys, "stdin", io.StringIO("pendek\n"))
    assert pb_auth.cli_main(["user-passwd", "--email", "b@qoin.id", "--password-stdin"]) == 1
    assert not pb.sent("PATCH") and "minimal 8" in capsys.readouterr().err


def test_user_passwd_unknown_email(monkeypatch, capsys, su_env):
    FakePB(monkeypatch)
    assert pb_auth.cli_main(["user-passwd", "--email", "x@qoin.id"]) == 1
    assert "tidak ada di devops_users" in capsys.readouterr().err


@pytest.mark.parametrize("email", ['x" || role="admin', "tanpa-at", "a b@qoin.id"])
def test_email_filter_injection_rejected(monkeypatch, capsys, su_env, email):
    pb = FakePB(monkeypatch)
    assert pb_auth.cli_main(["user-passwd", "--email", email]) == 1
    assert "email tidak valid" in capsys.readouterr().err
    assert not any("filter=" in u for _, u, _, _ in pb.calls)


def test_user_add_creates_verified_user_with_role(monkeypatch, capsys, su_env):
    pb = FakePB(monkeypatch)
    assert pb_auth.cli_main(["user-add", "--email", "baru@qoin.id", "--name", "Baru",
                             "--role", "incident_support"]) == 0
    (url, body), = pb.sent("POST")[-1:]
    assert url.endswith("/devops_users/records")
    assert body["role"] == "incident_support" and body["verified"] is True
    assert body["full_name"] == "Baru" and body["password"] == body["passwordConfirm"]
    assert capsys.readouterr().out.strip() == body["password"]


def test_user_add_rejects_unknown_role(capsys, su_env):
    with pytest.raises(SystemExit):
        pb_auth.cli_main(["user-add", "--email", "baru@qoin.id", "--role", "superuser"])


# ── get_token: fallback login env PB_EMAIL/PB_PASS ────────────────────────────

def test_get_token_logs_in_from_env_when_no_session(monkeypatch, su_env):
    calls = []

    def fake(method, url, body=None, headers=None, timeout=10):
        calls.append(url)
        if "/devops_users/" in url:
            raise pb_api.PBAPIError("HTTP 400: Failed to authenticate.")
        return {"token": TOKEN, "record": {"id": "su1", "email": SU_EMAIL}}
    monkeypatch.setattr(pb_api, "_http_json", fake)
    assert pb_api.get_token() == TOKEN
    assert pb_api.read_auth()["collection"] == "_superusers"
    assert [u.split("/api/collections/")[1] for u in calls] == [
        "devops_users/auth-with-password", "_superusers/auth-with-password"]


def test_get_token_without_env_still_asks_login():
    with pytest.raises(pb_api.PBAPIError, match="bq auth login"):
        pb_api.get_token()


def test_refresh_keeps_password_method(monkeypatch):
    auth = pb_api.save_auth(BASE, TOKEN, USERS[0], method="password")
    auth.pop("method")
    monkeypatch.setattr(pb_api, "_http_json", lambda *a, **k: {"token": TOKEN, "record": USERS[0]})
    assert pb_api.refresh_auth(auth)["method"] == "password"


# ── Tidak ada lagi jalur SSO ─────────────────────────────────────────────────

def test_sso_code_removed():
    for name in ("login_sso", "SSOUnavailable", "_pick_provider", "_probe_auth_url"):
        assert not hasattr(pb_auth, name), name


def test_serve_ui_uses_password_login_only():
    from build_q.serve_assets import INDEX_HTML

    assert "auth-with-password" in INDEX_HTML and 'id="pb-dialog"' in INDEX_HTML
    for gone in ("auth-with-oauth2", "@oauth2", "pbLoginSSO", "auth-methods", "SSO GitHub"):
        assert gone not in INDEX_HTML, gone


def test_superuser_session_shows_superuser_role_after_refresh(monkeypatch):
    # auth-refresh _superusers mengembalikan record tanpa field role
    auth = pb_api.save_auth(BASE, TOKEN, {"id": "su1", "email": SU_EMAIL}, method="password-env",
                            collection="_superusers")
    assert "role=superuser" in pb_auth._describe(auth)
    assert pb_auth._role(auth, {"email": SU_EMAIL}) == "superuser"
    user = pb_api.save_auth(BASE, TOKEN, USERS[1], method="password")
    assert pb_auth._role(user) == "view"


# ── bq auth passwd: ganti password sendiri ───────────────────────────────────

OLD, NEW = "Sementara-123456", "Baru-Rahasia-789"


class FakeUserPB:
    """devops_users palsu: auth-with-password memeriksa password aktif, PATCH mengganti password."""

    def __init__(self, monkeypatch, password=OLD):
        self.password = password
        self.calls = []
        monkeypatch.setattr(pb_api, "_http_json", self)

    def __call__(self, method, url, body=None, headers=None, timeout=10):
        self.calls.append((method, url, body, headers))
        path = url[len(BASE + "/api/collections/"):]
        if path == "devops_users/auth-with-password":
            if body["password"] != self.password:
                raise pb_api.PBAPIError("HTTP 400: Failed to authenticate.")
            return {"token": TOKEN, "record": dict(USERS[1])}
        if path == "devops_users/records/u2" and method == "PATCH":
            assert headers == {"Authorization": f"Bearer {TOKEN}"}
            assert body["oldPassword"] == self.password
            assert body["password"] == body["passwordConfirm"]
            self.password = body["password"]
            return dict(USERS[1])
        raise AssertionError(f"endpoint tak terduga: {method} {path}")

    def patches(self):
        return [b for m, _, b, _ in self.calls if m == "PATCH"]


def _stdin(monkeypatch, text):
    monkeypatch.setattr(pb_auth.sys, "stdin", io.StringIO(text))


def test_passwd_stdin_changes_password_and_relogs(monkeypatch, capsys):
    pb = FakeUserPB(monkeypatch)
    _stdin(monkeypatch, f"{OLD}\n{NEW}\n")
    assert pb_auth.cli_main(["passwd", "--email", "b@qoin.id", "--stdin"]) == 0
    assert pb.password == NEW and len(pb.patches()) == 1
    auth = pb_api.read_auth()
    assert auth["record"]["email"] == "b@qoin.id" and auth["method"] == "password"
    out, err = capsys.readouterr()
    assert "Password diganti" in out
    assert OLD not in out + err and NEW not in out + err
    # login terakhir memakai password baru
    assert pb.calls[-1][2] == {"identity": "b@qoin.id", "password": NEW}


def test_passwd_wrong_old_password_no_patch(monkeypatch, capsys):
    pb = FakeUserPB(monkeypatch)
    _stdin(monkeypatch, f"salah-lama-999\n{NEW}\n")
    assert pb_auth.cli_main(["passwd", "--email", "b@qoin.id", "--stdin"]) == 1
    assert not pb.patches() and pb.password == OLD
    assert "password lama ditolak" in capsys.readouterr().err


@pytest.mark.parametrize("new,msg", [("pendek", "minimal 8"), (OLD, "sama dengan password lama")])
def test_passwd_rejects_weak_or_same_before_request(monkeypatch, capsys, new, msg):
    pb = FakeUserPB(monkeypatch)
    _stdin(monkeypatch, f"{OLD}\n{new}\n")
    assert pb_auth.cli_main(["passwd", "--email", "b@qoin.id", "--stdin"]) == 1
    assert not pb.calls and msg in capsys.readouterr().err


def test_passwd_interactive_confirm_mismatch(monkeypatch, capsys):
    pb = FakeUserPB(monkeypatch)
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    answers = iter([OLD, NEW, NEW + "x"])
    monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: next(answers))
    assert pb_auth.cli_main(["passwd", "--email", "b@qoin.id"]) == 1
    assert not pb.calls and "konfirmasi password baru tidak sama" in capsys.readouterr().err


def test_passwd_interactive_defaults_to_last_session_email(monkeypatch, capsys):
    pb_api.save_auth(BASE, TOKEN, USERS[1], method="password")
    pb = FakeUserPB(monkeypatch)
    monkeypatch.setattr(pb_auth.sys, "stdin", io.StringIO("\n"))  # Enter = pakai default
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    answers = iter([OLD, NEW, NEW])
    monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: next(answers))
    assert pb_auth.cli_main(["passwd"]) == 0
    assert pb.password == NEW
    assert "Email [b@qoin.id]" in capsys.readouterr().err


def test_passwd_non_tty_without_stdin_flag_refuses(monkeypatch, capsys):
    pb = FakeUserPB(monkeypatch)
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)
    assert pb_auth.cli_main(["passwd", "--email", "b@qoin.id"]) == 1
    assert not pb.calls and "--stdin" in capsys.readouterr().err


def test_passwd_stdin_needs_email_when_session_is_superuser(monkeypatch, capsys):
    pb_api.save_auth(BASE, TOKEN, {"id": "su1", "email": SU_EMAIL}, method="password-env",
                     collection="_superusers")
    pb = FakeUserPB(monkeypatch)
    _stdin(monkeypatch, f"{OLD}\n{NEW}\n")
    assert pb_auth.cli_main(["passwd", "--stdin"]) == 1
    assert not pb.calls and "--email wajib" in capsys.readouterr().err


def test_passwd_warns_when_env_points_to_same_account(monkeypatch, capsys):
    FakeUserPB(monkeypatch)
    monkeypatch.setenv("PB_EMAIL", "b@qoin.id")
    monkeypatch.setenv("PB_PASS", OLD)
    _stdin(monkeypatch, f"{OLD}\n{NEW}\n")
    assert pb_auth.cli_main(["passwd", "--email", "b@qoin.id", "--stdin"]) == 0
    assert "perbarui PB_PASS" in capsys.readouterr().err
