"""Test gate login bq (v0.2.0): perintah wajib login dengan token yang valid. Tanpa jaringan."""
from __future__ import annotations

import base64
import json
import time

import pytest

from build_q import pb_api, pb_auth

BASE = "https://pb.example/devops"


def _jwt(exp: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


REC = {"id": "u1", "email": "dev@qoin.id", "role": "admin", "verified": True}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(pb_api, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pb_api, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(pb_api, "CACHE_FILE", tmp_path / ".pb-cache.json")
    monkeypatch.setenv("PB_API_URL", BASE)
    monkeypatch.setattr(pb_api, "fetch_secrets",
                        lambda base, token: {"GITHUB_TOKEN": "x", "DOCKERHUB_USER": "u",
                                             "DOCKERHUB_TOKEN": "t"})

    def no_http(*a, **k):
        raise AssertionError("HTTP tidak boleh dipanggil")
    monkeypatch.setattr(pb_api, "_http_json", no_http)
    return tmp_path


def _save(exp_offset=5 * 86400, verified_at=None):
    tok = _jwt(int(time.time()) + exp_offset)
    pb_api.save_auth(BASE, tok, REC, method="oidc")
    if verified_at is not None:
        a = pb_api.read_auth()
        a["verified_at"] = verified_at
        pb_api.write_auth(a)
    return tok


def test_requires_login_flags(tmp_path, monkeypatch):
    # requires_login memuat ~/.build-q/.env ke os.environ. Arahkan ke file kosong agar
    # BUILD_Q_DISABLE_PB_API dari mesin developer tidak bocor ke test lain.
    from build_q import config
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "no-such.env")
    monkeypatch.delenv("BUILD_Q_DISABLE_PB_API", raising=False)
    assert not pb_auth.requires_login(["--help"])
    assert not pb_auth.requires_login(["--version"])
    assert not pb_auth.requires_login(["-h"])
    assert not pb_auth.requires_login(["--doctor"])
    assert pb_auth.requires_login(["plus-be-x", "sandbox", "--cloud"])
    assert pb_auth.requires_login([])  # `bq` tanpa argumen = build otomatis


def test_no_login_blocks(isolated):
    ok, msg = pb_auth.check_login()
    assert ok is False and "bq auth login" in msg


def test_expired_session_blocks(isolated):
    _save(exp_offset=-10)
    ok, msg = pb_auth.check_login()
    assert ok is False and "kedaluwarsa" in msg


def test_rejected_by_server_blocks(isolated, monkeypatch):
    _save()
    monkeypatch.setattr(pb_api, "user_token", lambda base=None: None)
    ok, msg = pb_auth.check_login()
    assert ok is False and "ditolak" in msg


def test_recently_verified_skips_network(isolated, monkeypatch):
    _save(verified_at=int(time.time()))
    monkeypatch.setattr(pb_api, "user_token", lambda base=None: pb_api.read_auth()["token"])
    monkeypatch.setattr(pb_auth, "verify", lambda a: pytest.fail("verify tidak boleh dipanggil"))
    ok, _ = pb_auth.check_login()
    assert ok is True


def test_stale_verification_checks_server_and_stamps(isolated, monkeypatch):
    _save(verified_at=0)
    monkeypatch.setattr(pb_api, "user_token", lambda base=None: pb_api.read_auth()["token"])
    calls = []
    monkeypatch.setattr(pb_auth, "verify", lambda a: calls.append(1) or {"id": "u1"})
    ok, _ = pb_auth.check_login()
    assert ok is True and calls == [1]
    assert pb_api.read_auth()["verified_at"] >= int(time.time()) - 5


def test_server_401_on_verify_blocks(isolated, monkeypatch):
    _save(verified_at=0)
    monkeypatch.setattr(pb_api, "user_token", lambda base=None: pb_api.read_auth()["token"])

    def reject(a):
        raise pb_api.PBAPIError("HTTP 401: invalid token")
    monkeypatch.setattr(pb_auth, "verify", reject)
    ok, msg = pb_auth.check_login()
    assert ok is False and "ditolak" in msg


def test_network_down_keeps_local_session_with_warning(isolated, monkeypatch):
    _save(verified_at=0)
    monkeypatch.setattr(pb_api, "user_token", lambda base=None: pb_api.read_auth()["token"])

    def down(a):
        raise pb_api.PBAPIError("network: timed out")
    monkeypatch.setattr(pb_auth, "verify", down)
    ok, msg = pb_auth.check_login()
    assert ok is True and "tidak terjangkau" in msg


def test_require_login_exits_when_blocked(isolated, monkeypatch):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)  # tanpa TTY → tanpa prompt
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 1


def test_require_login_passes_when_valid(isolated, monkeypatch):
    _save(verified_at=int(time.time()))
    monkeypatch.setattr(pb_api, "user_token", lambda base=None: pb_api.read_auth()["token"])
    pb_auth.require_login()  # tidak raise


# ── Gate interaktif: sesi habis → halaman login web (atau prompt) lalu lanjut ──

def _fresh(base):
    return pb_api.save_auth(base, _jwt(int(time.time()) + 5 * 86400), REC, method="password")


def test_require_login_non_tty_never_prompts(isolated, monkeypatch, capsys):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(pb_auth, "interactive_login",
                        lambda *a, **k: pytest.fail("login interaktif di non-tty (mis. MCP stdio)"))
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 1 and "bq auth login" in capsys.readouterr().err


def test_require_login_tty_opens_web_login_then_continues(isolated, monkeypatch, capsys):
    _save(exp_offset=-10)  # sesi kedaluwarsa
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(pb_auth, "prompt_password_login",
                        lambda *a, **k: pytest.fail("prompt terminal pada mode web"))
    got = []

    def fake_web(base, email="", *, open_browser=True):
        got.append(base)
        auth = _fresh(base)
        return auth, pb_auth.pull_credentials(auth)
    monkeypatch.setattr(pb_auth, "login_web", fake_web)
    pb_auth.require_login()  # tidak exit → perintah bq dilanjutkan
    assert got == [BASE] and pb_api.read_auth()["method"] == "password"
    err = capsys.readouterr().err
    assert "sesi kedaluwarsa" in err and "Login berhasil" in err
    assert "Credential: 3 key diambil" in err
    assert pb_api.CACHE_FILE.exists()


def test_require_login_tty_cli_mode_prompts_then_continues(isolated, monkeypatch, capsys):
    _save(exp_offset=-10)
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
    monkeypatch.setenv("BQ_LOGIN_MODE", "cli")
    got = []

    def fake_prompt(base, email="", **k):
        got.append(base)
        return _fresh(base)
    monkeypatch.setattr(pb_auth, "prompt_password_login", fake_prompt)
    pb_auth.require_login()
    assert got == [BASE]
    err = capsys.readouterr().err
    assert "Login berhasil" in err and "Credential: 3 key diambil" in err


def test_require_login_tty_rejected_password_exits_with_hint(isolated, monkeypatch, capsys):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)

    def reject(base, email="", **k):
        raise pb_api.PBAPIError("HTTP 400: email/password ditolak 3x")
    monkeypatch.setattr(pb_auth, "login_web", reject)
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 1 and "bq auth reset-password" in capsys.readouterr().err


def test_require_login_tty_web_timeout_exits_1(isolated, monkeypatch, capsys):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)

    def timeout(base, email="", **k):
        raise pb_api.PBAPIError("timeout menunggu login web (300s)")
    monkeypatch.setattr(pb_auth, "login_web", timeout)
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 1 and "timeout" in capsys.readouterr().err


@pytest.mark.parametrize("exc", [KeyboardInterrupt, EOFError])
def test_require_login_tty_cancel_exits_130(isolated, monkeypatch, exc):
    monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)

    def cancel(base, email="", **k):
        raise exc
    monkeypatch.setattr(pb_auth, "login_web", cancel)
    with pytest.raises(SystemExit) as e:
        pb_auth.require_login()
    assert e.value.code == 130


def test_prompt_writes_to_stderr_not_stdout(monkeypatch, capsys):
    import io
    monkeypatch.setattr(pb_auth.sys, "stdin", io.StringIO("dev@qoin.id\n"))
    assert pb_auth._prompt("Email: ") == "dev@qoin.id"
    out = capsys.readouterr()
    assert out.out == "" and out.err == "Email: "
