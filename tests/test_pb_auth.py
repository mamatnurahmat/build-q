"""Test `bq auth` — token store ~/.build-q/auth.json & get_token (tanpa IO jaringan)."""
from __future__ import annotations

import base64
import json
import stat
import time

import pytest

from build_q import pb_api, pb_auth

BASE = "https://pb.example/devops"


def _jwt(exp: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(pb_api, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pb_api, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(pb_api, "CACHE_FILE", tmp_path / ".pb-cache.json")
    monkeypatch.setenv("PB_API_URL", BASE)
    for k in ("PB_API", "PB_API_USER", "PB_API_PASS"):
        monkeypatch.delenv(k, raising=False)

    def no_http(*a, **k):
        raise AssertionError("HTTP sungguhan dipanggil dalam test")
    monkeypatch.setattr(pb_api, "_http_json", no_http)


REC = {"id": "u1", "email": "dev@qoin.id", "role": "view", "verified": True, "tokenKey": "rahasia"}


def test_save_auth_perm_600_and_strips_record():
    exp = int(time.time()) + 5 * 86400
    pb_api.save_auth(BASE + "/", _jwt(exp), REC, method="oidc")
    assert stat.S_IMODE(pb_api.AUTH_FILE.stat().st_mode) == 0o600
    data = pb_api.read_auth()
    assert data["exp"] == exp and data["pb_url"] == BASE
    assert "tokenKey" not in data["record"] and data["record"]["email"] == "dev@qoin.id"


def test_get_token_prefers_user_token(monkeypatch):
    monkeypatch.setenv("PB_API_USER", "admin")
    monkeypatch.setenv("PB_API_PASS", "x")
    tok = _jwt(int(time.time()) + 5 * 86400)
    pb_api.save_auth(BASE, tok, REC, method="oidc")
    assert pb_api.get_token() == tok


def test_get_token_other_url_falls_back_to_superuser(monkeypatch):
    pb_api.save_auth("https://lain/devops", _jwt(int(time.time()) + 86400 * 5), REC, method="oidc")
    monkeypatch.setenv("PB_API_USER", "admin")
    monkeypatch.setenv("PB_API_PASS", "x")
    monkeypatch.setattr(pb_api, "authenticate", lambda b, u, p: "su-token")
    assert pb_api.get_token() == "su-token"


def test_near_expiry_refreshes(monkeypatch):
    pb_api.save_auth(BASE, _jwt(int(time.time()) + 3600), REC, method="oidc")
    fresh = _jwt(int(time.time()) + 5 * 86400)
    calls = []

    def fake(method, url, **kw):
        calls.append(url)
        return {"token": fresh, "record": REC}
    monkeypatch.setattr(pb_api, "_http_json", fake)
    assert pb_api.get_token() == fresh
    assert calls == [f"{BASE}/api/collections/devops_users/auth-refresh"]
    assert pb_api.read_auth()["token"] == fresh


def test_refresh_rejected_means_login_again(monkeypatch):
    pb_api.save_auth(BASE, _jwt(int(time.time()) + 3600), REC, method="oidc")

    def reject(*a, **k):
        raise pb_api.PBAPIError("HTTP 401: invalid token")
    monkeypatch.setattr(pb_api, "_http_json", reject)
    with pytest.raises(pb_api.PBAPIError, match="bq auth login"):
        pb_api.get_token()


def test_refresh_network_error_keeps_old_token(monkeypatch):
    old = _jwt(int(time.time()) + 3600)
    pb_api.save_auth(BASE, old, REC, method="oidc")

    def down(*a, **k):
        raise pb_api.PBAPIError("network: timed out")
    monkeypatch.setattr(pb_api, "_http_json", down)
    assert pb_api.get_token() == old


def test_expired_and_no_creds():
    with pytest.raises(pb_api.PBAPIError, match="belum login"):
        pb_api.get_token()
    pb_api.save_auth(BASE, _jwt(int(time.time()) - 10), REC, method="oidc")
    with pytest.raises(pb_api.PBAPIError, match="kedaluwarsa"):
        pb_api.get_token()


def test_is_enabled(monkeypatch):
    assert not pb_api.is_enabled()
    pb_api.save_auth(BASE, _jwt(int(time.time()) + 86400 * 5), REC, method="oidc")
    assert pb_api.is_enabled()
    monkeypatch.setenv("PB_API", "false")
    assert not pb_api.is_enabled()


SECRETS = {"GITHUB_TOKEN": "ghp_x", "DOCKERHUB_USER": "u", "DOCKERHUB_TOKEN": "t", "EXTRA": "1"}


class TestGetSecret:
    def _fake(self, monkeypatch, items):
        seen = []

        def fake(method, url, **kw):
            seen.append(url)
            return {"items": items}
        monkeypatch.setattr(pb_api, "_http_json", fake)
        return seen

    def test_b64_key_decoded_and_raw_kept(self):
        rec = {"key": "KUBECONFIG_X_B64", "value": base64.b64encode(b"apiVersion: v1\n").decode()}
        assert pb_auth.secret_bytes(rec) == b"apiVersion: v1\n"
        assert pb_auth.secret_bytes(rec, raw=True) == rec["value"].encode()
        assert pb_auth.secret_bytes({"key": "X", "value": "aGk=", "tags": ["base64"]}) == b"hi"
        assert pb_auth.secret_bytes({"key": "TOKEN", "value": "aGk="}) == b"aGk="

    def test_invalid_base64_errors(self):
        with pytest.raises(pb_api.PBAPIError, match="--raw"):
            pb_auth.secret_bytes({"key": "A_B64", "value": "bukan base64!"})

    def test_filter_and_not_found(self, monkeypatch):
        seen = self._fake(monkeypatch, [])
        with pytest.raises(pb_api.PBAPIError, match="tidak ditemukan"):
            pb_auth.get_secret(BASE, "t", "GITHUB_TOKEN", scope="github")
        assert "key%3D%27GITHUB_TOKEN%27%20%26%26%20scope%3D%27github%27" in seen[0]

    def test_ambiguous_asks_scope_env(self, monkeypatch):
        self._fake(monkeypatch, [{"key": "K", "scope": "a", "env": "all"},
                                 {"key": "K", "scope": "b", "env": "all"}])
        with pytest.raises(pb_api.PBAPIError, match="--scope a --env all"):
            pb_auth.get_secret(BASE, "t", "K")

    @pytest.mark.parametrize("key", ["A' || key!='", "x y", ""])
    def test_rejects_filter_injection(self, key):
        with pytest.raises(pb_api.PBAPIError, match="tidak valid"):
            pb_auth.get_secret(BASE, "t", key)

    def test_cli_get_writes_only_content_to_stdout(self, monkeypatch, capsysbinary):
        pb_api.save_auth(BASE, _jwt(int(time.time()) + 5 * 86400), REC, method="oidc")
        content = b"apiVersion: v1\nkind: Config\n"
        self._fake(monkeypatch, [{"key": "KC_B64", "value": base64.b64encode(content).decode()}])
        monkeypatch.setattr("build_q.config.ENV_FILE", pb_api.CONFIG_DIR / "nope.env")
        assert pb_auth.cli_main(["get", "KC_B64"]) == 0
        assert capsysbinary.readouterr().out == content


class TestPullCredentials:
    def _auth(self, base=BASE):
        return pb_api.save_auth(base, _jwt(int(time.time()) + 5 * 86400), REC, method="password")

    def test_fetches_with_new_token_and_writes_cache(self, monkeypatch):
        seen = []
        monkeypatch.setattr(pb_api, "fetch_secrets",
                            lambda base, token: seen.append((base, token)) or dict(SECRETS))
        auth = self._auth()
        creds = pb_auth.pull_credentials(auth)
        assert seen == [(BASE, auth["token"])]
        assert creds["keys"] == sorted(SECRETS) and creds["missing"] == [] and creds["cached"]
        assert json.loads(pb_api.CACHE_FILE.read_text())["secrets"] == SECRETS
        assert stat.S_IMODE(pb_api.CACHE_FILE.stat().st_mode) == 0o600

    def test_reports_missing_required_keys(self, monkeypatch):
        monkeypatch.setattr(pb_api, "fetch_secrets", lambda base, token: {"GITHUB_TOKEN": "x"})
        creds = pb_auth.pull_credentials(self._auth())
        assert creds["missing"] == ["DOCKERHUB_USER", "DOCKERHUB_TOKEN"]

    def test_error_never_raises_and_drops_stale_cache(self, monkeypatch):
        pb_api._write_cache({"OLD": "identitas-lama"})

        def denied(base, token):
            raise pb_api.PBAPIError("HTTP 403: forbidden")
        monkeypatch.setattr(pb_api, "fetch_secrets", denied)
        creds = pb_auth.pull_credentials(self._auth())
        assert creds["error"].startswith("HTTP 403") and not creds["cached"]
        assert not pb_api.CACHE_FILE.exists()

    def test_other_pocketbase_is_not_cached(self, monkeypatch):
        monkeypatch.setattr(pb_api, "fetch_secrets", lambda base, token: dict(SECRETS))
        creds = pb_auth.pull_credentials(self._auth("https://pb-lain.example"))
        assert creds["keys"] and not creds["cached"] and not pb_api.CACHE_FILE.exists()


class TestLoginMode:
    def test_default_web(self):
        assert pb_auth.login_mode() == "web"

    def test_ssh_session_uses_cli(self, monkeypatch):
        monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 5000 10.0.0.2 22")
        assert pb_auth.login_mode() == "cli"
        assert pb_auth.login_mode(web=True) == "web"

    def test_env_override_and_flag_wins(self, monkeypatch):
        monkeypatch.setenv("BQ_LOGIN_MODE", "cli")
        assert pb_auth.login_mode() == "cli"
        assert pb_auth.login_mode(web=True) == "web"
        monkeypatch.setenv("BQ_LOGIN_MODE", "web")
        monkeypatch.setenv("SSH_TTY", "/dev/ttys001")
        assert pb_auth.login_mode() == "web"
        assert pb_auth.login_mode(cli=True) == "cli"


class TestCliLogin:
    @pytest.fixture(autouse=True)
    def env(self, monkeypatch):
        monkeypatch.setattr("build_q.config.ENV_FILE", pb_api.CONFIG_DIR / "nope.env")
        monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(pb_api, "fetch_secrets", lambda base, token: dict(SECRETS))

    @staticmethod
    def _no_sso(monkeypatch):
        assert not hasattr(pb_auth, "login_sso")  # jalur SSO dihapus (v0.2.10)

    @staticmethod
    def _no_prompt(monkeypatch):
        monkeypatch.setattr(pb_auth, "prompt_password_login",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("prompt terminal")))

    @staticmethod
    def _web_ok(monkeypatch, calls):
        """login_web palsu: simpan sesi + ambil credential seperti halaman web sungguhan."""
        def fake(base, email="", *, open_browser=True):
            calls.append((base, email, open_browser))
            auth = pb_api.save_auth(base, _jwt(int(time.time()) + 5 * 86400), REC, method="password")
            return auth, pb_auth.pull_credentials(auth)
        monkeypatch.setattr(pb_auth, "login_web", fake)

    @staticmethod
    def _password_ok(monkeypatch, calls, reject=0):
        """login_password palsu: tolak `reject` kali pertama (HTTP 400), lalu sukses."""
        def fake(base, email, password):
            calls.append((base, email, password))
            if len(calls) <= reject:
                raise pb_api.PBAPIError("HTTP 400: Failed to authenticate.")
            return pb_api.save_auth(base, _jwt(int(time.time()) + 5 * 86400), REC, method="password")
        monkeypatch.setattr(pb_auth, "login_password", fake)

    # ── default: halaman login web ──
    def test_default_opens_web_login_and_pulls_credentials(self, monkeypatch, capsys):
        self._no_sso(monkeypatch)
        self._no_prompt(monkeypatch)
        calls = []
        self._web_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--email", "a@qoin.id"]) == 0
        assert calls == [(BASE, "a@qoin.id", True)]
        out = capsys.readouterr().out
        assert "Login berhasil" in out and "WIB" in out
        assert "Credential: 4 key diambil" in out and "GITHUB_TOKEN ✅" in out
        assert "ghp_x" not in out  # isi credential tidak pernah dicetak
        assert json.loads(pb_api.CACHE_FILE.read_text())["secrets"] == SECRETS

    def test_web_login_works_without_tty(self, monkeypatch):
        monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)
        self._no_prompt(monkeypatch)
        calls = []
        self._web_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--no-browser"]) == 0
        assert calls == [(BASE, "", False)]

    def test_missing_required_key_is_reported(self, monkeypatch, capsys):
        monkeypatch.setattr(pb_api, "fetch_secrets", lambda base, token: {"GITHUB_TOKEN": "x"})
        self._web_ok(monkeypatch, [])
        assert pb_auth.cli_main(["login"]) == 0
        out = capsys.readouterr().out
        assert "DOCKERHUB_TOKEN ⚠️ belum ada" in out and "collection `secrets`" in out

    def test_web_rejected_three_times_shows_reset_hint(self, monkeypatch, capsys):
        def rejected(base, email="", *, open_browser=True):
            raise pb_api.PBAPIError("HTTP 400: email/password ditolak 3x")
        monkeypatch.setattr(pb_auth, "login_web", rejected)
        assert pb_auth.cli_main(["login"]) == 1
        assert "bq auth user-passwd" in capsys.readouterr().err

    def test_ssh_session_falls_back_to_terminal_prompt(self, monkeypatch, capsys):
        monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 5000 10.0.0.2 22")
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: "pw")
        calls = []
        self._password_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--email", "dev@qoin.id"]) == 0
        assert calls == [(BASE, "dev@qoin.id", "pw")]
        assert "Sesi SSH terdeteksi" in capsys.readouterr().err

    def test_web_flag_beats_ssh_detection(self, monkeypatch):
        monkeypatch.setenv("SSH_TTY", "/dev/ttys001")
        self._no_prompt(monkeypatch)
        calls = []
        self._web_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--web"]) == 0 and calls

    # ── --cli: prompt di terminal ──
    def test_cli_prompts_email_password_and_pulls_credentials(self, monkeypatch, capsys):
        # sesi lama kedaluwarsa tetap memberi default email
        pb_api.save_auth(BASE, _jwt(int(time.time()) - 60), REC, method="oidc")
        self._no_sso(monkeypatch)
        prompts = []
        monkeypatch.setattr(pb_auth, "_prompt", lambda text: prompts.append(text) or "")
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: "pw")
        calls = []
        self._password_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--cli"]) == 0
        assert prompts == ["Email [dev@qoin.id]: "]
        assert calls == [(BASE, "dev@qoin.id", "pw")]
        assert pb_api.read_auth()["method"] == "password"
        out = capsys.readouterr()
        assert "Login berhasil" in out.out and "Login email/password" in out.err
        assert "Credential: 4 key diambil" in out.out

    def test_legacy_password_flag_means_cli(self, monkeypatch):
        self._no_sso(monkeypatch)
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: "pw")
        calls = []
        self._password_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--password", "--email", "a@qoin.id"]) == 0
        assert calls == [(BASE, "a@qoin.id", "pw")]

    def test_cli_and_web_are_exclusive(self, capsys):
        with pytest.raises(SystemExit):
            pb_auth.cli_main(["login", "--cli", "--web"])

    def test_wrong_password_retries_then_succeeds(self, monkeypatch, capsys):
        self._no_sso(monkeypatch)
        pw = iter(["salah", "benar"])
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: next(pw))
        calls = []
        self._password_ok(monkeypatch, calls, reject=1)
        assert pb_auth.cli_main(["login", "--cli", "--email", "dev@qoin.id"]) == 0
        assert [c[2] for c in calls] == ["salah", "benar"]
        assert "ditolak (1/3)" in capsys.readouterr().err

    def test_three_rejections_stop_with_reset_hint(self, monkeypatch, capsys):
        self._no_sso(monkeypatch)
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: "salah")
        calls = []
        self._password_ok(monkeypatch, calls, reject=99)
        assert pb_auth.cli_main(["login", "--cli", "--email", "dev@qoin.id"]) == 1
        assert len(calls) == pb_auth.MAX_PASSWORD_ATTEMPTS
        err = capsys.readouterr().err
        assert "bq auth user-passwd" in err and "belum punya password" in err
        assert pb_api.read_auth() is None

    def test_empty_password_aborts_without_request(self, monkeypatch, capsys):
        self._no_sso(monkeypatch)
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: "")
        calls = []
        self._password_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--cli", "--email", "dev@qoin.id"]) == 1
        assert calls == [] and "password kosong" in capsys.readouterr().err

    def test_cli_non_tty_never_prompts(self, monkeypatch, capsys):
        monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)
        self._no_sso(monkeypatch)
        self._no_prompt(monkeypatch)
        assert pb_auth.cli_main(["login", "--cli"]) == 1
        assert "terminal interaktif" in capsys.readouterr().err

    # ── --sso / --provider: SSO dihapus, ditolak dengan pesan (Dex nonaktif) ──
    @pytest.mark.parametrize("argv", [["login", "--sso"], ["login", "--provider", "oidc"],
                                      ["login", "--sso", "--cli"]])
    def test_sso_flags_rejected_without_network(self, monkeypatch, capsys, argv):
        monkeypatch.setattr(pb_auth, "interactive_login",
                            lambda *a, **k: pytest.fail("login tidak boleh jalan"))
        assert pb_auth.cli_main(argv) == 2
        err = capsys.readouterr().err
        assert "SSO PocketBase sudah dihapus" in err and "email/password" in err

    def test_sso_flags_hidden_from_help(self, capsys):
        with pytest.raises(SystemExit):
            pb_auth.cli_main(["login", "--help"])
        out = capsys.readouterr().out
        assert "--sso" not in out and "--provider" not in out

    def test_reset_password_posts_email(self, monkeypatch, capsys):
        posted = []
        monkeypatch.setattr(pb_api, "_http_json",
                            lambda method, url, body=None, headers=None, timeout=10:
                            posted.append((method, url, body)) or {})
        assert pb_auth.cli_main(["reset-password", "--email", "dev@qoin.id"]) == 0
        assert posted == [("POST", f"{BASE}/api/collections/devops_users/request-password-reset",
                           {"email": "dev@qoin.id"})]
        out = capsys.readouterr().out
        assert "SMTP" in out and "bq auth user-passwd --email dev@qoin.id" in out
