"""Regression tests for GitHub issue #82.

The redaction backstop must (1) not turn short flag-like values (``e``,
``true``, ``test``, ``1``) into global free-text substitutions, while still
redacting short credentials in credential positions, and (2) stay linear on
adversarial long inputs for every redaction regex and variant replacement.
"""

from __future__ import annotations

import base64
import codecs
import gzip
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from conftest import base_env
from agentkit import store as st


REDACTED = st.REDACTED
# The implementation is expected to expose this; default to the documented
# floor so the tests remain meaningful when checked against the baseline.
FLOOR = getattr(st, "REDACTION_MIN_SECRET_LENGTH", 8)


@pytest.fixture(autouse=True)
def _clean_redaction_env(monkeypatch):
    """Keep ambient credentials from making redaction assertions flaky."""
    for name in list(os.environ):
        if (
            st.is_secret_env_name(name)
            or name in st.PROXY_ENV_NAMES
            or name == "AGENTKIT_API_BASE"
        ):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(st, "_PROCESS_API_KEY", None)
    monkeypatch.setattr(st, "_PROCESS_API_KEY_BUF", None)


# ---------------------------------------------------------------------------
# 1. Short env/URL/explicit values must not drive free-text substitution.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,value",
    [
        ("X_TOKEN", "e"),
        ("X_TOKEN", "true"),
        ("X_TOKEN", "test"),
        ("X_TOKEN", "1"),
        ("X_TOKEN", "ok"),
        ("DB_PASSWORD", "pass"),
    ],
)
def test_short_env_secret_does_not_corrupt_ordinary_text(
    tmp_path, monkeypatch, name, value
):
    monkeypatch.setenv(name, value)

    patch = (
        "diff --git a/src/core.py b/src/core.py\n"
        "--- a/src/core.py\n"
        "+++ b/src/core.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-def check(value):\n"
        "+def verify(value):\n"
        "     return value\n"
    )
    ordinary = f"ordinary {value} text\n{patch}\npath=src/{value}/file.py\n"
    status = {
        "reason": f"{value} finished; review the patch",
        "next": f"rerun tests for {value}",
        "path": f"runs/{value}/patch.diff",
        "events": [{"message": f"event contains {value}"}],
        "dashboard": f"dashboard says {value}",
    }

    assert st.redact_text(ordinary) == ordinary
    assert st.redact_value(status) == status


def test_short_env_secret_does_not_corrupt_persisted_run_files(tmp_path, monkeypatch):
    monkeypatch.setenv("X_TOKEN", "e")
    monkeypatch.setenv("DB_PASSWORD", "true")

    run_dir = tmp_path / "runs" / "run1"
    run_dir.mkdir(parents=True)
    contents = {
        "patch.diff": (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n+++ b/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-def add(a, b):\n+def plus(a, b):\n"
            "     return a + b\n"
        ),
        "status.json": json.dumps(
            {
                "state": "done",
                "reason": "change applied; next: verify the tests",
                "next": "run pytest",
                "path": "runs/run1/patch.diff",
            }
        ),
        "events.jsonl": '{"event":"finished","message":"done"}\n',
        "worker.log": "def add(a, b): return a + b\n",
        "brief.json": json.dumps({"title": "test", "status": "done"}),
    }
    for name, text in contents.items():
        (run_dir / name).write_text(text, encoding="utf-8")

    st.scrub_run_files(run_dir)

    for name, expected in contents.items():
        assert (run_dir / name).read_text(encoding="utf-8") == expected


def test_short_env_secrets_do_not_corrupt_child_process_output():
    env = base_env(
        {
            "X_TOKEN": "e",
            "DB_PASSWORD": "true",
            "TEST_SECRET": "test",
        }
    )
    code = (
        "from agentkit import store as st\n"
        "print(st.redact_text('e true test completed cleanly with a path'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "e true test completed cleanly with a path"


def test_short_credentials_still_redacted_in_credential_positions(monkeypatch):
    # Explicitly passed short secret: no free-text replacement, but the
    # positional regexes still redact URL/header/bearer values of any length.
    text = (
        "e is a common letter; "
        "http://shortuser:e@example.test/a "
        "http://u:longpassword@example.test/b "
        "https://api.example.test/v1?token=e&keep=ordinary "
        "https://api.example.test/v1?api-key=e&keep=ordinary "
        "Authorization: e\n"
        "Authorization: Bearer e\n"
        "x-api-key: true\n"
        "Bearer e\n"
    )
    out = st.redact_text(text, "e")

    assert out.startswith("e is a common letter; ")
    assert "http://***REDACTED***@example.test/a" in out
    assert "http://***REDACTED***@example.test/b" in out
    assert "https://api.example.test/v1?token=***REDACTED***&keep=ordinary" in out
    assert "https://api.example.test/v1?api-key=***REDACTED***&keep=ordinary" in out
    assert "Authorization: ***REDACTED***" in out
    assert "Authorization: Bearer ***REDACTED***" in out
    assert "x-api-key: ***REDACTED***" in out
    assert "Bearer ***REDACTED***" in out
    assert "shortuser" not in out
    assert "longpassword" not in out
    assert "&keep=ordinary" in out


def test_short_credentials_redacted_in_secret_named_fields(monkeypatch):
    payload = {
        "token": "e",
        "api_key": "true",
        "password": "test",
        "note": "e true test are ordinary words here",
        "nested": {"authorization": "1"},
    }
    out = st.redact_value(payload, "e")
    assert out["token"] == REDACTED
    assert out["api_key"] == REDACTED
    assert out["password"] == REDACTED
    assert out["nested"]["authorization"] == REDACTED
    assert out["note"] == "e true test are ordinary words here"


def test_short_url_derived_and_proxy_values_are_positional_only(monkeypatch):
    monkeypatch.setenv("AGENTKIT_API_BASE", "https://u:e@api.example.test/v1?token=e")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxyuser:e@proxy.example.test:8080")

    text = (
        "standalone e stays; "
        "https://u:e@api.example.test/v1?token=e; "
        "http://proxyuser:e@proxy.example.test:8080"
    )
    out = st.redact_text(text)

    assert out.startswith("standalone e stays; ")
    assert "https://***REDACTED***@api.example.test/v1?token=***REDACTED***" in out
    assert "http://***REDACTED***@proxy.example.test:8080" in out
    assert "proxyuser" not in out


# ---------------------------------------------------------------------------
# 2. Floor boundary, overlapping secrets, and full-length encodings.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "length,redacts",
    [(max(1, FLOOR - 1), False), (FLOOR, True), (FLOOR + 1, True)],
)
def test_secret_length_floor_boundary(length, redacts):
    secret = ("Q7k9x2mZ" * 3)[:length]
    text = f"before {secret} after"
    out = st.redact_text(text, secret)
    if redacts:
        assert out == f"before {REDACTED} after", out
    else:
        assert out == text, out


def test_short_secret_encoded_variants_are_not_used_for_substrings():
    secret = "test"  # below the floor
    raw = secret.encode()
    variants = [
        secret,
        secret[::-1],
        codecs.encode(secret, "rot_13"),
        raw.hex(),
        base64.b64encode(raw).decode(),
        base64.urlsafe_b64encode(raw).decode(),
        base64.b64encode(gzip.compress(raw, mtime=0)).decode(),
    ]
    text = " | ".join(variants) + " | ordinary"
    assert st.redact_text(text, secret) == text


def test_floor_length_secret_that_is_common_word_is_still_redacted():
    # At/above the floor the secret is deliberately treated as a real
    # credential even if it reads like a common word; below the floor it is not.
    secret = "password"
    assert len(secret) == FLOOR
    out = st.redact_text("password and passwords", secret)
    assert "password" not in out
    assert out == f"{REDACTED} and {REDACTED}s"


def test_overlapping_secrets_longest_first():
    short = "Q7k9x2mZ"
    long = "Q7k9x2mZ-extra-credential"
    payload = f"short={short} long={long} reverse={short[::-1]}"
    out = st.redact_text(payload, [short, long])
    assert short not in out
    assert long not in out
    assert short[::-1] not in out
    assert out == (
        f"short={REDACTED} long={REDACTED} reverse={REDACTED}"
    )


def test_real_length_secret_redacted_in_every_supported_encoding(tmp_path, monkeypatch):
    secret = "sk-test/FAKE+issue82 secret=value"
    assert len(secret) >= FLOOR
    monkeypatch.setenv("AGENTKIT_API_KEY", secret)
    raw = secret.encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    b64url = base64.urlsafe_b64encode(raw).decode("ascii")
    hx = raw.hex()
    gz = gzip.compress(raw, mtime=0)
    gz_b64 = base64.b64encode(gz).decode("ascii")
    gz_hex = gz.hex()
    forms = [
        secret,
        quote(secret, safe=""),
        quote_plus(secret),
        b64,
        b64.rstrip("="),
        b64url,
        b64url.rstrip("="),
        hx,
        hx.upper(),
        secret[::-1],
        codecs.encode(secret, "rot_13"),
        gz_b64,
        gz_b64.rstrip("="),
        gz_hex,
        gz_hex.upper(),
    ]
    payload = " | ".join(forms)

    text_out = st.redact_text(payload, secret)
    for form in forms:
        assert form not in text_out, f"free-text leak: {form!r}"

    value_out = st.redact_value(
        {"events": [payload], "token": "e", "note": payload}, secret
    )
    assert value_out["token"] == REDACTED
    blob = json.dumps(value_out, ensure_ascii=False)
    for form in forms:
        assert form not in blob, f"value leak: {form!r}"

    path = tmp_path / "artifact.txt"
    path.write_text(payload, encoding="utf-8")
    assert st.redact_file(path) is True
    file_text = path.read_text(encoding="utf-8")
    for form in forms:
        assert form not in file_text, f"file leak: {form!r}"


# ---------------------------------------------------------------------------
# 3. Linear-time redaction on adversarial and legitimate long inputs.
# ---------------------------------------------------------------------------


def _time_redact(text: str, secret: str = "sk-test-FAKE-issue82-long-secret") -> tuple[str, float]:
    started = time.perf_counter()
    out = st.redact_text(text, secret)
    elapsed = time.perf_counter() - started
    return out, elapsed


def _min_time(make_text, n: int, secret: str, repeats: int = 2) -> float:
    best = float("inf")
    for _ in range(repeats):
        _, elapsed = _time_redact(make_text(n), secret)
        best = min(best, elapsed)
    return best


def _assert_linear_and_fast(
    make_text, label: str, secret: str = "sk-test-FAKE-issue82-long-secret"
) -> str:
    # Jump by 4x so quadratic growth shows up as ~16x while linear stays ~4x.
    small_n = 8_000
    large_n = 32_000
    t_small = _min_time(make_text, small_n, secret)
    t_large = _min_time(make_text, large_n, secret)
    # Generous absolute slack keeps tiny timings non-flaky; the ratio bound
    # leaves ample room for linear behavior while failing the old O(n^2) scan.
    assert t_large <= max(t_small * 6.0, 0.05), (
        f"{label}: superlinear redaction scaling: "
        f"n={small_n} took {t_small:.4f}s, n={large_n} took {t_large:.4f}s"
    )
    assert t_large < 1.5, (
        f"{label}: 32k-char redaction already took {t_large:.4f}s; "
        "refusing to run the 200k-char check"
    )

    big = make_text(200_000)
    out, elapsed = _time_redact(big, secret)
    assert isinstance(out, str)
    assert elapsed < 2.0, f"{label}: 200k-char redaction took {elapsed:.4f}s"
    return out


ADVERSARIAL_SHAPES = {
    "long_alnum": lambda n: "a" * n,
    "long_scheme_like": lambda n: ("a:" * ((n - 2) // 2)) + "//",
    "scheme_run_then_slashes_no_at": lambda n: ("a" * (n // 2)) + "://" + ("b" * (n // 2 - 3)),
    "many_slashes_no_at": lambda n: "a://" * (n // 4),
    "many_query_no_terminator": lambda n: "?token=" * (n // 7),
    "query_run_no_terminator": lambda n: "?token=" + ("a" * (n - 7)),
    "bearer_long_run": lambda n: "bearer " + ("a" * (n - 7)),
    "header_long_run": lambda n: "x-api-key: " + ("a" * (n - 11)),
    "mixed_no_match": lambda n: ("scheme-marker " * (n // 14)) + ("a" * (n // 2)),
    "no_match_mixed_punctuation": lambda n: ("(){}=+-_.,; " * max(1, n // 12))[:n],
}


@pytest.mark.parametrize("shape", sorted(ADVERSARIAL_SHAPES))
def test_redaction_regexes_are_linear_on_adversarial_inputs(shape):
    make = ADVERSARIAL_SHAPES[shape]
    out = _assert_linear_and_fast(make, shape)
    assert isinstance(out, str)


def test_mixed_adversarial_shapes_still_redact_positional_credentials():
    long_run = "a" * 50_000
    payload = (
        ("z" * 50_000)
        + "://"
        + long_run
        + "?token="
        + long_run
        + " bearer "
        + long_run
        + " x-api-key: "
        + long_run
    )
    out, elapsed = _time_redact(payload)
    assert elapsed < 2.0
    assert f"?token={REDACTED}" in out
    assert f"bearer {REDACTED}" in out
    assert f"x-api-key: {REDACTED}" in out
    # The scheme is longer than the bounded URL-scheme prefix and has no '@',
    # so it is left as ordinary text rather than triggering a quadratic scan.
    assert ("z" * 50_000) in out


def test_many_legitimate_urls_are_redacted_quickly():
    def make(n: int) -> str:
        count = max(1, n // 40)
        return " ".join(
            f"https://user{i}:pass{i}@host{i}.example.test/path?token=tok{i}&x=1"
            for i in range(count)
        )

    out = _assert_linear_and_fast(make, "many_urls")
    assert "user0" not in out
    assert "pass0" not in out
    assert "tok0" not in out
    assert REDACTED in out


def test_long_legitimate_url_with_credentials_still_redacted():
    secret_user = "long-user-name-FAKE"
    secret_pass = "long-password-FAKE"
    query_secret = "query-token-FAKE"
    url = (
        f"https://{secret_user}:{secret_pass}@host.example.test/"
        + ("a" * 100_000)
        + f"?token={query_secret}&keep=1"
    )
    out, elapsed = _time_redact(url)
    assert elapsed < 2.0
    assert secret_user not in out
    assert secret_pass not in out
    assert query_secret not in out
    assert f"https://{REDACTED}@host.example.test/" in out
    assert f"?token={REDACTED}&keep=1" in out


def test_encoded_variant_replacement_scales_linearly():
    secret = "sk-test-FAKE-issue82-variant-secret"

    def make(n: int) -> str:
        line = f"value={secret} b64={base64.b64encode(secret.encode()).decode()} "
        return line * max(1, n // len(line))

    out = _assert_linear_and_fast(make, "encoded_variant_replacement", secret=secret)
    assert secret not in out
    assert base64.b64encode(secret.encode()).decode() not in out
