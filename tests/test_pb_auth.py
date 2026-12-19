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


class TestLoginSSO:
    PROVIDER = {"name": "oidc", "displayName": "GitHub (Dex)", "codeVerifier": "ver",
                "authURL": "https://dex/auth?client_id=pocketbase&state=old&redirect_uri="}

    def _run(self, monkeypatch, oauth_msg):
        posted, opened = [], []
        token = _jwt(int(time.time()) + 5 * 86400)

        def fake_http(method, url, body=None, headers=None, timeout=10):
            if url.endswith("/auth-methods"):
                return {"oauth2": {"providers": [self.PROVIDER]}}
            posted.append((url, body))
            if url.endswith("/auth-with-oauth2"):
                return {"token": token, "record": REC}
            return {}

        def fake_reader(base, events, stop):
            events.put(("PB_CONNECT", json.dumps({"clientId": "cid123"})))
            events.put(("@oauth2", json.dumps(oauth_msg)))

        monkeypatch.setattr(pb_api, "_http_json", fake_http)
        monkeypatch.setattr(pb_auth, "_realtime_reader", fake_reader)
        monkeypatch.setattr(pb_auth, "_probe_auth_url", lambda url: None)
        monkeypatch.setattr(pb_auth.webbrowser, "open", opened.append)
        return pb_auth.login_sso(BASE), posted, opened, token

    def test_success_saves_token(self, monkeypatch):
        auth, posted, opened, token = self._run(monkeypatch, {"state": "cid123", "code": "c0de"})
        assert auth["token"] == token and pb_api.read_auth()["record"]["email"] == "dev@qoin.id"
        assert posted[0] == (f"{BASE}/api/realtime", {"clientId": "cid123", "subscriptions": ["@oauth2"]})
        url, body = posted[1]
        assert url.endswith("/collections/devops_users/auth-with-oauth2")
        assert body == {"provider": "oidc", "code": "c0de", "codeVerifier": "ver",
                        "redirectURL": f"{BASE}/api/oauth2-redirect", "createData": {"role": "view"}}
        assert "state=cid123" in opened[0] and "oauth2-redirect" in opened[0]

    def test_state_mismatch_rejected(self, monkeypatch):
        with pytest.raises(pb_api.PBAPIError, match="state"):
            self._run(monkeypatch, {"state": "lain", "code": "c0de"})
        assert pb_api.read_auth() is None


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


# ── Provider SSO mati (Dex ArgoCD dinonaktifkan 2026-11/12) ─────────────

DEX = {"name": "oidc", "displayName": "GitHub (Dex)", "codeVerifier": "v1",
       "authURL": "https://cicd/argocd/api/dex/auth?client_id=pocketbase&redirect_uri="}
GH = {"name": "github", "displayName": "GitHub", "codeVerifier": "v2",
      "authURL": "https://github.com/login/oauth/authorize?client_id=x&redirect_uri="}


def _methods(monkeypatch, providers):
    def fake(method, url, body=None, headers=None, timeout=10):
        assert url.endswith("/auth-methods"), url
        return {"oauth2": {"providers": providers}}
    monkeypatch.setattr(pb_api, "_http_json", fake)


class TestPickProvider:
    def test_dead_dex_raises_before_realtime_and_browser(self, monkeypatch):
        _methods(monkeypatch, [DEX])
        probed = []
        monkeypatch.setattr(pb_auth, "_probe_auth_url", lambda url: probed.append(url) or "HTTP 404")
        monkeypatch.setattr(pb_auth, "_realtime_reader",
                            lambda *a: (_ for _ in ()).throw(AssertionError("realtime dibuka")))
        monkeypatch.setattr(pb_auth.webbrowser, "open",
                            lambda *a: (_ for _ in ()).throw(AssertionError("browser dibuka")))
        with pytest.raises(pb_auth.SSOUnavailable, match=r"GitHub \(Dex\) → HTTP 404"):
            pb_auth.login_sso(BASE)
        assert "redirect_uri=https%3A%2F%2Fpb.example%2Fdevops%2Fapi%2Foauth2-redirect" in probed[0]

    def test_skips_dead_oidc_and_uses_next_provider(self, monkeypatch):
        _methods(monkeypatch, [GH, DEX])
        seen = []

        def probe(url):
            seen.append(url)
            return "HTTP 404" if "/dex/" in url else None
        monkeypatch.setattr(pb_auth, "_probe_auth_url", probe)
        assert pb_auth._pick_provider(BASE, "devops_users")["name"] == "github"
        assert "/dex/" in seen[0]  # oidc tetap dicoba lebih dulu

    def test_wanted_provider_missing(self, monkeypatch):
        _methods(monkeypatch, [DEX])
        with pytest.raises(pb_auth.SSOUnavailable, match="'github' tidak ada"):
            pb_auth._pick_provider(BASE, "devops_users", "github")

    def test_no_providers(self, monkeypatch):
        _methods(monkeypatch, [])
        with pytest.raises(pb_auth.SSOUnavailable, match="tidak punya provider"):
            pb_auth._pick_provider(BASE, "devops_users")


class TestProbeAuthURL:
    """Server HTTP lokal sungguhan: redirect tidak diikuti, 4xx = provider mati."""

    @pytest.fixture
    def server(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                code = int(self.path.strip("/").split("?")[0] or 200)
                self.send_response(code)
                if code in (301, 302):
                    self.send_header("Location", "http://127.0.0.1:1/never")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_port}"
        srv.shutdown()

    @pytest.mark.parametrize("code,expected", [(200, None), (302, None),
                                               (404, "HTTP 404"), (400, "HTTP 400"), (502, "HTTP 502")])
    def test_status(self, server, code, expected):
        assert pb_auth._probe_auth_url(f"{server}/{code}?state=probe") == expected

    def test_unreachable(self):
        assert pb_auth._probe_auth_url("http://127.0.0.1:1/auth").startswith("tidak terjangkau")


SECRETS = {"GITHUB_TOKEN": "ghp_x", "DOCKERHUB_USER": "u", "DOCKERHUB_TOKEN": "t", "EXTRA": "1"}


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
        monkeypatch.setattr(pb_auth, "login_sso",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("SSO dipanggil")))

    @staticmethod
    def _sso_down(monkeypatch):
        def down(*a, **k):
            raise pb_auth.SSOUnavailable("SSO tidak tersedia: GitHub (Dex) → HTTP 404")
        monkeypatch.setattr(pb_auth, "login_sso", down)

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
        assert "bq auth reset-password" in capsys.readouterr().err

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
        assert "bq auth reset-password" in err and "belum punya password" in err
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

    # ── --sso ──
    def test_sso_unavailable_falls_back_to_web(self, monkeypatch, capsys):
        self._sso_down(monkeypatch)
        calls = []
        self._web_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--sso"]) == 0
        assert calls and "Beralih ke login web" in capsys.readouterr().err

    def test_sso_unavailable_with_cli_falls_back_to_password(self, monkeypatch, capsys):
        self._sso_down(monkeypatch)
        monkeypatch.setattr(pb_auth.getpass, "getpass", lambda prompt, stream=None: "pw")
        calls = []
        self._password_ok(monkeypatch, calls)
        assert pb_auth.cli_main(["login", "--sso", "--cli", "--email", "dev@qoin.id"]) == 0
        assert calls and "Beralih ke login email/password" in capsys.readouterr().err

    def test_sso_unavailable_cli_non_tty_stops_with_hint(self, monkeypatch, capsys):
        monkeypatch.setattr(pb_auth.sys.stdin, "isatty", lambda: False)
        self._sso_down(monkeypatch)
        assert pb_auth.cli_main(["login", "--sso", "--cli"]) == 1
        assert "`bq auth login`" in capsys.readouterr().err

    def test_sso_success_also_pulls_credentials(self, monkeypatch, capsys):
        monkeypatch.setattr(pb_auth, "login_sso", lambda *a, **k: pb_api.save_auth(
            BASE, _jwt(int(time.time()) + 5 * 86400), REC, method="oidc"))
        assert pb_auth.cli_main(["login", "--sso"]) == 0
        assert "Credential: 4 key diambil" in capsys.readouterr().out

    def test_reset_password_posts_email(self, monkeypatch, capsys):
        posted = []
        monkeypatch.setattr(pb_api, "_http_json",
                            lambda method, url, body=None, headers=None, timeout=10:
                            posted.append((method, url, body)) or {})
        assert pb_auth.cli_main(["reset-password", "--email", "dev@qoin.id"]) == 0
        assert posted == [("POST", f"{BASE}/api/collections/devops_users/request-password-reset",
                           {"email": "dev@qoin.id"})]
        assert "Setelah itu: `bq auth login`." in capsys.readouterr().out
