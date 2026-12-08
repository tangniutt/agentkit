# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Smoothness acceptance gate: hybrid beats BM25-only on both surfaces; the sabotaged hybrid is strictly worse."""
from eval import retrieval_bench as RB


def test_retrieval_gates_hold():
    s = {"memory": RB.memory_surface(), "code": RB.code_surface()}
    assert s["memory"]["queries"] >= 20 and s["code"]["queries"] >= 20
    assert RB.gates(s) == [], s
