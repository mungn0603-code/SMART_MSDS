"""Unit tests for src/llm.py retry behavior and cross-platform CA bundle handling."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import llm as L  # noqa: E402


class _DummyResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None


def test_chat_retries_on_urlerror_and_timeout(monkeypatch):
    monkeypatch.setenv("UPSTAGE_API_KEY", "test-key")
    attempts = []

    def fake_urlopen(req, timeout=180):
        attempts.append(timeout)
        if len(attempts) == 1:
            raise urllib.error.URLError("temporary dns failure")
        if len(attempts) == 2:
            raise TimeoutError("timed out")
        return _DummyResp({"choices": [{"message": {"content": "ok"}}]})

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), mock.patch("time.sleep") as sleep_mock:
        res = L.chat([{"role": "user", "content": "hi"}])

    assert res["choices"][0]["message"]["content"] == "ok"
    assert len(attempts) == 3
    assert sleep_mock.call_count == 2


def test_chat_retries_on_429_and_does_not_retry_400(monkeypatch):
    monkeypatch.setenv("UPSTAGE_API_KEY", "test-key")
    err_429 = urllib.error.HTTPError(L.INVOKE_URL, 429, "Too Many Requests", {"Retry-After": "1"}, io.BytesIO(b""))
    calls = {"n": 0}

    def fake_urlopen(req, timeout=180):
        calls["n"] += 1
        if calls["n"] == 1:
            raise err_429
        return _DummyResp({"choices": [{"message": {"content": "recovered"}}]})

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), mock.patch("time.sleep") as sleep_mock:
        res = L.chat([{"role": "user", "content": "hi"}])
    assert res["choices"][0]["message"]["content"] == "recovered"
    assert sleep_mock.call_count == 1

    err_400 = urllib.error.HTTPError(L.INVOKE_URL, 400, "Bad Request", {}, io.BytesIO(b""))
    with mock.patch("urllib.request.urlopen", side_effect=err_400), mock.patch("time.sleep") as sleep_mock2:
        with pytest.raises(urllib.error.HTTPError):
            L.chat([{"role": "user", "content": "hi"}])
    assert sleep_mock2.call_count == 0


def test_ensure_ca_bundle_noop_on_non_windows(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    L._ensure_ca_bundle()
    assert "SSL_CERT_FILE" not in L.os.environ
