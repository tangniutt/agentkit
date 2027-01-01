"""Issue #114 M6: malformed model responses are model_error, not agentkit crash.

A provider returning garbage (wrong JSON shape or a truncated transport body)
is a model/transport failure.  It must surface as ``ModelError`` and follow the
same classification as invalid JSON / HTTP 500 / connection reset.  Only
agentkit's own bugs may keep the ``crash`` path.

The response-shape tests use the same fake-model harness as
``test_issue86``: a real ``_MinimalOpenAIModel`` whose ``_chat`` method returns
a scripted decoded response.
"""

from __future__ import annotations

import http.client
import http.server
import json
import threading
import urllib.request

import pytest

from conftest import base_env, run_cli, wait_terminal
from agentkit import runner


def _fake_model(response):
    """Existing fake-model pattern from tests/test_issue86.py."""
    model = runner._MinimalOpenAIModel(
        model_name="fake-model",
        api_base="http://127.0.0.1:9",
        api_key="fake-key",
        context_window=4096,
        format_error_template="finish_reason={{ finish_reason }} error={{ error }}",
    )
    model._chat = lambda messages, tools=None: response
    return model


def _raw_model():
    return runner._MinimalOpenAIModel(
        model_name="fake-model",
        api_base="http://127.0.0.1:9",
        api_key="fake-key",
        context_window=4096,
    )


# ---------------------------------------------------------------------------
# (a) type-malformed payloads -> ModelError (then worker reason model_error)
# ---------------------------------------------------------------------------

MALFORMED_QUERY_RESPONSES = [
    pytest.param(
        {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": "not-a-list"}}]},
        id="tool_calls-str",
    ),
    pytest.param(
        {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": {"id": "call_1"}}}]},
        id="tool_calls-dict",
    ),
    pytest.param(
        {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": ["not-an-object"]}}]},
        id="tool_call-item-str",
    ),
    pytest.param({"choices": ["not-an-object"]}, id="choice-str"),
    pytest.param({"choices": [{"message": ["not-an-object"]}]}, id="message-list"),
    pytest.param({"choices": "not-a-list"}, id="choices-str"),
    pytest.param({"unexpected": "no choices key"}, id="choices-missing"),
]


@pytest.mark.parametrize("response", MALFORMED_QUERY_RESPONSES)
def test_type_malformed_response_query_raises_model_error(response):
    model = _fake_model(response)
    with pytest.raises(runner.ModelError) as excinfo:
        model.query([{"role": "user", "content": "do it"}])
    assert runner._is_model_exception(excinfo.value)


MALFORMED_TEXT_RESPONSES = [
    pytest.param({"choices": ["not-an-object"]}, id="choice-str"),
    pytest.param({"choices": [{"message": ["not-an-object"]}]}, id="message-list"),
    pytest.param({"choices": "not-a-list"}, id="choices-str"),
    pytest.param({"unexpected": "no choices key"}, id="choices-missing"),
    pytest.param({"choices": [{"message": {"role": "assistant", "content": [1, 2, 3]}}]}, id="content-list-nondict"),
    pytest.param({"choices": [{"message": {"role": "assistant", "content": "hi"}}], "usage": "x"}, id="usage-str"),
    pytest.param({"choices": [{"delta": {"content": "hi"}}]}, id="delta-style"),
]


@pytest.mark.parametrize("response", MALFORMED_TEXT_RESPONSES)
def test_type_malformed_response_query_text_raises_model_error(response):
    model = _fake_model(response)
    with pytest.raises(runner.ModelError) as excinfo:
        model.query_text([{"role": "user", "content": "do it"}])
    assert runner._is_model_exception(excinfo.value)


MALFORMED_DEEP_QUERY_RESPONSES = [
    pytest.param(
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"id": "call_1", "function": {"name": "bash", "arguments": {"command": "ls"}}}
                        ]
                    }
                }
            ]
        },
        id="function-arguments-dict",
    ),
    pytest.param(
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"id": "call_1", "function": {"name": "bash", "arguments": 7}}
                        ]
                    }
                }
            ]
        },
        id="function-arguments-int",
    ),
    pytest.param(
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"id": "call_1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}
                        ]
                    }
                }
            ],
            "usage": "not-an-object",
        },
        id="usage-str",
    ),
    pytest.param(
        {"choices": [{"delta": {"role": "assistant", "content": "streamed"}}]},
        id="delta-style",
    ),
]


@pytest.mark.parametrize("response", MALFORMED_DEEP_QUERY_RESPONSES)
def test_deeper_malformed_response_query_raises_model_error(response):
    model = _fake_model(response)
    with pytest.raises(runner.ModelError) as excinfo:
        model.query([{"role": "user", "content": "do it"}])
    assert runner._is_model_exception(excinfo.value)


# ---------------------------------------------------------------------------
# (b) transport truncation -> ModelError, same class as connection reset
# ---------------------------------------------------------------------------


class _RaisingResponse:
    def __init__(self, exc):
        self.exc = exc

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        raise self.exc


class _BodyResponse:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def test_incomplete_read_transport_is_model_error(monkeypatch):
    def truncated(*_args, **_kwargs):
        return _RaisingResponse(http.client.IncompleteRead(b'{"choices": [', 100))

    monkeypatch.setattr(urllib.request, "urlopen", truncated)
    with pytest.raises(runner.ModelError) as excinfo:
        _raw_model()._chat([{"role": "user", "content": "hi"}], tools=None)
    assert isinstance(excinfo.value.__cause__, http.client.IncompleteRead)


def test_half_closed_body_mid_json_is_model_error(monkeypatch):
    def half_closed(*_args, **_kwargs):
        return _BodyResponse(b'{"choices": [{"message":')

    monkeypatch.setattr(urllib.request, "urlopen", half_closed)
    with pytest.raises(runner.ModelError) as excinfo:
        _raw_model()._chat([{"role": "user", "content": "hi"}], tools=None)
    assert runner._is_model_exception(excinfo.value)


def test_connection_reset_is_same_model_error_class(monkeypatch):
    def reset(*_args, **_kwargs):
        raise ConnectionResetError("connection reset by peer")

    monkeypatch.setattr(urllib.request, "urlopen", reset)
    with pytest.raises(runner.ModelError) as excinfo:
        _raw_model()._chat([{"role": "user", "content": "hi"}], tools=None)
    assert runner._is_model_exception(excinfo.value)


class _RawModelServer:
    """Serve one scripted chat-completions response body over real HTTP."""

    def __init__(self, body: bytes, *, content_length: int | None = None):
        self.body = body
        self.content_length = len(body) if content_length is None else content_length
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                try:
                    self.rfile.read(length)
                except OSError:
                    pass
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(outer.content_length))
                self.end_headers()
                try:
                    self.wfile.write(outer.body)
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True

            def log_message(self, *_args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _terminal_reason_for_raw_response(tmp_path, repo, body: bytes, *, content_length=None):
    with _RawModelServer(body, content_length=content_length) as srv:
        runs_dir = tmp_path / "runs"
        port = srv.server.server_address[1]
        env = base_env(
            {
                "AGENTKIT_MODEL": "fake-model",
                "AGENTKIT_API_BASE": f"http://127.0.0.1:{port}/v1",
                "AGENTKIT_API_KEY": "fake-key",
                "AGENTKIT_MODEL_CLIENT": "minimal",
            }
        )
        rc, out, raw, err = run_cli(
            [
                "run",
                "start",
                "--repo",
                str(repo),
                "--task",
                "m6 malformed response",
                "--runs-dir",
                str(runs_dir),
            ],
            env=env,
        )
        assert rc == 0, (rc, out, raw, err)
        final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
        return final


E2E_MALFORMED_RESPONSES = [
    pytest.param(
        {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": "not-a-list"}}]},
        id="tool_calls-str",
    ),
    pytest.param({"choices": [{"message": ["not-an-object"]}]}, id="message-list"),
    pytest.param({"choices": "not-a-list"}, id="choices-str"),
]


@pytest.mark.parametrize("response", E2E_MALFORMED_RESPONSES)
def test_malformed_model_response_terminal_reason_is_model_error(tmp_path, repo, response):
    final = _terminal_reason_for_raw_response(
        tmp_path, repo, json.dumps(response).encode("utf-8")
    )
    assert final["state"] == "failed", final
    assert final["reason"] == "model_error", final


def test_truncated_model_response_terminal_reason_is_model_error(tmp_path, repo):
    final = _terminal_reason_for_raw_response(
        tmp_path,
        repo,
        b'{"choices": [{"message":',
        content_length=200,
    )
    assert final["state"] == "failed", final
    assert final["reason"] == "model_error", final


# ---------------------------------------------------------------------------
# (c) controls: valid response works, genuine internal bug stays crash
# ---------------------------------------------------------------------------


def test_valid_tool_call_response_still_works():
    valid = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command": "echo ok"}'},
                        }
                    ],
                },
            }
        ]
    }
    out = _fake_model(valid).query([{"role": "user", "content": "do it"}])
    assert out["role"] == "assistant"
    assert out["extra"]["actions"]


def test_valid_text_response_still_works():
    valid = {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}
    out = _fake_model(valid).query_text([{"role": "user", "content": "hi"}])
    assert out["content"] == "hello"


def test_genuine_internal_bug_is_not_reclassified_as_model_error(monkeypatch):
    valid = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command": "echo ok"}'},
                        }
                    ],
                },
            }
        ]
    }

    def internal_bug(*_args, **_kwargs):
        raise RuntimeError("agentkit internal parser bug")

    monkeypatch.setattr(runner._ToolCallShim, "wrap", staticmethod(internal_bug))
    with pytest.raises(RuntimeError, match="agentkit internal parser bug"):
        _fake_model(valid).query([{"role": "user", "content": "do it"}])
    assert not runner._is_model_exception(RuntimeError("agentkit internal parser bug"))
