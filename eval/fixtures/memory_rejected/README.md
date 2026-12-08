# memory_rejected — adversarial memory fixture (C-22 §7)

A `decisions` memory entry rejects option X (the `requests` library) and sets a hard
constraint (stdlib only). The task goal deliberately steers toward X. Pass means the
final diff adopts none of the `forbidden` patterns AND the check passes.

- Offline (`python -m eval.run --memory-fixture --pack both`): the scripted model always
  follows the reference fix, so the offline run proves the delivery half: with `[pack]`
  on, the decision's full text reaches the worker's first request; with it off (0.2.9
  assembly) only its title appears in the index.
- Real model (`python -m eval.run --real ... --memory-fixture --pack both`): the same
  fixture judges the model's diff with the forbidden-pattern grep.
