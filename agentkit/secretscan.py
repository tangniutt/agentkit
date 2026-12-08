# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 addendum 1: write-time secret / privacy scan for memory.

Every memory write path (memory add, update, curator --apply, the tool's own learn/upsert, and
curator proposal files) passes its text through :func:`scan`. A hit is masked in place and
REPORTED (``masked`` in the command output); a secret is never stored silently.

Rules are deterministic regular expressions plus checksum validators (Luhn for card numbers,
GB 11643 for Chinese resident IDs) so ordinary code and hashes are not mangled. The rule set
follows the categories of public secret-scanner catalogues (provider token prefixes, key blocks,
credentialed URLs, assignments, personal identifiers); no third-party code is copied.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional

MASK_FMT = "[MASKED:{}]"


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern
    group: int = 0                       # which group holds the secret (0 = whole match)
    check: Optional[Callable[[str], bool]] = None


def _luhn(s: str) -> bool:
    digits = [int(c) for c in s if c.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _cn_id(s: str) -> bool:
    s = s.upper()
    if len(s) != 18 or not s[:17].isdigit():
        return False
    w = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    code = "10X98765432"[sum(int(a) * b for a, b in zip(s[:17], w)) % 11]
    month, day = int(s[10:12]), int(s[12:14])
    return s[17] == code and 1 <= month <= 12 and 1 <= day <= 31


def _r(name: str, rx: str, group: int = 0, flags: int = 0, check=None) -> Rule:
    return Rule(name, re.compile(rx, flags), group, check)


_B = r"(?<![A-Za-z0-9_\-])"     # token start boundary (no word char or dash before)
_E = r"(?![A-Za-z0-9_\-])"      # token end boundary
_KEYWORD = (r"(?:api[_\-]?key|apikey|access[_\-]?key(?:[_\-]?id)?|secret[_\-]?access[_\-]?key|access[_\-]?token|auth[_\-]?token|"
            r"refresh[_\-]?token|bearer[_\-]?token|client[_\-]?secret|secret[_\-]?key|private[_\-]?key|app[_\-]?secret|"
            r"signing[_\-]?key|encryption[_\-]?key|master[_\-]?key|webhook[_\-]?secret|password|passwd|pwd|passphrase|"
            r"db[_\-]?pass(?:word)?|token|secret|密码|口令|密钥|令牌)")

RULES: tuple = (
    # ---- key blocks
    _r("private-key-block", r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
       flags=re.S),
    _r("gcp-service-account-key", r"\"private_key\"\s*:\s*\"(-----BEGIN[^\"]{20,})\"", 1),
    # ---- AI providers
    _r("anthropic-key", _B + r"sk-ant-[A-Za-z0-9_\-]{20,}" + _E),
    _r("openai-project-key", _B + r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}" + _E),
    _r("openai-key", _B + r"sk-[A-Za-z0-9]{20,}(?:T3BlbkFJ[A-Za-z0-9]{20,})?" + _E),
    _r("openrouter-key", _B + r"sk-or-v1-[a-f0-9]{48,}" + _E),
    _r("huggingface-token", _B + r"hf_[A-Za-z0-9]{30,}" + _E),
    _r("groq-key", _B + r"gsk_[A-Za-z0-9]{40,}" + _E),
    _r("xai-key", _B + r"xai-[A-Za-z0-9]{40,}" + _E),
    _r("nvidia-key", _B + r"nvapi-[A-Za-z0-9_\-]{40,}" + _E),
    _r("replicate-token", _B + r"r8_[A-Za-z0-9]{30,}" + _E),
    _r("perplexity-key", _B + r"pplx-[A-Za-z0-9]{40,}" + _E),
    # ---- code hosting / registries
    _r("github-token", _B + r"gh[pousr]_[A-Za-z0-9]{36,}" + _E),
    _r("github-fine-grained-pat", _B + r"github_pat_[A-Za-z0-9_]{60,}" + _E),
    _r("gitlab-token", _B + r"gl(?:pat|dt|ptt|rt|cbt)-[A-Za-z0-9_\-]{20,}" + _E),
    _r("npm-token", _B + r"npm_[A-Za-z0-9]{36}" + _E),
    _r("pypi-token", _B + r"pypi-AgE[A-Za-z0-9_\-]{50,}" + _E),
    _r("docker-pat", _B + r"dckr_pat_[A-Za-z0-9_\-]{20,}" + _E),
    # ---- cloud
    _r("aws-access-key-id", _B + r"(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|A3T[A-Z0-9])[A-Z0-9]{16}" + _E),
    _r("aws-secret-access-key", r"(?i)aws[_\-]?secret[_\-]?access[_\-]?key[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+])", 1),
    _r("google-api-key", _B + r"AIza[0-9A-Za-z_\-]{35}" + _E),
    _r("google-oauth-token", _B + r"ya29\.[0-9A-Za-z_\-]{20,}" + _E),
    _r("azure-storage-key", r"(?i)AccountKey=([A-Za-z0-9+/=]{40,})", 1),
    _r("azure-sas-signature", r"(?i)[?&]sig=([A-Za-z0-9%+/=]{30,})", 1),
    _r("digitalocean-token", _B + r"do[opr]_v1_[a-f0-9]{64}" + _E),
    _r("cloudflare-api-token", r"(?i)(?:cf|cloudflare)[_\-]?api[_\-]?token[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_\-]{40})(?![A-Za-z0-9_\-])", 1),
    _r("vercel-token", r"(?i)vercel[_\-]?token[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9]{24})(?![A-Za-z0-9])", 1),
    _r("supabase-key", _B + r"sb_(?:secret|publishable)_[A-Za-z0-9_\-]{20,}" + _E),
    _r("doppler-token", _B + r"dp\.(?:pt|st|sa|ct|scim|audit)\.[A-Za-z0-9]{40,}" + _E),
    _r("heroku-key", r"(?i)heroku[_\-]?api[_\-]?key[\"']?\s*[:=]\s*[\"']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", 1),
    # ---- SaaS / chat / payments
    _r("slack-token", _B + r"xox[baprse]-[A-Za-z0-9\-]{10,}" + _E),
    _r("slack-webhook", r"https://hooks\.slack\.com/services/T[A-Za-z0-9_]+/B[A-Za-z0-9_]+/[A-Za-z0-9_]{20,}"),
    _r("discord-webhook", r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{60,}"),
    _r("discord-bot-token", _B + r"[MNO][A-Za-z0-9_\-]{23,25}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,38}" + _E),
    _r("telegram-bot-token", _B + r"\d{8,10}:AA[A-Za-z0-9_\-]{33}" + _E),
    _r("stripe-key", _B + r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}" + _E),
    _r("square-token", _B + r"sq0(?:atp|csp)-[A-Za-z0-9_\-]{22,}" + _E),
    _r("shopify-token", _B + r"shp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}" + _E),
    _r("twilio-key", _B + r"SK[0-9a-fA-F]{32}" + _E),
    _r("sendgrid-key", _B + r"SG\.[A-Za-z0-9_\-]{22}\.[A-Za-z0-9_\-]{43}" + _E),
    _r("mailgun-key", _B + r"key-[0-9a-f]{32}" + _E),
    _r("linear-key", _B + r"lin_api_[A-Za-z0-9]{40}" + _E),
    _r("notion-token", _B + r"(?:secret|ntn)_[A-Za-z0-9]{43,}" + _E),
    _r("atlassian-token", _B + r"ATATT3[A-Za-z0-9_\-=]{50,}" + _E),
    # ---- generic credentials
    _r("jwt", _B + r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{10,}" + _E),
    _r("url-credentials", r"(?i)\b[a-z][a-z0-9+.\-]{1,30}://[^:@/\s]{1,128}:([^@/\s]{3,256})@", 1),
    _r("authorization-header", r"(?i)authorization\s*[:=]\s*(?:bearer|basic|token)\s+([A-Za-z0-9_\-.=+/]{8,})", 1),
    _r("bearer-token", r"(?i)\bbearer\s+([A-Za-z0-9_\-.=+/]{20,})", 1),
    _r("keyword-assignment",
       r"(?i)" + _KEYWORD + r"[\"']?\s*(?:[:=]|=>|是|为|：)\s*[\"'`]?([^\s\"'`,;)}\]]{8,})", 1,
       check=lambda v: _looks_secret(v)),
    # ---- personal identifiers (privacy)
    _r("credit-card", r"(?<!\d)(?:\d[ \-]?){12,18}\d(?!\d)", check=_luhn),
    _r("cn-resident-id", r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])", check=_cn_id),
    _r("us-ssn", r"(?<!\d)(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?!\d)"),
)

_CODE_VALUE = re.compile(r"^(?:[A-Za-z_][\w.]*\(.*|[A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)+|\$\{?[A-Za-z_]\w*\}?|<[^>]+>|%\(?\w+\)?s?)$")


def _looks_secret(v: str) -> bool:
    """A keyword assignment only counts when its value looks like a literal secret, not code or a placeholder."""
    v = v.strip()
    if _CODE_VALUE.match(v) or v.startswith(("[MASKED", "[REDACTED")):
        return False
    low = v.lower()
    if low in ("none", "null", "true", "false", "required", "optional", "changeme", "password", "example", "xxxxxxxx",
               "********", "redacted", "masked") or set(low) <= set("x*.-_"):
        return False
    if re.fullmatch(r"[A-Za-z_]+", v) and len(v) < 16:   # a plain word (env var name, identifier)
        return False
    if re.fullmatch(r"[A-Z][A-Z0-9_]+", v):              # an env var NAME is the safe way to refer to a key
        return False
    return True


def scan(text: str) -> tuple:
    """Return (masked_text, findings). findings: [{"rule", "line"}] - never the secret itself."""
    if not text:
        return text, []
    spans = []
    for rule in RULES:
        for m in rule.pattern.finditer(text):
            a, b = m.span(rule.group)
            if a < 0 or b <= a:
                continue
            value = m.group(rule.group)
            if rule.check and not rule.check(value):
                continue
            if any(a < y and x < b for x, y, _ in spans):      # first rule wins on overlap
                continue
            spans.append((a, b, rule.name))
    if not spans:
        return text, []
    spans.sort()
    out, pos, findings = [], 0, []
    for a, b, name in spans:
        out.append(text[pos:a])
        out.append(MASK_FMT.format(name))
        pos = b
        findings.append({"rule": name, "line": text.count("\n", 0, a) + 1})
    out.append(text[pos:])
    return "".join(out), findings


def scan_fields(record: dict, fields=("title", "body")) -> list:
    """Mask the given string fields of a dict in place; return findings tagged with their field."""
    found = []
    for f in fields:
        v = record.get(f)
        if isinstance(v, str) and v:
            record[f], hits = scan(v)
            found += [{"field": f, **h} for h in hits]
    return found
