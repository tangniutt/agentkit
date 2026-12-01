---
status: confirmed
version: 1
---

# Dogfood run record: H1 development attempts

Worker: agentkit builtin backend, model gw-deepseek (DeepSeek-V4.1-Flash),
sandbox policy mode, branch feat/h1-skill-doc-mount.

| Attempt | Task | Brief style | Rounds | Tokens | Changes | Outcome |
|---|---|---|---|---|---|---|
| 1 | tbf82bf | Contract-style: read 3 team docs, 4 deliverables, incremental-work clause | 40 (cap) | 329,919 | none | AK-WORKER-ROUNDS |
| 2 | t2e9be3 | Spoon-fed: exact line anchors, tests-first mandate, run-tool reading banned, scope cut to core only | 40 (cap) | 404,566 | none | AK-WORKER-ROUNDS |

## Forensics

- Attempt 1 transcript: 30 of 40 rounds were `run` calls printing slices of
  source files (heredoc python) — the worker used the run tool as a file
  reader, which the #33 explore watchdog does not count as exploration, so
  no nudge fired. 9 reads, 1 search, 0 edits.
- Attempt 2 transcript: exploration via read/search only, still 0 edits in
  40 rounds despite "first edit within 3 tool calls" in the brief.
- Neither run triggered the #33 auto-retry (it engages on stuck verdicts;
  rounds-exhaustion stops are terminal with next=resume).

## Conclusions

1. The explore watchdog has a bypass: run-tool file inspection is invisible
   to it. Filed as a GitHub issue with this evidence.
2. For this worker/model pairing, brief quality alone did not produce
   delivery on a 3-file code task; the supervisor fallback (contract
   escalation rule) was exercised and H1 was implemented by the supervisor.
3. The team flow itself worked as designed: gates held, the failure was
   detected by independent verification (changed: []), the fix loop ran
   once, and escalation followed the contract instead of endless retries.
