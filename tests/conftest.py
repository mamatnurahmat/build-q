"""Pengaman global: test tidak boleh membuka browser sungguhan atau menunggu login web."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_real_browser_login(monkeypatch):
    from build_q import pb_auth, pb_login_web

    monkeypatch.setattr(pb_login_web, "_open_browser", lambda url: False)

    def unexpected(*a, **k):
        raise AssertionError("pb_auth.login_web dipanggil tanpa di-patch di test")
    monkeypatch.setattr(pb_auth, "login_web", unexpected)
    # PB_EMAIL/PB_PASS developer (mis. dari ~/.zshrc) tidak boleh memicu login env di test.
    for k in ("BQ_LOGIN_MODE", "SSH_CONNECTION", "SSH_TTY",
              "PB_EMAIL", "PB_PASS", "PB_PASSWORD", "BQ_LOGIN_ENV"):
        monkeypatch.delenv(k, raising=False)
