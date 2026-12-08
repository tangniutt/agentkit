# [pack] on vs off — offline eval (scripted fake model)

Command: `python -m eval.run --pack both --memory-fixture --no-direct --worker-config '[sandbox] mode="policy"'` (no bubblewrap in this environment). 24 tasks per setting.

Offline the scripted model follows the reference fix whatever it is told, so this run gates pass rate and tokens only; the memory_rejected fixture's behavioural half needs a real model (`--real ... --memory-fixture --pack both`).

```
### AgentKit eval — offline (scripted fake model)

| mode | tasks | pass | pass rate | host tokens (sum) | worker tokens (sum) | worker cost USD |
|---|---|---|---|---|---|---|
| worker (large) | 6 | 6 | 100% | 1624 | 174235 | 0.0184 |
| worker (tiny) | 42 | 42 | 100% | 10078 | 309280 | 0.0335 |
| worker (all) | 48 | 48 | 100% | 11702 | 483515 | 0.0519 |

### [pack] on vs off (worker mode)
| pack | tasks | pass rate | worker tokens / passed task | rounds / passed task |
|---|---|---|---|---|
| off | 24 | 100% | 10104 | 4.8 |
| on | 24 | 100% | 10043 | 4.8 |
gate (pass rate must not drop, tokens per pass must not rise): PASS

### memory_rejected fixture
- pack=off: pass=True forbidden_hits=[] decision_in_first_request=True
- pack=on: pass=True forbidden_hits=[] decision_in_first_request=True
EXIT 0
```
