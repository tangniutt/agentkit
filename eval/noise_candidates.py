# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Why does the lexical recall keep returning the same few entries?

``eval.recall_measure`` reports ``over_half`` (entries in more than half the fused top-k) and
``never_recalled``. A high recall rate is not a fault by itself: an entry can be broadly useful.
This module asks, per noise candidate, *why* it comes back and *what curation* would change it,
without touching the store or the ranking:

* ``recalled`` / ``recall_rate`` -- how many corpus briefs had it in the fused top-k;
* ``arms`` -- how many of those briefs it entered through each arm (fts / anchor / recency), so a
  single dominant arm names the cause; recency only reorders candidates and never surfaces one;
* ``shared_terms`` / ``generic_terms`` -- the entry's words that also appear in corpus briefs, and
  the subset appearing in a quarter or more of them (the ubiquitous ones: "the", "task");
* ``sole_match_terms`` / ``drivers`` -- for each recalled brief, whether exactly one word matched;
  a long entry whose forty briefs matched on forty *different* words is not driven by a shared
  idea, and the ``body_tokens`` column shows whether length explains the reach;
* ``shared_anchors`` -- anchor stems this entry shares with another entry's text or anchors
  (guessing on such a stem is exactly the noise ``memory.anchor_hits`` avoids);
* ``helped`` / ``helped_rate`` / ``helped_lift`` / ``usefulness`` -- the ``helped_candidates``
  count next to the recall rate. A pack must recall an entry before it can keep it, so the raw
  count is confounded; ``helped_lift`` (helped_rate - recall_rate) is the only part that is
  evidence. ``generic`` means recalled for most briefs and not over-kept, ``useful`` means kept
  more often than its recall rate predicts, ``rare`` means neither, ``never_recalled`` means 0/0.

Curation is a proposal only (``split`` / ``trim_generic_terms`` / ``narrow_anchors`` / ``keep``)
and, where the effect is computable from the words alone, it is simulated offline: re-run the
same fts/anchor match predicates on an in-memory copy of the entry and recount how many of the
briefs that recall it today would still surface it. Rank order and the top-k cut are not re-run,
so ``recall_rate_after`` is a bound, not a prediction; a proposal whose simulation drops nothing
is re-stated as ``split`` or ``keep`` instead of being reported as a working trim.

Nothing here writes the memory store, promotes/demotes an entry, or changes ``RRF_WEIGHTS``,
``RRF_K`` or the anchor matcher -- curation edits are the manager's call.

Usage::

    python -m eval.noise_candidates --root . --corpus eval/corpus_real.json [--json]
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
from pathlib import Path

# An entry recalled above this share of briefs is a noise candidate (same line as recall_measure).
OVER_HALF = 0.5
# A term in at least this many briefs is "generic": it matches by itself, not on the entry's topic.
GENERIC_DF = 2
# ... and on a real corpus that floor alone is most of the vocabulary, so "ubiquitous" is the
# sharper reading: a term in at least this share of briefs is what makes one entry match almost
# any brief. The two combine as max(GENERIC_DF, ceil(share * briefs)).
GENERIC_SHARE = 0.25
# Anchor stems spanning this many directories signal an entry covering more than one topic.
SPLIT_DIRS = 3
# This many *different* words each being the sole reason some brief recalled the entry means no
# single term drives it: the body is broad enough to match almost anything, so a term trim cannot
# help -- the entry itself is carrying several topics.
SPLIT_SOLE_TERMS = 5

LIMITS = [
    "The corpus has no relevance labels: a recall rate is how often the lexical fusion returned "
    "the entry, not how often it was right.",
    "Curation effects are simulated by re-running the fts/anchor *match* predicates on an "
    "in-memory copy of the entry; rank order, the RRF fusion and top-k cut-off are not re-run, "
    "so recall_rate_after is a bound.",
    "split is not simulated: it needs new entries, which is a store edit this module never makes.",
    "Helped counts are per verified task, and a task's pack needs a recall first, so the raw "
    "count is confounded by the recall rate -- helped_lift (helped_rate - recall_rate) is the "
    "only part that is evidence; at a dozen tasks it still cannot settle 'broadly useful'.",
]

_TOKEN = re.compile(r"[A-Za-z0-9_]+")


def _tokens(text) -> set:
    return {w.lower() for w in _TOKEN.findall(str(text or ""))}


def _entry_tokens(entry: dict) -> set:
    return _tokens(str(entry.get("title") or "") + " " + str(entry.get("body") or ""))


def _anchor_paths(entry: dict) -> list:
    """The entry's anchor paths as strings (mirrors ``memory._anchor_set``: dicts carry ``path``)."""
    out = []
    for a in entry.get("anchors") or []:
        if isinstance(a, dict) and a.get("path"):
            out.append(str(a["path"]))
        elif isinstance(a, str):
            out.append(a.split("#")[0])
    return out


def _stem(anchor) -> str:
    """The bare file stem an anchor matches on, lowercased (mirrors ``memory._anchor_stem``)."""
    name = str(anchor).rstrip("/").rsplit("/", 1)[-1]
    return (name.rsplit(".", 1)[0] if "." in name else name).lower()


def _anchor_dirs(entry: dict) -> set:
    return {a.rsplit("/", 1)[0] for a in _anchor_paths(entry) if "/" in a}


def shared_terms(entry: dict, corpus: list, min_df: int = 1) -> list:
    """Entry words that also occur in at least ``min_df`` briefs, sorted by breadth then name."""
    brief_sets = [_tokens(item.get("brief")) for item in corpus]
    df = {}
    for term in _entry_tokens(entry):
        df[term] = sum(1 for ws in brief_sets if term in ws)
    return sorted((t for t, n in df.items() if n >= max(1, min_df)), key=lambda t: (-df[t], t))


def generic_terms(entry: dict, corpus: list) -> list:
    """The words shared with a quarter or more of the briefs: what surfaces it on its own."""
    threshold = max(GENERIC_DF, math.ceil(len(corpus) * GENERIC_SHARE)) if corpus else GENERIC_DF
    return shared_terms(entry, corpus, min_df=threshold)


def _matched_terms(entry: dict, brief: str) -> set:
    """Entry words the query would match, mirroring memory's fts ``"word"*`` prefix semantics."""
    query = [w.lower() for w in _TOKEN.findall(str(brief or ""))]
    hay = _entry_tokens(entry)
    return {q for q in query if any(h.startswith(q) for h in hay)}


def sole_match_terms(entry: dict, per_brief: list) -> dict:
    """``{term: n}`` for recalled briefs this entry matched through exactly one word.

    This is the sharpest "why": an entry recalled by 40 briefs that each share one *different*
    word is not sharing an anchor idea, it is long enough to match anything. ``n`` counts briefs,
    so a term that is the sole reason for many briefs is the term curation must remove.
    """
    out: dict = {}
    for row in per_brief:
        if entry.get("id") not in (row.get("fused") or []):
            continue
        terms = _matched_terms(entry, row.get("brief"))
        if len(terms) == 1:
            term = next(iter(terms))
            out[term] = out.get(term, 0) + 1
    return {t: out[t] for t in sorted(out, key=lambda t: (-out[t], t))}


def driver_terms(entry: dict, per_brief: list) -> list:
    """The words that alone pull this entry into a brief's top-k, in at least two briefs."""
    sole = sole_match_terms(entry, per_brief)
    return [t for t, n in sole.items() if n >= 2]


def shared_anchors(entry: dict, entries: list) -> list:
    """Anchor stems of ``entry`` another entry also anchors or mentions in its text."""
    mine = {_stem(a) for a in _anchor_paths(entry)}
    out = set()
    for other in entries:
        if str(other.get("id")) == str(entry.get("id")):
            continue
        other_anchors = {_stem(a) for a in _anchor_paths(other)}
        text = _entry_tokens(other)
        out |= mine & other_anchors
        out |= {s for s in mine if s in text}
    return sorted(out)


def profile_entry(entry: dict, corpus: list, per_brief: list, helped: dict,
                  *, tasks_with: int = 0, entries=None) -> dict:
    """One entry's recall rate, per-arm surfacing, shared words/anchors and helped count."""
    briefs = len(per_brief)
    recalled = [row for row in per_brief if entry.get("id") in (row.get("fused") or [])]
    arms = {}
    for arm in ("fts", "anchor", "recency"):
        arms[arm] = sum(1 for row in recalled if entry.get("id") in (row.get("arms") or {}).get(arm, []))
    rate = len(recalled) / briefs if briefs else 0.0
    h = int((helped or {}).get(str(entry.get("id")), 0) or 0)
    h_rate = h / tasks_with if tasks_with else 0.0
    # Pack membership needs a recall first, so a raw helped count is confounded by the recall
    # rate: an entry in 84% of briefs is in most packs whatever its merit. Only the *excess* --
    # kept by tasks more often than the recall rate predicts -- is evidence of usefulness.
    lift = h_rate - rate
    if rate > OVER_HALF and lift <= 0:
        usefulness = "generic"
    elif h and lift > 0:
        usefulness = "useful"
    elif rate:
        usefulness = "rare"
    else:
        usefulness = "never_recalled"
    return {
        "id": str(entry.get("id") or ""),
        "title": str(entry.get("title") or ""),
        "recalled": len(recalled),
        "recall_rate": round(rate, 4),
        "briefs": briefs,
        "body_tokens": len(_TOKEN.findall(str(entry.get("body") or ""))),
        "arms": arms,
        "surfaced_by": [arm for arm in ("fts", "anchor", "recency") if arms[arm]],
        "shared_terms": shared_terms(entry, corpus),
        "generic_terms": generic_terms(entry, corpus),
        "sole_match_terms": sole_match_terms(entry, per_brief),
        "drivers": driver_terms(entry, per_brief),
        "shared_anchors": shared_anchors(entry, entries or []),
        "helped": h,
        "helped_rate": round(h_rate, 4),
        "helped_lift": round(lift, 4),
        "helped_confounded": rate > OVER_HALF,
        "tasks_with_candidates": tasks_with,
        "usefulness": usefulness,
    }


def curation_proposal(profile: dict, entry: dict, entries: list) -> dict:
    """The least-destructive curation that would explain the entry's reach -- a proposal only.

    ``keep`` when the helped signal says the entry is actually useful; otherwise ``split`` when
    the anchors span three or more directories *or* five or more different words each alone recall
    it (one entry carrying several topics, which trimming cannot fix); ``trim_generic_terms`` when
    its own words match briefs generically; ``narrow_anchors`` when its anchor stems are shared
    with another entry; and ``keep`` when none applies.
    """
    if profile["usefulness"] == "never_recalled":
        return {"action": "keep",
                "reason": "never recalled: there is no shared word or anchor to trim -- the fix "
                          "is adding a topical anchor, a store edit this module does not make",
                "trim": [], "drop_anchors": []}
    if profile["usefulness"] == "useful" and profile.get("helped_confounded"):
        return {"action": "keep",
                "reason": "kept by every verified task but also recalled almost everywhere: the "
                          "helped signal cannot separate 'broadly useful' from 'always in the "
                          "pack' at this sample size",
                "trim": [], "drop_anchors": []}
    if profile["usefulness"] == "useful":
        return {"action": "keep", "reason": "helped by verified tasks beyond its recall rate",
                "trim": [], "drop_anchors": []}
    dirs = _anchor_dirs(entry)
    sole = profile.get("sole_match_terms") or {}
    if len(dirs) >= SPLIT_DIRS:
        return {"action": "split",
                "reason": f"anchors span {len(dirs)} directories: {', '.join(sorted(dirs))}",
                "trim": [], "drop_anchors": []}
    if len(sole) >= SPLIT_SOLE_TERMS:
        top = list(sole)[:5]
        return {"action": "split",
                "reason": f"{len(sole)} different words each alone recall this entry "
                          f"({', '.join(top)}, ...): no single term to trim",
                "trim": [], "drop_anchors": []}
    generic = profile["generic_terms"]
    if generic:
        return {"action": "trim_generic_terms",
                "reason": "words shared with many briefs: " + ", ".join(generic),
                "trim": list(generic), "drop_anchors": []}
    if profile["shared_anchors"]:
        return {"action": "narrow_anchors",
                "reason": "anchor stems shared with another entry: "
                          + ", ".join(profile["shared_anchors"]),
                "trim": [], "drop_anchors": list(profile["shared_anchors"])}
    return {"action": "keep", "reason": "no shared words or anchors drive recall",
            "trim": [], "drop_anchors": []}


def _curated_copy(entry: dict, proposal: dict) -> dict:
    """An in-memory copy with the proposed generic words / shared-stem anchors removed.

    A trimmed word also drops the anchors that guess on the same stem: leaving ``tests/`` in
    place while removing the word "tests" would keep surfacing the entry through the anchor arm
    and the trim would measure as a no-op.
    """
    out = copy.deepcopy(entry)
    trim = set(proposal.get("trim") or [])
    if trim:
        for field in ("title", "body"):
            text = str(out.get(field) or "")
            out[field] = " ".join(w for w in _TOKEN.findall(text) if w.lower() not in trim)
    drop = set(proposal.get("drop_anchors") or []) | trim
    if drop:
        kept = []
        for a in out.get("anchors") or []:
            path = a.get("path") if isinstance(a, dict) else a
            if _stem(path) not in drop:
                kept.append(a)
        out["anchors"] = kept
    return out


def _surfaced(entry: dict, per_brief: list, fts_fn, anchor_fn) -> list:
    """The brief ids the two surfacing arms would return for ``entry`` (recency cannot add one)."""
    out = []
    for row in per_brief:
        brief = row.get("brief") or ""
        if (fts_fn is not None and fts_fn(entry, brief)) \
                or (anchor_fn is not None and anchor_fn(entry, brief) > 0):
            out.append(row.get("brief_id"))
    return out


def simulate_effect(entry: dict, per_brief: list, proposal: dict, *,
                    fts_fn=None, anchor_fn=None) -> dict:
    """Recount top-k recall on the proposed copy, keeping the observed baseline as the "before".

    Trimming words or anchors can only remove a match, never add one, so the honest simulation is
    conditional: of the briefs that recall the entry today, how many would still surface it as a
    candidate once curated? ``recall_rate_before`` is the measured fused top-k rate and
    ``recall_rate_after`` is that same set shrunk by the curated copy -- both over all briefs, so
    the delta is a bound on what words/anchors alone can achieve (rank order is not re-run).
    """
    recalled = [row.get("brief_id") for row in per_brief
                if entry.get("id") in (row.get("fused") or [])]
    base = {"simulated": False, "action": proposal.get("action"),
            "recalled_before": len(recalled), "still_surfaced": len(recalled),
            "recall_rate_before": round(len(recalled) / len(per_brief), 4) if per_brief else 0.0,
            "recall_rate_after": round(len(recalled) / len(per_brief), 4) if per_brief else 0.0,
            "delta": 0.0, "briefs_dropped": []}
    if proposal.get("action") not in ("trim_generic_terms", "narrow_anchors") \
            or (fts_fn is None and anchor_fn is None) or not per_brief:
        return base
    curated = _curated_copy(entry, proposal)
    rows = {row.get("brief_id"): row for row in per_brief}
    kept = [bid for bid in recalled
            if _surfaced(curated, [rows[bid]], fts_fn, anchor_fn)]
    rate_after = len(kept) / len(per_brief)
    return {"simulated": True, "action": proposal.get("action"),
            "recalled_before": len(recalled), "still_surfaced": len(kept),
            "recall_rate_before": base["recall_rate_before"],
            "recall_rate_after": round(rate_after, 4),
            "delta": round(rate_after - base["recall_rate_before"], 4),
            "briefs_dropped": [b for b in recalled if b not in kept]}


def analyze_entries(entries: list, corpus: list, per_brief: list, helped: dict, *,
                    tasks_with: int = 0, fts_fn=None, anchor_fn=None) -> dict:
    """Profile every store entry and, for each noise candidate, propose and simulate curation.

    ``entries`` / ``corpus`` / ``per_brief`` are the shapes ``recall_measure`` produces;
    ``fts_fn(entry, brief) -> bool`` and ``anchor_fn(entry, brief) -> int`` are the offline
    stand-ins for the two surfacing arms (recency cannot surface a candidate by itself).
    """
    entries = [dict(e) for e in entries or []]
    corpus = list(corpus or [])
    per_brief = list(per_brief or [])
    briefs = len(per_brief)

    profiles = {}
    for entry in entries:
        p = profile_entry(entry, corpus, per_brief, helped, tasks_with=tasks_with, entries=entries)
        proposal = curation_proposal(p, entry, entries)
        effect = simulate_effect(entry, per_brief, proposal,
                                 fts_fn=fts_fn, anchor_fn=anchor_fn)
        if effect["simulated"] and effect["delta"] == 0.0:
            # The proposed edit removes nothing: the matches come from many different words or
            # from a mechanism the edit does not touch. Say so instead of proposing a no-op.
            if proposal["action"] == "trim_generic_terms":
                proposal = {"action": "split",
                            "reason": "trimming the generic words drops no brief: each match "
                                      "comes from a different word, so this body covers several "
                                      "topics and no single term can be removed",
                            "trim": [], "drop_anchors": []}
            elif proposal["action"] == "narrow_anchors":
                proposal = {"action": "keep",
                            "reason": "the shared anchor stems never surface this entry alone "
                                      "(a spelled path or text match did), so narrowing them "
                                      "would change nothing",
                            "trim": [], "drop_anchors": []}
        p["curation"] = proposal
        p["effect"] = effect
        profiles[p["id"]] = p

    ids = sorted(profiles)
    noise = [mid for mid in ids if profiles[mid]["recall_rate"] > OVER_HALF]
    never = [mid for mid in ids if profiles[mid]["recalled"] == 0]

    # Why a noise list persists: in how many briefs did each arm surface *any* noise candidate?
    per_arm = {arm: sum(1 for row in per_brief
                        if set(noise) & set((row.get("arms") or {}).get(arm) or []))
               for arm in ("fts", "anchor", "recency")}

    limits = list(LIMITS)
    if not ids:
        limits.append("The memory store is empty or unreadable here: there are no entries to "
                      "profile. Run from the checkout that holds .agentkit/memory, or --root there.")
    return {
        "briefs": briefs,
        "store_entries": len(ids),
        "over_half": OVER_HALF,
        "noise_candidates": noise,
        "never_recalled": never,
        "arm_surfacing_counts": per_arm,
        "entries": profiles,
        "limits": limits,
    }


def _store_entries(root) -> list:
    from agentkit import memory
    from agentkit.core import Ctx

    root = Path(root).resolve()
    ctx = Ctx(root=root, cwd=root)
    mems = [m for m in memory.load_all(ctx) if not m.get("superseded_by") and memory.recallable(m, ctx)]
    return [{"id": str(m["id"]), "title": str(m.get("title") or ""),
             "body": str(m.get("body") or ""), "anchors": list(m.get("anchors") or [])}
            for m in sorted(mems, key=lambda m: str(m["id"]))]


def _arm_fns(root):
    """``(fts_fn, anchor_fn)`` over the live store, evaluated in memory and never written back.

    The textual arm cannot use the on-disk FTS index (its fingerprint is ids + timestamps, so a
    content-only edit would silently reuse the old index). ``fts_fn`` therefore reproduces the
    ``"word"*`` prefix semantics ``memory._fts_search`` sends to fts5 over the in-memory field
    text; the anchor arm calls the real ``memory.anchor_hits`` with the real ``_unique_stems``
    recomputed over the swapped store, so a dropped anchor changes the guess set too.
    """
    from agentkit import memory
    from agentkit.core import Ctx

    root = Path(root).resolve()
    ctx = Ctx(root=root, cwd=root)
    mems = [m for m in memory.load_all(ctx) if not m.get("superseded_by") and memory.recallable(m, ctx)]

    def swapped(entry):
        return [entry if str(m.get("id")) == str(entry.get("id")) else m for m in mems]

    def fts_fn(entry, brief):
        query = [w.lower() for w in memory._WORD.findall(str(brief or ""))]
        hay = {w.lower() for w in memory._WORD.findall(
            str(entry.get("title") or "") + " " + str(entry.get("body") or ""))}
        return any(h.startswith(q) for q in query for h in hay)

    def anchor_fn(entry, brief):
        store = swapped(entry)
        unique = memory._unique_stems(store)
        paths = set(memory._QPATH.findall(str(brief or "")))
        words = {w.lower() for w in memory._WORD.findall(str(brief or ""))}
        return memory.anchor_hits(entry.get("anchors"), paths, words, unique)

    return fts_fn, anchor_fn


def build(root, corpus_path) -> dict:
    """Run the real ``recall_measure`` once, then profile its noise candidates."""
    from eval import recall_measure

    root = Path(root).resolve()
    measured = recall_measure.measure(root, corpus_path)
    helped = recall_measure.helped_counts(root)
    fts_fn, anchor_fn = _arm_fns(root)
    return analyze_entries(_store_entries(root), recall_measure.load_corpus(corpus_path),
                           measured.get("per_brief") or [], helped.get("counts") or {},
                           tasks_with=helped.get("tasks_with_candidates", 0),
                           fts_fn=fts_fn, anchor_fn=anchor_fn)


def result_json(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def summary_line(result: dict) -> str:
    rows = ["id\trecalled/rate\tbody\tarms\tdrivers\tsole_terms\tgeneric\tshared_anchors\thelped"
            "\tusefulness\tcuration\teffect"]
    for mid in sorted(result.get("entries") or {}):
        e = result["entries"][mid]
        arms = ",".join(f"{arm}={e['arms'][arm]}" for arm in ("fts", "anchor", "recency")
                        if e["arms"][arm]) or "-"
        effect = e["effect"]
        delta = f"{effect['recall_rate_before']:.2f}->{effect['recall_rate_after']:.2f}" \
            if effect["simulated"] else "-"
        sole = e.get("sole_match_terms") or {}
        rows.append("\t".join([
            mid, f"{e['recalled']}/{e['briefs']} ({e['recall_rate']:.2f})",
            str(e.get("body_tokens", 0)), arms,
            ",".join(e.get("drivers") or []) or "-",
            str(len(sole)) + (" (" + ", ".join(list(sole)[:3]) + ")" if sole else ""),
            ",".join(e["generic_terms"]) or "-", ",".join(e["shared_anchors"]) or "-",
            f"{e['helped']}/{e['tasks_with_candidates']}", e["usefulness"],
            e["curation"]["action"], delta,
        ]))
    rows.append("noise_candidates\t" + (",".join(result["noise_candidates"]) or "-"))
    rows.append("never_recalled\t" + (",".join(result["never_recalled"]) or "-"))
    arm_counts = result.get("arm_surfacing_counts") or {}
    rows.append("arm_surfacing\t" + "\t".join(f"{a}={arm_counts.get(a, 0)}"
                                              for a in ("fts", "anchor", "recency")))
    rows.append("briefs\t" + str(result["briefs"]))
    for lim in result.get("limits") or []:
        rows.append("# " + lim)
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="deep dive on recall noise candidates")
    ap.add_argument("--root", default=".")
    ap.add_argument("--corpus", default="eval/corpus_real.json")
    ap.add_argument("--out", default="")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the summary table")
    a = ap.parse_args(argv)
    result = build(a.root, a.corpus)
    if a.out:
        Path(a.out).write_text(result_json(result), encoding="utf-8")
    print(result_json(result) if a.json else summary_line(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
