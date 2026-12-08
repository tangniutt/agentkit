# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 addendum 1: write-time secret/privacy scan + masking on every memory write path.

All credential-shaped values below are SYNTHETIC and assembled at runtime from filler characters,
so no real-looking secret literal lives in the repository (and push protection is not tripped).
"""
import json
from pathlib import Path

import pytest

from agentkit import curator, memory
from agentkit.core import Ctx
from agentkit.secretscan import RULES, scan


def fill(prefix: str, n: int, alphabet: str = "aB3dE5gH7jK9mN1pQ") -> str:
    return prefix + (alphabet * (n // len(alphabet) + 1))[:n]


def hexfill(n: int) -> str:
    return ("0123456789abcdef" * (n // 16 + 1))[:n]


PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\n" + fill("", 64) + "\n" + fill("", 64) + "\n-----END " + "RSA PRIVATE KEY-----"

# (name, text that must be masked, rule expected)
ADVERSARIAL = [
    ("openai key in prose", "use " + fill("sk-", 48) + " for the eval run", "openai-key"),
    ("project key", "key=" + fill("sk-proj-", 40), "openai-project-key"),
    ("anthropic", fill("sk-ant-api03-", 40), "anthropic-key"),
    ("openrouter", "OPENROUTER " + "sk-or-v1-" + hexfill(64), "openrouter-key"),
    ("github classic", "remote uses " + fill("ghp_", 36), "github-token"),
    ("github fine-grained", fill("github_pat_", 70, "aB3dE5gH7jK9mN1pQ_"), "github-fine-grained-pat"),
    ("gitlab", fill("glpat-", 24), "gitlab-token"),
    ("aws id", "AKIA" + "ABCDEFGHIJKLMNOP", "aws-access-key-id"),
    ("aws secret", "aws_secret_access_key = " + fill("", 40, "aB3dE5gH7jK9mN1pQ/+"), "aws-secret-access-key"),
    ("google api", "AIza" + fill("", 35, "aB3dE5gH7jK9mN1pQ_-"), "google-api-key"),
    ("slack", "xoxb-" + "1234567890-" + fill("", 24), "slack-token"),
    ("stripe", fill("sk_" + "live_", 28), "stripe-key"),
    ("huggingface", fill("hf_", 34), "huggingface-token"),
    ("groq", fill("gsk_", 52), "groq-key"),
    ("nvidia", fill("nvapi-", 64), "nvidia-key"),
    ("jwt", "eyJ" + fill("", 20) + ".eyJ" + fill("", 30) + "." + fill("", 43), "jwt"),
    ("pem block", "deploy key:\n" + PEM + "\nend", "private-key-block"),
    ("credentialed url", "DATABASE_URL=postgres://app:" + fill("", 14) + "@db.internal:5432/app", "url-credentials"),
    ("auth header", "curl -H 'Authorization: Bearer " + fill("", 32) + "'", "authorization-header"),
    ("password assignment", 'password = "' + fill("", 16) + '"', "keyword-assignment"),
    ("chinese prose", "服务器密码是 " + fill("Zx", 12), "keyword-assignment"),
    ("chinese colon", "令牌：" + fill("", 20), "keyword-assignment"),
    ("yaml token", "token: " + fill("", 24), "keyword-assignment"),
    ("json api key", '{"api_key": "' + fill("", 30) + '"}', "keyword-assignment"),
    ("card number", "paid with 4111 1111 1111 1111 last week", "credit-card"),
    ("cn id", "身份证 11010519491231002X", "cn-resident-id"),
    ("telegram", "bot " + "123456789:AA" + fill("", 33), "telegram-bot-token"),
]

# ordinary project text that must survive byte-for-byte
BENIGN = [
    "token = get_token(config)",
    "password = os.environ.get('DB_PASSWORD')",
    "api_key: OPENROUTER_API_KEY  # env var name only",
    "commit 3065c47 merged; full sha " + hexfill(40),
    "uuid 123e4567-e89b-12d3-a456-426614174000 is the run id",
    "sk-short is not a key",
    "run `pytest -q` then `agentkit task create x --check true`",
    "密码策略：至少 12 位，存放在环境变量里",
    "port 3000, timeout 120, 4111 is not a card",
    "the secret is to keep slices small",
]


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / ".git").mkdir()
    return Ctx(root=tmp_path, cwd=tmp_path)


def test_rule_catalogue_is_broad_and_named():
    names = [r.name for r in RULES]
    assert len(names) >= 45 and len(set(names)) == len(names)


@pytest.mark.parametrize("name,text,rule", ADVERSARIAL, ids=[a[0] for a in ADVERSARIAL])
def test_adversarial_secret_is_masked_and_reported(name, text, rule):
    masked, found = scan(text)
    assert found, name
    assert rule in {f["rule"] for f in found}, (name, found)
    assert f"[MASKED:{rule}]" in masked
    vanish = {"openai key in prose": fill("sk-", 48), "credentialed url": fill("", 14),
              "card number": "4111 1111 1111 1111", "private-key-block": fill("", 64)}.get(
        name if name in ("openai key in prose", "credentialed url", "card number") else rule, text[-10:].strip("'\"}"))
    assert vanish not in masked, (name, masked)
    assert all("value" not in f for f in found)  # findings never echo the secret


@pytest.mark.parametrize("text", BENIGN)
def test_ordinary_project_text_is_untouched(text):
    masked, found = scan(text)
    assert not found, (text, found)
    assert masked == text


def _stored_text(ctx) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in (ctx.root / ".agentkit" / "memory").glob("*.md"))


def test_memory_add_masks_reports_and_audits(ctx):
    key = fill("ghp_", 36)
    m = memory.add(ctx, "CI token " + key, "push with " + key + "\nand " + PEM, "tools-models")
    assert {f["field"] for f in m["masked"]} == {"title", "body"}
    assert {f["rule"] for f in m["masked"]} >= {"github-token", "private-key-block"}
    text = _stored_text(ctx)
    assert key not in text and "PRIVATE KEY-----\n" not in text and "[MASKED:github-token]" in text
    log = (ctx.root / ".agentkit" / "logs" / "memory-masked.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(x) for x in log]
    assert rows and all(r["id"] == m["id"] and key not in x for r, x in zip(rows, log))


def test_memory_update_masks(ctx):
    memory.add(ctx, "db", "nothing secret", "project-info", mid="db")
    m = memory.update_entry(ctx, "db", body="DATABASE_URL=mysql://root:" + fill("", 12) + "@localhost/app")
    assert m["masked"][0]["rule"] == "url-credentials"
    assert fill("", 12) not in _stored_text(ctx)


def test_clean_write_reports_nothing(ctx):
    m = memory.add(ctx, "tests", "run pytest -q; token = get_token()", "conventions")
    assert "masked" not in m
    assert not (ctx.root / ".agentkit" / "logs" / "memory-masked.jsonl").exists()


def test_cli_add_reports_masking(ak):
    key = fill("sk-", 48)
    r = ak("memory", "add", "eval key", "the key is " + key, "-c", "tools-models")
    assert r["ok"] and r["data"]["masked"][0]["rule"] == "openai-key" and "warning" in r["data"]
    assert key not in r["_raw"]
    shown = ak("memory", "show", r["data"]["id"])
    assert key not in shown["_raw"] and "[MASKED:openai-key]" in shown["data"]["body"]


def test_curator_apply_masks_and_reports(ctx):
    key = fill("xai-", 48)
    prop = ctx.root / ".agentkit" / "curator" / "proposals"
    prop.mkdir(parents=True)
    doc = {"actions": [{"op": "add", "id": "grok", "title": "grok access", "category": "tools-models",
                        "body": "xAI key " + key + " works with grok-4", "evidence": "t1"}]}
    path = prop / "p.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    out = curator.apply_proposal(ctx, str(path))
    assert out["applied"] == 1, out
    assert out["actions"][0]["masked"][0]["rule"] == "xai-key"
    assert key not in _stored_text(ctx)


def test_curator_proposal_file_never_holds_the_secret():
    key = fill("hf_", 34)
    assert key not in curator._redact_obj({"body": "HF " + key})["body"]
