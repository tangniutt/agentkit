# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 3.1: one token estimator for everything AgentKit measures itself.

chars/4 under-counts Chinese about four-fold. Here CJK ideographs, kana, hangul and full-width
punctuation count about one token each; everything else about four characters per token.
Deterministic, dependency-free, rounded up.
"""

from __future__ import annotations

import json
import math
import re

_WIDE = re.compile(r"[\u2e80-\u2fdf\u3000-\u303f\u3040-\u30ff\u3100-\u312f\u3130-\u318f\u31a0-\u31ff"
                   r"\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef"
                   r"\U00020000-\U0002fa1f]")


def estimate(text) -> int:
    if not text:
        return 0
    s = str(text)
    wide = len(_WIDE.findall(s))
    rest = len(s) - wide
    return wide + math.ceil(rest / 4)


def estimate_json(obj) -> int:
    return estimate(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
