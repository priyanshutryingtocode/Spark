from __future__ import annotations

from api.serialization import candidate_key, summarize_record
from src.corpora import CREATORS, Corpus


def summarize_run(run: dict, corpus: Corpus = CREATORS) -> dict:
    return summarize_record(run, corpus)


def compare_runs(run_a: dict, run_b: dict, corpus: Corpus = CREATORS) -> dict:
    """Compare two runs of the same corpus. The caller owns the cross-corpus
    refusal; this only compares.
    """
    candidates_a = {candidate_key(i): i for i in run_a["result"]["candidates"]}
    candidates_b = {candidate_key(i): i for i in run_b["result"]["candidates"]}
    ranked_a = {entry["id"]: entry.get("rank", index) for index, entry in enumerate(run_a["result"]["ranked"], 1)}
    ranked_b = {entry["id"]: entry.get("rank", index) for index, entry in enumerate(run_b["result"]["ranked"], 1)}

    shared = [
        {
            "id": candidate["id"],
            "creator_key": key,
            # `label`, not `handle`: a company has none, and reading
            # candidate["handle"] off one is what this field exists to avoid.
            "label": _label(candidate, corpus),
        }
        for key, candidate in sorted(candidates_a.items())
        if key in candidates_b and candidate["id"] in ranked_a and candidate["id"] in ranked_b
    ]
    old_ranked = {
        candidate_key(candidate): candidate for candidate in candidates_a.values()
        if candidate["id"] in ranked_a
    }
    new_ranked = {
        candidate_key(candidate): candidate for candidate in candidates_b.values()
        if candidate["id"] in ranked_b
    }
    added = [
        _reference(key, new_ranked[key], corpus)
        for key in sorted(new_ranked.keys() - old_ranked.keys(), key=lambda item: ranked_b[new_ranked[item]["id"]])
    ]
    removed = [
        _reference(key, old_ranked[key], corpus)
        for key in sorted(old_ranked.keys() - new_ranked.keys(), key=lambda item: ranked_a[old_ranked[item]["id"]])
    ]
    rank_changes = [
        {
            **_reference(key, new_ranked[key], corpus),
            "previous_rank": ranked_a[old_ranked[key]["id"]],
            "current_rank": ranked_b[new_ranked[key]["id"]],
        }
        for key in sorted(old_ranked.keys() & new_ranked.keys(), key=lambda item: ranked_b[new_ranked[item]["id"]])
        if ranked_a[old_ranked[key]["id"]] != ranked_b[new_ranked[key]["id"]]
    ]

    return {
        "run_ids": [run_a["id"], run_b["id"]],
        "summary_a": summarize_run(run_a, corpus),
        "summary_b": summarize_run(run_b, corpus),
        "shared": shared,
        "added": added,
        "removed": removed,
        "rank_changes": rank_changes,
    }


def _label(candidate: dict, corpus: Corpus) -> str:
    if corpus.kind == "prospect":
        return str(candidate.get("name") or candidate.get("creator_key") or "")
    return str(candidate.get("handle") or candidate.get("name") or candidate.get("creator_key") or "")


def _reference(key: str, candidate: dict, corpus: Corpus) -> dict:
    return {"id": candidate["id"], "creator_key": key, "label": _label(candidate, corpus)}
