"""Pin the PROCEDURES zone cap to the value the current zone ablation measures.

0.3.20 measured that a cap of 400 was binding and that 200 cut 181 tok of mean pack with zero
must-item loss (26 corpus briefs). The 0.3.21 procedures relevance floor may have changed what a
smaller cap can hold, so the cap was re-measured on the box corpus (37 briefs) and this file pins
the result: the smallest of {400, 300, 200} with zero must-item loss.

Measured 2026-12-16 (eval/corpus_real.json, 37 briefs, procedures floor at its shipped default,
memory snapshot supplied so the zones are comparable):

    variant          mean pack tokens   mean procedures tok kept   must-loss
    current (400)    946.6              296.8                      0
    procedures_300   770.7              121.6                      0
    procedures_200   770.7              121.6                      0

300 already binds here and 200 costs nothing on top of it, so 200 ships. MEASURED_CAP is the
smallest cap with must-loss 0: if a future change makes 200 lose a must item, the ablation must be
re-run and this constant (and ``pack.DEFAULT_BUDGET``) updated with it -- the test fails until
they agree, which is the point.
"""
from __future__ import annotations

from agentkit import pack

# The cap the current ablation selects.
MEASURED_CAP = 200

# The caps the ablation compares, from largest to smallest.
ABLATION_CAPS = (400, 300, 200)

# The pre-0.3.22 cap: the pristine behavior this change replaces.
PRISTINE_CAP = 400


def test_cap_matches_measured_choice():
    """The shipped cap is the measured choice (and one the ablation actually tested)."""
    assert pack.DEFAULT_BUDGET["procedures"] == MEASURED_CAP
    assert MEASURED_CAP in ABLATION_CAPS
    assert MEASURED_CAP == min(ABLATION_CAPS)


def test_settings_use_measured_cap_by_default():
    """A default config inherits the measured cap; an explicit override still wins."""
    assert pack.settings({})["budget"]["procedures"] == MEASURED_CAP
    assert pack.settings({"pack": {"procedures_tokens": 123}})["budget"]["procedures"] == 123


def test_pack_respects_procedures_cap():
    """``_fill`` never spends more than the cap on filler, however many items queue."""
    items = [pack.Item("procedures", f"p{i}", "step " * 60, 1.0 + i * 0.1)
             for i in range(40)]
    manifest: dict = {"kept": [], "dropped": []}
    kept = pack._fill(items, MEASURED_CAP, manifest)
    used = sum(i.tokens for i in kept)
    assert kept, "the cap must hold at least one procedure"
    assert used <= MEASURED_CAP
    assert manifest["dropped"], "items over the cap are reported as dropped, not silently cut"


def test_pristine_behavior_documented():
    """The pristine 0.3.20-0.3.21 behavior stays reachable by explicit override.

    The floor is what makes the smaller cap safe (it refuses procedures the recall only grazed),
    so the pre-0.3.22 configuration is recorded and kept legal here rather than lost: an explicit
    400 is still an override, and ``procedures_floor = 0`` reproduces the old fill-by-score gate.
    """
    assert pack.settings({"pack": {"procedures_tokens": PRISTINE_CAP}})["budget"]["procedures"] == PRISTINE_CAP
    assert pack.settings({"pack": {"procedures_floor": 0}})["procedures_floor"] == 0
    assert pack.settings({})["procedures_floor"] == pack.PROCEDURES_FLOOR
