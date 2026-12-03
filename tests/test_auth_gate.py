"""Tests for broker token expiry detection and API auth gating."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from unittest.mock import MagicMock, patch

from backend.journal import dhan as jdhan
from backend.sources.base import AuthRequired
from backend.sources.dhan import DhanDataSource


def _make_jwt(exp_offset: int) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    payload = json.dumps({"dhanClientId": "1101613684", "exp": int(time.time()) + exp_offset}).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


def test_dhan_expired_jwt_marks_disconnected():
    jdhan._invalidate_tok_cache()
    expired_tok = _make_jwt(-3600)
    with patch("backend.journal.dhan.get_creds", return_value=("1101613684", expired_tok)):
        assert jdhan.is_connected() is False
        assert DhanDataSource().needs_login() is True


def test_dhan_401_profile_marks_disconnected():
    jdhan._invalidate_tok_cache()
    valid_jwt = _make_jwt(3600)
    resp = MagicMock(status_code=401, text='{"errorCode":"DH-901","errorMessage":"Invalid Token"}')
    with patch("backend.journal.dhan.get_creds", return_value=("1101613684", valid_jwt)), \
         patch("backend.journal.dhan.requests.get", return_value=resp):
        assert jdhan.is_connected() is False
        assert DhanDataSource().needs_login() is True


def test_api_profile_and_gate_block_when_expired(tmp_path, monkeypatch):
    from backend.journal import store as jstore
    prev_src = jstore.get_active_source()
    monkeypatch.setattr(jstore, "_DB_PATH", tmp_path / "auth_gate.db")
    jstore.init()
    try:
        from backend import app as app_mod

        class _ExpiredSrc:
            name = "dhan"

            def needs_login(self):
                return True

            def get_profile(self):
                raise AuthRequired("expired")

        with patch.object(app_mod, "_source", _ExpiredSrc()), \
             patch("backend.journal.dhan.get_creds", return_value=("1101613684", "tok")):
            prof = app_mod.api_profile()
            assert prof["logged_in"] is False
            assert prof["token_expired"] is True

            async def _call_next(_req):
                raise AssertionError("call_next must not run for gated /api route")

            req_overview = MagicMock()
            req_overview.url.path = "/api/journal/overview"
            req_overview.cookies = {}
            r_blk = asyncio.run(app_mod._gate_and_cache(req_overview, _call_next))
            assert r_blk.status_code == 401
            assert json.loads(r_blk.body)["detail"] == "login_required"

            called = {"ok": False}

            async def _allow_next(_req):
                called["ok"] = True
                return MagicMock(headers={})

            req_cfg = MagicMock()
            req_cfg.url.path = "/api/config"
            req_cfg.cookies = {}
            asyncio.run(app_mod._gate_and_cache(req_cfg, _allow_next))
            assert called["ok"] is True
    finally:
        jstore.set_active_source(prev_src)
