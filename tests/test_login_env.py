"""Test login dari env PB_EMAIL + PB_PASS (mis. export di ~/.zshrc). Tanpa jaringan."""
from __future__ import annotations

import base64
import json
import time

import pytest

from build_q import pb_api, pb_auth

BASE = "https://pb.example/devops"
EMAIL = "env@qoin.id"
PASSWORD = "S3cret pass!"  # spasi disengaja: password tidak boleh di-strip
REC = {"id": "u1", "email": EMAIL, "role": "admin", "verified": True}
SECRETS = {"GITHUB_TOKEN": "ghp_x", "DOCKERHUB_USER": "u", "DOCKERHUB_TOKEN": "t"}


def _jwt(exp: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(pb_api, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pb_api, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(pb_api, "CACHE_FILE", tmp_path / ".pb-cache.json")
    monkeypatch.setattr("build_q.config.ENV_FILE", tmp_path / "nope.env")
    monkeypatch.setenv("PB_API_URL", BASE)
    monkeypatch.setattr(pb_api, "fetch_secrets", lambda base, token: dict(SECRETS))
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)  # agent / MCP / pipe

    def no_http(*a, **k):
        raise AssertionError("HTTP sungguhan dipanggil dalam test")
    monkeypatch.setattr(pb_api, "_http_json", no_http)


@pytest.fixture
def env_creds(monkeypatch):
    monkeypatch.setenv("PB_EMAIL", EMAIL)
    monkeypatch.setenv("PB_PASS", PASSWORD)


def _pb_server(monkeypatch, calls, reject=False, accept=("devops_users",), error=None):
    """_http_json palsu untuk auth-with-password: collection di `accept` menerima, lain HTTP 400."""
    accept = () if reject else accept

    def fake(method, url, body=None, headers=None, **k):
        calls.append((method, url, body))
        assert url.startswith(f"{BASE}/api/collections/") and url.endswith("/auth-with-password")
        col = url[len(f"{BASE}/api/collections/"):].split("/")[0]
        if error:
            raise pb_api.PBAPIError(error)
        if col not in accept:
            raise pb_api.PBAPIError("HTTP 400: Failed to authenticate.")
        rec = dict(REC) if col == "devops_users" else {"id": "su1", "email": EMAIL}
        return {"token": _jwt(int(time.time()) + 5 * 86400), "record": rec}
    monkeypatch.setattr(pb_api, "_http_json", fake)


def _cols(calls):
    return [url.split("/api/collections/")[1].split("/")[0] for _, url, _ in calls]


def _forbid_interactive(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("login interaktif dipanggil")
    monkeypatch.setattr(pb_auth, "interactive_login", boom)
    monkeypatch.setattr(pb_auth, "login_sso", boom)


def _interactive_ok(monkeypatch, calls):
    def fake(base, email="", *, mode="web", open_browser=True):
        calls.append((base, email, mode))
        auth = pb_api.save_auth(base, _jwt(int(time.time()) + 5 * 86400), REC, method="password")
        return auth, pb_auth.pull_credentials(auth)
    monkeypatch.setattr(pb_auth, "interactive_login", fake)


# ── env_credentials ──

def test_env_credentials_empty():
    assert pb_auth.env_credentials() is None


def test_env_credentials_needs_both(monkeypatch):
    monkeypatch.setenv("PB_EMAIL", EMAIL)
    assert pb_auth.env_credentials() is None
    monkeypatch.setenv("PB_EMAIL", "   ")
    monkeypatch.setenv("PB_PASS", PASSWORD)
    assert pb_auth.env_credentials() is None


def test_env_credentials_pair_keeps_password_verbatim(env_creds):
    assert pb_auth.env_credentials() == (EMAIL, PASSWORD)


def test_env_credentials_password_alias(monkeypatch):
    monkeypatch.setenv("PB_EMAIL", f" {EMAIL} ")
    monkeypatch.setenv("PB_PASSWORD", PASSWORD)
    assert pb_auth.env_credentials() == (EMAIL, PASSWORD)


@pytest.mark.parametrize("off", ["0", "false", "no", "OFF"])
def test_env_credentials_disabled(env_creds, monkeypatch, off):
    monkeypatch.setenv("BQ_LOGIN_ENV", off)
    assert pb_auth.env_credentials() is None


# ── bq auth login ──

def test_login_uses_env_without_tty_or_browser(env_creds, monkeypatch, capsys):
    calls = []
    _pb_server(monkeypatch, calls)
    _forbid_interactive(monkeypatch)
    assert pb_auth.cli_main(["login"]) == 0
    assert calls == [("POST", f"{BASE}/api/collections/devops_users/auth-with-password",
                      {"identity": EMAIL, "password": PASSWORD})]
    auth = pb_api.read_auth()
    assert auth["method"] == "password-env" and auth["record"]["email"] == EMAIL
    out = capsys.readouterr()
    assert "Login berhasil" in out.out and "Credential: 3 key diambil" in out.out
    assert "PB_EMAIL" in out.err
    assert PASSWORD not in out.out + out.err


def test_superuser_fallback_when_not_devops_user(env_creds, monkeypatch, capsys):
    calls = []
    _pb_server(monkeypatch, calls, accept=("_superusers",))
    _forbid_interactive(monkeypatch)
    assert pb_auth.cli_main(["login"]) == 0
    assert _cols(calls) == ["devops_users", "_superusers"]
    auth = pb_api.read_auth()
    assert auth["collection"] == "_superusers" and auth["method"] == "password-env"
    assert auth["record"]["role"] == "superuser"
    out = capsys.readouterr()
    assert "role=superuser" in out.out and PASSWORD not in out.out + out.err


def test_superuser_session_refresh_uses_superuser_collection(env_creds, monkeypatch):
    _pb_server(monkeypatch, [], accept=("_superusers",))
    pb_auth.login_env(BASE)
    seen = []

    def fake(method, url, body=None, headers=None, **k):
        seen.append(url)
        return {"token": _jwt(int(time.time()) + 86400), "record": {"id": "su1", "email": EMAIL}}
    monkeypatch.setattr(pb_api, "_http_json", fake)
    pb_api.refresh_auth(pb_api.read_auth())
    assert seen == [f"{BASE}/api/collections/_superusers/auth-refresh"]


def test_rejected_everywhere_raises_400(env_creds, monkeypatch):
    calls = []
    _pb_server(monkeypatch, calls, reject=True)
    with pytest.raises(pb_api.PBAPIError, match="HTTP 400"):
        pb_auth.login_env(BASE)
    assert _cols(calls) == ["devops_users", "_superusers"]


def test_collection_can_be_pinned(env_creds, monkeypatch):
    monkeypatch.setenv("BQ_LOGIN_COLLECTION", "devops_users")
    calls = []
    _pb_server(monkeypatch, calls, accept=("_superusers",))
    with pytest.raises(pb_api.PBAPIError, match="HTTP 400"):
        pb_auth.login_env(BASE)
    assert _cols(calls) == ["devops_users"]


def test_unknown_collection_rejected(env_creds, monkeypatch):
    monkeypatch.setenv("BQ_LOGIN_COLLECTION", "users")
    _pb_server(monkeypatch, [])
    with pytest.raises(pb_api.PBAPIError, match="tidak dikenal"):
        pb_auth.login_env(BASE)


def test_network_error_does_not_try_superuser(env_creds, monkeypatch):
    calls = []
    _pb_server(monkeypatch, calls, error="network: timed out")
    with pytest.raises(pb_api.PBAPIError, match="network"):
        pb_auth.login_env(BASE)
    assert _cols(calls) == ["devops_users"]


def test_login_env_flag_forces_env(env_creds, monkeypatch):
    _pb_server(monkeypatch, [])
    _forbid_interactive(monkeypatch)
    assert pb_auth.cli_main(["login", "--env", "--email", "lain@qoin.id"]) == 0
    assert pb_api.read_auth()["method"] == "password-env"


def test_login_env_flag_without_env_fails(monkeypatch, capsys):
    _forbid_interactive(monkeypatch)
    assert pb_auth.cli_main(["login", "--env"]) == 1
    assert "belum di-set" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["login", "--no-env"], ["login", "--email", "lain@qoin.id"],
                                  ["login", "--cli"], ["login", "--web"]])
def test_explicit_choice_skips_env(env_creds, monkeypatch, argv):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    calls = []
    _interactive_ok(monkeypatch, calls)
    assert pb_auth.cli_main(argv) == 0
    assert len(calls) == 1
    assert pb_api.read_auth()["method"] == "password"


def test_env_rejected_without_tty_fails_with_hint(env_creds, monkeypatch, capsys):
    _pb_server(monkeypatch, [], reject=True)
    _forbid_interactive(monkeypatch)
    assert pb_auth.cli_main(["login"]) == 1
    err = capsys.readouterr().err
    assert "HTTP 400" in err and "~/.zshrc" in err and PASSWORD not in err


def test_env_rejected_with_tty_falls_back_to_interactive(env_creds, monkeypatch, capsys):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    _pb_server(monkeypatch, [], reject=True)
    calls = []
    _interactive_ok(monkeypatch, calls)
    assert pb_auth.cli_main(["login"]) == 0
    assert len(calls) == 1 and "Beralih ke login interaktif" in capsys.readouterr().err


def test_env_flag_rejected_never_falls_back(env_creds, monkeypatch):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    _pb_server(monkeypatch, [], reject=True)
    _forbid_interactive(monkeypatch)
    assert pb_auth.cli_main(["login", "--env"]) == 1


# ── gate login (bq <perintah>) ──

def test_gate_logs_in_from_env_without_tty(env_creds, monkeypatch, capsys):
    pb_api.save_auth(BASE, _jwt(int(time.time()) - 10), REC, method="oidc")  # sesi kedaluwarsa
    _pb_server(monkeypatch, [])
    _forbid_interactive(monkeypatch)
    pb_auth.require_login()  # tidak exit → perintah lanjut
    err = capsys.readouterr().err
    assert "Login otomatis dari env" in err and PASSWORD not in err
    assert pb_api.read_auth()["method"] == "password-env"


def test_gate_env_rejected_without_tty_exits(env_creds, monkeypatch, capsys):
    _pb_server(monkeypatch, [], reject=True)
    _forbid_interactive(monkeypatch)
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "Login otomatis dari env gagal" in err and "bq membutuhkan login" in err


def test_gate_disabled_env_keeps_old_behaviour(env_creds, monkeypatch):
    monkeypatch.setenv("BQ_LOGIN_ENV", "0")
    _forbid_interactive(monkeypatch)
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 1


# ── bq auth refresh ──

def test_refresh_rejected_relogins_from_env(env_creds, monkeypatch, capsys):
    pb_api.save_auth(BASE, _jwt(int(time.time()) - 10), REC, method="oidc")

    def rejected(auth):
        raise pb_api.PBAPIError("HTTP 401: The request requires valid record authorization token.")
    monkeypatch.setattr(pb_api, "refresh_auth", rejected)
    _pb_server(monkeypatch, [])
    assert pb_auth.cli_main(["refresh"]) == 0
    assert "login ulang dari env" in capsys.readouterr().out
    assert pb_api.read_auth()["method"] == "password-env"


def test_refresh_rejected_without_env_still_fails(monkeypatch, capsys):
    pb_api.save_auth(BASE, _jwt(int(time.time()) - 10), REC, method="oidc")

    def rejected(auth):
        raise pb_api.PBAPIError("HTTP 401: rejected")
    monkeypatch.setattr(pb_api, "refresh_auth", rejected)
    assert pb_auth.cli_main(["refresh"]) == 1
    assert "bq auth login" in capsys.readouterr().err
