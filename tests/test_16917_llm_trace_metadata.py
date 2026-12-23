"""#16917 item 2 — metadata-only LLM request trace mode.

Asserted at the wire/disk boundary: in ``metadata`` mode a trace row keeps
provider, model, tokens, cache hits, latency and status, and the prompt, the
reply and the error message never reach the stored file (0 bodies). The
preview list never exposes bodies; the detail fetch does only when ``full``
mode captured them. Default (unset) stores nothing.
"""
from __future__ import annotations

import json

import pytest
import requests

from tortoise import llm_trace
from tortoise.model_adapters import OpenRouterModel


class _Resp:
    def raise_for_status(self):
        pass

    def json(self):
        return {
            "choices": [{"message": {"content": "SENTINEL-REPLY-TEXT"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 21, "completion_tokens": 9,
                      "prompt_cache_hit_tokens": 4},
        }


def _stub_post(monkeypatch, *, fail: bool = False):
    def fake(self_or_url, *args, **kwargs):
        if fail:
            raise RuntimeError("SENTINEL-ERROR-TEXT")
        return _Resp()

    monkeypatch.setattr(requests.Session, "post", fake)


@pytest.fixture(autouse=True)
def _clean_trace(monkeypatch, tmp_path):
    llm_trace.reset_for_tests()
    monkeypatch.delenv("TORTOISE_LLM_TRACE", raising=False)
    monkeypatch.setenv("TORTOISE_LLM_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    yield
    llm_trace.reset_for_tests()


def test_trace_mode_parses_closed_modes_and_fails_closed(monkeypatch):
    monkeypatch.delenv("TORTOISE_LLM_TRACE", raising=False)
    assert llm_trace.trace_mode() == "off"

    for raw in ("metadata", " METADATA ", "full", "Full"):
        monkeypatch.setenv("TORTOISE_LLM_TRACE", raw)
        assert llm_trace.trace_mode() == raw.strip().lower(), raw

    for raw in ("", "off", "0", "false", "no", "FALSE", " off ",
                "1", "true", "yes", "on", "garbage"):
        monkeypatch.setenv("TORTOISE_LLM_TRACE", raw)
        assert llm_trace.trace_mode() == "off", raw


def test_trace_off_by_default_stores_nothing(monkeypatch, tmp_path):
    _stub_post(monkeypatch)
    OpenRouterModel("m").complete(system="s", user="u")
    assert llm_trace.list_traces() == []
    assert not (tmp_path / "trace.jsonl").exists()


def test_metadata_mode_keeps_usage_and_zero_prompt_or_reply(monkeypatch,
                                                            tmp_path):
    monkeypatch.setenv("TORTOISE_LLM_TRACE", "metadata")
    _stub_post(monkeypatch)
    OpenRouterModel("deepseek/deepseek-v4-flash").complete(
        system="SENTINEL-SYSTEM", user="SENTINEL-USER")

    llm_trace.flush()
    path = tmp_path / "trace.jsonl"
    raw = path.read_text(encoding="utf-8")
    assert "SENTINEL" not in raw

    [preview] = llm_trace.list_traces()
    assert "input" not in preview and "output" not in preview
    assert preview["provider"] == "openrouter"
    assert preview["model"] == "deepseek/deepseek-v4-flash"
    assert preview["status"] == "success"
    assert (preview["prompt_tokens"], preview["completion_tokens"],
            preview["cached_tokens"], preview["total_tokens"]) == (21, 9, 4, 30)
    assert preview["duration_ms"] is not None and preview["duration_ms"] >= 0

    detail = llm_trace.get_trace(preview["id"])
    assert detail is not None
    assert "input" not in detail and "output" not in detail
    assert "SENTINEL" not in json.dumps(detail)


def test_metadata_mode_drops_error_message_but_keeps_class(monkeypatch,
                                                           tmp_path):
    monkeypatch.setenv("TORTOISE_LLM_TRACE", "metadata")
    _stub_post(monkeypatch, fail=True)
    with pytest.raises(RuntimeError):
        OpenRouterModel("m").complete(system="SENTINEL-SYSTEM",
                                      user="SENTINEL-USER")
    llm_trace.flush()
    raw = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    assert "SENTINEL" not in raw
    [preview] = llm_trace.list_traces()
    assert (preview["status"], preview["error_type"]) == ("error", "RuntimeError")


def test_full_mode_bodies_only_in_detail_fetch(monkeypatch):
    monkeypatch.setenv("TORTOISE_LLM_TRACE", "full")
    _stub_post(monkeypatch)
    OpenRouterModel("m").complete(system="SENTINEL-SYSTEM",
                                  user="SENTINEL-USER")

    [preview] = llm_trace.list_traces()
    assert "SENTINEL" not in json.dumps(preview)
    assert "input" not in preview and "output" not in preview

    detail = llm_trace.get_trace(preview["id"])
    assert detail is not None
    assert detail["input"] == {"system": "SENTINEL-SYSTEM",
                               "user": "SENTINEL-USER"}
    assert detail["output"] == "SENTINEL-REPLY-TEXT"


def test_list_traces_limit_zero_returns_no_rows(monkeypatch):
    monkeypatch.setenv("TORTOISE_LLM_TRACE", "metadata")
    _stub_post(monkeypatch)
    OpenRouterModel("m").complete(system="s", user="u")
    OpenRouterModel("m").complete(system="s", user="u")

    assert llm_trace.list_traces(limit=0) == []
    assert len(llm_trace.list_traces(limit=1)) == 1
    assert llm_trace.list_traces(limit=None) != []


def test_failed_flush_reports_zero_written_and_counts_dropped(
        monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_LLM_TRACE", "metadata")
    # A directory as the trace path makes the append fail with IsADirectoryError.
    monkeypatch.setenv("TORTOISE_LLM_TRACE_PATH", str(tmp_path))
    llm_trace.record_call(
        OpenRouterModel("m"), started=0.0, system="s", user="u", reply="r")

    assert llm_trace.flush() == 0
    assert llm_trace.dropped_count() == 1
