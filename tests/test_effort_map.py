# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Per-model effort_map: remap reasoning_effort (or drop it) before dispatch."""
import pytest

from agentkit.models import ChatClient, ModelSpec

# fake key assembled at runtime (never a real credential)
KEY = "fk" + "-" + "unit" + "7" * 18


def _spec(url, **kw):
    return ModelSpec(name="fake", base_url=url, model_id="m", key_env="FAKE_KEY", **kw)


@pytest.fixture
def keyenv(monkeypatch):
    monkeypatch.setenv("FAKE_KEY", KEY)


def _body(fake):
    return fake.requests[-1]["body"]


def test_medium_maps_to_high(fake, keyenv):
    fake.default = [{"text": "hi"}]
    cl = ChatClient(_spec(fake.url, effort_map={"medium": "high"}))
    cl.chat([{"role": "user", "content": "q"}], reasoning_effort="medium")
    assert _body(fake)["reasoning_effort"] == "high"


def test_unmapped_effort_passes_through(fake, keyenv):
    fake.default = [{"text": "hi"}]
    cl = ChatClient(_spec(fake.url, effort_map={"medium": "high"}))
    cl.chat([{"role": "user", "content": "q"}], reasoning_effort="low")
    assert _body(fake)["reasoning_effort"] == "low"


def test_mapped_empty_omits_field(fake, keyenv):
    fake.default = [{"text": "hi"}]
    cl = ChatClient(_spec(fake.url, effort_map={"medium": ""}))
    cl.chat([{"role": "user", "content": "q"}], reasoning_effort="medium")
    assert "reasoning_effort" not in _body(fake)


def test_no_map_unchanged(fake, keyenv):
    fake.default = [{"text": "hi"}]
    cl = ChatClient(_spec(fake.url))
    cl.chat([{"role": "user", "content": "q"}], reasoning_effort="medium")
    assert _body(fake)["reasoning_effort"] == "medium"


def test_toml_effort_map_parsed():
    from agentkit.models import all_models

    cfg = {"models": {"fake": {
        "base_url": "http://127.0.0.1:1/v1", "model": "m", "key_env": "FAKE_KEY",
        "effort_map": {"medium": "high", "low": 3},
    }}}
    spec = all_models(cfg)["fake"]
    assert spec.effort_map == {"medium": "high"}
    assert all_models({"models": {"fake": {"base_url": "http://127.0.0.1:1/v1"}}})["fake"].effort_map == {}
