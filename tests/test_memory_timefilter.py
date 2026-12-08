# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 addendum 3: memory time filtering (--since / --until) with boundary cases."""
import time

import pytest

from agentkit import memory
from agentkit.core import AKError, Ctx


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / ".git").mkdir()
    return Ctx(root=tmp_path, cwd=tmp_path)


def _put(ctx, mid, updated, body="pytest notes"):
    m = memory.add(ctx, mid, body, "lessons", mid=mid)
    m["updated"] = updated
    m.pop("masked", None)
    memory._write(ctx, m)


STAMPS = {
    "before": "2026-12-07T23:59:59",
    "start": "2026-12-08T00:00:00",
    "mid": "2026-12-08T12:00:00",
    "end": "2026-12-08T23:59:59",
    "after": "2026-12-09T00:00:00",
}


@pytest.fixture
def seeded(ctx):
    for mid, st in STAMPS.items():
        _put(ctx, mid, st)
    return ctx


def _ids(ctx, since=None, until=None):
    s, u = memory.parse_when(since), memory.parse_when(until, end=True)
    return {m["id"] for m in memory.load_all(ctx) if memory.in_window(m, s, u)}


def test_date_bounds_are_inclusive_whole_days(seeded):
    assert _ids(seeded, "2026-12-08", "2026-12-08") == {"start", "mid", "end"}
    assert _ids(seeded, since="2026-12-08") == {"start", "mid", "end", "after"}
    assert _ids(seeded, until="2026-12-07") == {"before"}


def test_exact_time_bounds(seeded):
    assert _ids(seeded, "2026-12-08T12:00:00", "2026-12-08T12:00:00") == {"mid"}
    assert _ids(seeded, "2026-12-08 12:00:01") == {"end", "after"}
    assert _ids(seeded, "2026-12-08T23:59:59Z") == {"end", "after"}


def test_relative_windows():
    now = time.mktime(time.strptime("2026-12-09T12:00:00", "%Y-%m-%dT%H:%M:%S"))
    assert memory.parse_when("1d", now=now) == "2026-12-08T12:00:00"
    assert memory.parse_when("2w", now=now) == "2026-11-25T12:00:00"
    assert memory.parse_when("12h", now=now) == "2026-12-09T00:00:00"


@pytest.mark.parametrize("bad", ["2026-02-30", "yesterday", "12/08/2026", "7x"])
def test_invalid_values_are_usage_errors(bad):
    with pytest.raises(AKError) as e:
        memory.parse_when(bad)
    assert e.value.code == "AK-USAGE"


def test_since_after_until_is_refused(ak):
    r = ak("memory", "list", "--since", "2026-12-09", "--until", "2026-12-08")
    assert not r["ok"] and r["error"]["code"] == "AK-USAGE"


def test_entry_without_stamp_only_shows_unfiltered(ctx):
    m = memory.add(ctx, "old", "legacy entry", "lessons", mid="old")
    for k in ("updated", "created"):
        m.pop(k)
    memory._write(ctx, m)
    assert _ids(ctx) == {"old"} and _ids(ctx, since="2000-01-01") == set()


def test_cli_list_and_search_honor_the_window(ak, repo):
    ctx = Ctx(root=repo, cwd=repo)
    for mid, st in STAMPS.items():
        _put(ctx, mid, st)
    r = ak("memory", "list", "--since", "2026-12-08", "--until", "2026-12-08")
    assert r["ok"] and r["data"]["total"] == 3 and r["data"]["window"]["until"] == "2026-12-08T23:59:59"
    s = ak("memory", "search", "pytest", "--until", "2026-12-07")
    assert s["ok"] and s["data"]["total"] == 1 and s["data"]["results"][0].startswith("before")
    plain = ak("memory", "list")
    assert plain["data"]["total"] == 5 and "window" not in plain["data"]
