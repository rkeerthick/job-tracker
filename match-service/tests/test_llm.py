"""llm.call_groq with a fake httpx.post: no network, no real key."""
import logging

import httpx
import pytest

import llm

KEY = "gsk_test_key_do_not_leak_1234567890"
MESSAGES = [{"role": "system", "content": "You compare resumes."}, {"role": "user", "content": "SECRET RESUME TEXT"}]
GOOD = '{"score": 50, "matched_skills": ["React"], "missing_skills": ["Docker"], "suggestion": "ok"}'


def groq_reply(content=GOOD, finish_reason="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY)


def fake_post(monkeypatch, response=None, exc=None):
    """Replace httpx.post; returns the list of calls (url, kwargs) it received."""
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if exc:
            raise exc
        return response

    monkeypatch.setattr(llm.httpx, "post", post)
    return calls


def test_returns_the_model_content_untouched(monkeypatch):
    fake_post(monkeypatch, httpx.Response(200, json=groq_reply()))
    assert llm.call_groq(MESSAGES) == GOOD


def test_request_is_strict_json_schema_with_timeout_30_and_auth(monkeypatch):
    calls = fake_post(monkeypatch, httpx.Response(200, json=groq_reply()))
    llm.call_groq(MESSAGES)
    url, kw = calls[0]
    assert url == "https://api.groq.com/openai/v1/chat/completions"
    assert kw["timeout"] == 30
    assert kw["headers"]["Authorization"] == f"Bearer {KEY}"
    body = kw["json"]
    assert body["model"] == "openai/gpt-oss-120b" and body["temperature"] == 0
    assert body["messages"] == MESSAGES
    assert body["max_completion_tokens"] == llm.MAX_COMPLETION_TOKENS
    rf = body["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    schema = rf["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert sorted(schema["required"]) == ["matched_skills", "missing_skills", "score", "suggestion"]
    assert "minimum" not in str(schema) and "title" not in str(schema)  # keywords strict mode may reject


def test_missing_key_is_an_error_before_any_request(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")
    calls = fake_post(monkeypatch, httpx.Response(200, json=groq_reply()))
    with pytest.raises(llm.LLMError, match="GROQ_API_KEY"):
        llm.call_groq(MESSAGES)
    assert calls == []


def test_finish_reason_length_is_an_error_even_with_content(monkeypatch):
    # The reasoning-model gotcha: the answer is cut off mid-JSON.
    fake_post(monkeypatch, httpx.Response(200, json=groq_reply(content='{"score": 5', finish_reason="length")))
    with pytest.raises(llm.LLMError, match="cut off"):
        llm.call_groq(MESSAGES)


@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_upstream_error_body_is_logged_but_never_raised(monkeypatch, caplog, status):
    body = "upstream said: failed_generation SECRET RESUME TEXT and key " + KEY
    fake_post(monkeypatch, httpx.Response(status, text=body))
    with caplog.at_level(logging.ERROR, logger="match.llm"):
        with pytest.raises(llm.LLMError) as err:
            llm.call_groq(MESSAGES)
    assert err.value.status == status
    shown = str(err.value)
    assert "SECRET RESUME TEXT" not in shown and "failed_generation" not in shown and KEY not in shown
    assert str(status) in shown  # the status code is safe and useful
    assert f"HTTP {status}" in caplog.text and "failed_generation" in caplog.text  # the body IS in the log


def test_logged_body_is_truncated(monkeypatch, caplog):
    fake_post(monkeypatch, httpx.Response(400, text="x" * 5000))
    with caplog.at_level(logging.ERROR, logger="match.llm"):
        with pytest.raises(llm.LLMError):
            llm.call_groq(MESSAGES)
    assert len(caplog.text) < 1000


def test_timeout_and_network_errors_become_safe_errors(monkeypatch, caplog):
    fake_post(monkeypatch, exc=httpx.ReadTimeout("timed out"))
    with pytest.raises(llm.LLMError, match="too long"):
        llm.call_groq(MESSAGES)
    fake_post(monkeypatch, exc=httpx.ConnectError("boom https://api.groq.com"))
    with caplog.at_level(logging.ERROR, logger="match.llm"):
        with pytest.raises(llm.LLMError, match="Could not reach"):
            llm.call_groq(MESSAGES)
    assert KEY not in caplog.text


@pytest.mark.parametrize("payload", [{}, {"choices": []}, {"choices": [{}]}, {"choices": [{"message": {}}]}, ["not", "a", "dict"]])
def test_unexpected_shapes_are_errors(monkeypatch, payload):
    fake_post(monkeypatch, httpx.Response(200, json=payload))
    with pytest.raises(llm.LLMError):
        llm.call_groq(MESSAGES)


def test_not_json_at_all_is_an_error(monkeypatch):
    fake_post(monkeypatch, httpx.Response(200, text="<html>gateway</html>"))
    with pytest.raises(llm.LLMError, match="unexpected"):
        llm.call_groq(MESSAGES)


@pytest.mark.parametrize("content", ["", None])
def test_empty_content_is_an_error(monkeypatch, content):
    fake_post(monkeypatch, httpx.Response(200, json=groq_reply(content=content)))
    with pytest.raises(llm.LLMError, match="no content"):
        llm.call_groq(MESSAGES)


def test_the_key_is_never_in_any_error_message(monkeypatch):
    for resp in [httpx.Response(401, text=KEY), httpx.Response(200, json=groq_reply(finish_reason="length"))]:
        fake_post(monkeypatch, resp)
        with pytest.raises(llm.LLMError) as err:
            llm.call_groq(MESSAGES)
        assert KEY not in str(err.value)


def test_json_validate_failed_400_says_the_answer_was_incomplete(monkeypatch, caplog):
    # What Groq really returned for a too-small token cap (verified live): HTTP 400, code json_validate_failed.
    body = '{"error":{"message":"Failed to validate JSON. See failed_generation","type":"invalid_request_error","code":"json_validate_failed","failed_generation":"SECRET RESUME TEXT"}}'
    fake_post(monkeypatch, httpx.Response(400, text=body))
    with caplog.at_level(logging.ERROR, logger="match.llm"):
        with pytest.raises(llm.LLMError) as err:
            llm.call_groq(MESSAGES)
    assert err.value.status == 400
    assert "complete" in str(err.value) and "SECRET RESUME TEXT" not in str(err.value)
    assert "json_validate_failed" in caplog.text  # still in the log for debugging


def test_other_400s_stay_generic(monkeypatch):
    fake_post(monkeypatch, httpx.Response(400, text='{"error":{"code":"something_else","message":"x"}}'))
    with pytest.raises(llm.LLMError, match="HTTP 400"):
        llm.call_groq(MESSAGES)
    fake_post(monkeypatch, httpx.Response(400, text="not json"))
    with pytest.raises(llm.LLMError, match="HTTP 400"):
        llm.call_groq(MESSAGES)
