# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
from agentkit.tokens import estimate, estimate_json


def test_empty_and_ascii():
    assert estimate("") == 0 and estimate(None) == 0
    assert estimate("abcd") == 1 and estimate("abcde") == 2
    assert estimate("x" * 400) == 100


def test_chinese_counts_about_one_per_character():
    text = "记忆写入前先扫描密钥并打码，命中即拦截并报告，绝不静默存入。" * 4
    n = len(text)
    assert 0.9 * n <= estimate(text) <= 1.1 * n
    hundred = ("中文" * 50)
    assert 90 <= estimate(hundred) <= 110


def test_mixed_text_and_json():
    mixed = "运行 pytest -q 然后 agentkit task create"
    assert estimate(mixed) == 4 + -(-(len(mixed) - 4) // 4)
    assert estimate_json({"k": "值"}) == estimate('{"k":"值"}')
