"""The client retries what a flaky link or a busy gateway causes, and nothing else."""

import io
import json
import urllib.error

import llm
import pytest

OK = json.dumps({"choices": [{"message": {"content": '{"rows": []}'}}]}).encode()


def _http(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b""))


def _client(monkeypatch, outcomes):
    calls, waits = [], []

    def urlopen(req, timeout):
        calls.append(req)
        out = outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return io.BytesIO(out)

    monkeypatch.setattr(llm.urllib.request, "urlopen", urlopen)
    return llm.OpenAICompatible("http://gw/v1", "m", sleep=waits.append), calls, waits


@pytest.mark.parametrize("first", [_http(408), _http(503), urllib.error.URLError("dns"),
                                   TimeoutError()])
def test_transient_failure_is_retried(monkeypatch, first):
    client, calls, waits = _client(monkeypatch, [first, OK])
    assert client("s", "u") == '{"rows": []}'
    assert len(calls) == 2 and waits == [5.0]


def test_gives_up_after_the_last_attempt(monkeypatch):
    client, calls, waits = _client(monkeypatch, [_http(408)] * 3)
    with pytest.raises(urllib.error.HTTPError):
        client("s", "u")
    assert len(calls) == 3 and waits == [5.0, 10.0]


def test_client_error_is_not_retried(monkeypatch):
    client, calls, _ = _client(monkeypatch, [_http(400)])
    with pytest.raises(urllib.error.HTTPError):
        client("s", "u")
    assert len(calls) == 1


def test_request_caps_reply_length(monkeypatch):
    client, calls, _ = _client(monkeypatch, [OK])
    client("s", "u")
    assert json.loads(calls[0].data)["max_tokens"] == llm.MAX_TOKENS


def test_truncated_reply_raises_and_is_not_retried(monkeypatch):
    cut = json.dumps({"choices": [{"finish_reason": "length",
                                   "message": {"content": '{"rows": [{"sym'}}]}).encode()
    client, calls, waits = _client(monkeypatch, [cut, OK])
    with pytest.raises(llm.ReplyTruncated):
        client("s", "u")
    assert len(calls) == 1 and waits == []


def test_no_call_starts_without_room_for_it_in_the_run_budget(monkeypatch):
    client, calls, _ = _client(monkeypatch, [OK])
    client.remaining = lambda: llm.CALL_RESERVE_SECONDS - 1
    with pytest.raises(llm.RunBudgetSpent):
        client("s", "u")
    assert calls == []


def test_a_retry_is_not_started_once_the_budget_runs_low(monkeypatch):
    client, calls, _ = _client(monkeypatch, [_http(408), OK])
    left = iter([1000.0, 10.0])
    client.remaining = lambda: next(left)
    with pytest.raises(llm.RunBudgetSpent):
        client("s", "u")
    assert len(calls) == 1
