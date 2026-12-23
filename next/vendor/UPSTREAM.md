# Upstream: mini-swe-agent

- Repository: https://github.com/SWE-agent/mini-swe-agent
- Pinned commit: `eea7bc9f9c5eed05a176203c4eb8734c95d26e1e`
- License: MIT (see `LICENSE.md` in this directory)
- Vendored tree: `next/vendor/minisweagent/` is a byte-identical copy of
  `src/minisweagent/` from the pinned commit. It is never edited here.

## Upgrading

1. Obtain the new upstream tree (e.g. `git archive` / `pip download` at a
   chosen commit) outside this repository.
2. Replace `next/vendor/minisweagent/` wholesale (no `__pycache__`, no local
   patches).
3. Update the commit hash above.
4. Re-run the golden replay tests (`python -m pytest next/tests -q`), which
   compare the wrapper's command sequence and extracted patch against the
   bare vendored `DefaultAgent` on the same recorded transcript.
5. Re-run `diff -r <upstream>/src/minisweagent next/vendor/minisweagent` and
   confirm it is empty before committing.
