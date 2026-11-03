"""Hybrid retrieval: metadata filters, vectors, and full-text search.

The vector and lexical channels run independently in Postgres, then reciprocal-
rank fusion merges their candidates without comparing score scales. Full-text
search is a separate candidate source, so exact product and topic terms can
recover candidates that the embedding channel omitted.
"""

from __future__ import annotations

from typing import Any

import psycopg

from . import config, vector_store
from .corpora import CREATORS, Corpus
from .embeddings import get_cached_query_vector
from .models import Brief
from .scoring import expand_vertical, filter_hit
from .text_match import terms
from .topic_taxonomy import creator_topic_tags

#: How many candidates a filtered search must return before the filters are
#: relaxed.
#:
#: One, not a comfortable shortlist size. A brief that names an ICP and matches
#: two accounts has been answered precisely, and widening the filters to
#: manufacture a full page of results would trade two real leads for eight
#: records that do not fit. The relaxation exists for the brief that matches
#: nothing at all, and it reports itself when it happens.
MIN_FILTERED_RESULTS = 1
# Reciprocal-rank fusion keeps vector and keyword scores on comparable scales.
RRF_RANK_CONSTANT = 10
INTENT_RRF_WEIGHT = 2.0
LEXICAL_RRF_WEIGHT = 1.5
TOPIC_RRF_WEIGHT = 1.75
CONTEXT_RRF_WEIGHT = 1.0


def _channel_depth(top_k: int) -> int:
    """Fetch a wider pool per channel before fusing to the requested count."""
    return min(config.MAX_TOP_K, max(top_k, min(30, top_k * 3)))


def _creator_topic_candidates(conn, brief, query_vec, corpus, facet, filters, top_k, exclude_ids):
    if corpus.kind != "creator":
        return []
    topic_tags = creator_topic_tags(brief.intent_query_text())
    if not topic_tags:
        return []
    return vector_store.search(
        conn,
        query_embedding=query_vec,
        corpus=corpus,
        facet=facet,
        top_k=top_k,
        filters=filters,
        exclude_ids=exclude_ids,
        topic_tags=topic_tags,
    )


def similarity_sort(candidates: list[Any]) -> list[Any]:
    """Return a new list ordered by vector similarity, descending.

    A missing similarity counts as 0 so records that fall outside the
    embedding path still sort last instead of raising.
    """
    return sorted(candidates, key=lambda inf: -(inf.similarity or 0.0))


def resolve_facet(brief: Brief, corpus: Corpus) -> str | None:
    """The brief's facet value as a WHERE-clause value, or None for unfiltered.

    Two ways to end up unfiltered: a corpus that does not filter at all
    (prospects -- industry is something the ranker judges, not a constraint), or
    a brief whose facet is the corpus's "anything" value ("Any" for platform).
    Both mean the same thing to the query, so both collapse to None.
    """
    if not corpus.facet_is_hard_filter or corpus.facet_column is None:
        return None
    return None if brief.platform == "Any" else brief.platform


def resolve_filters(brief: Brief, corpus: Corpus) -> dict[str, Any]:
    """The corpus's structured filters, as {column: value}.

    A filter is only included when the brief actually asked for it. Values that
    mean "anything" -- an empty list, a blank string -- are excluded, because a
    WHERE clause on an empty set matches nothing and that is a different thing
    from not filtering.
    """
    resolved: dict[str, Any] = {}
    for spec in corpus.filters:
        value = getattr(brief, spec.brief_field, None)
        if not _is_requested(value):
            continue
        if spec.mode == "in" and isinstance(value, str):
            value = [value]
        if spec.column == corpus.vertical_column and isinstance(value, list):
            # The brief names a vertical; the column holds the industries inside
            # it. Without this, "logistics" matches one of three logistics
            # industries and the brief looks like it found nothing.
            value = expand_vertical(value, corpus.verticals)
        resolved[spec.column] = value
    return resolved


def filter_order(filters: dict[str, Any], corpus: Corpus) -> list[str]:
    """Filter columns in the order they are relaxed when a search comes back empty.

    Most selective first, so the filter that was doing the most work is the one
    dropped, and a brief that asks for too much still gets a result instead of
    an empty list.
    """
    order = {spec.column: spec.drop_order for spec in corpus.filters}
    return sorted(filters, key=lambda column: (order.get(column, 99), column))


def hybrid_retrieve(
    conn: psycopg.Connection,
    brief: Brief,
    top_k: int = 10,
    corpus: Corpus = CREATORS,
    query_vec=None,
    filters: dict[str, Any] | None = None,
    include_lexical: bool = False,
    include_topics: bool = False,
    exclude_ids: list[int] | None = None,
) -> list[Any]:
    """Fuse semantic and keyword candidates under the same explicit filters.

    `filters` overrides the brief's own resolved filters when given, which is how
    the relaxation path retries with fewer.
    """
    if query_vec is None:
        query_vec = get_cached_query_vector(brief.query_text())
    channel_k = _channel_depth(top_k) if include_lexical or include_topics else top_k
    resolved_filters = resolve_filters(brief, corpus) if filters is None else filters
    facet = resolve_facet(brief, corpus)
    semantic = vector_store.search(
        conn,
        query_embedding=query_vec,
        corpus=corpus,
        facet=facet,
        top_k=channel_k,
        filters=resolved_filters,
        exclude_ids=exclude_ids,
    )
    topics = _creator_topic_candidates(
        conn, brief, query_vec, corpus, facet, resolved_filters, channel_k, exclude_ids
    ) if include_topics else []
    lexical = []
    if include_lexical and corpus.lexical_fields and terms(brief.intent_query_text()):
        lexical = vector_store.search(
            conn,
            query_embedding=query_vec,
            corpus=corpus,
            facet=resolve_facet(brief, corpus),
            top_k=channel_k,
            filters=resolved_filters,
            exclude_ids=exclude_ids,
            lexical_text=brief.intent_query_text(),
        )
    channels = [(INTENT_RRF_WEIGHT, semantic, "intent")]
    if topics:
        channels.append((TOPIC_RRF_WEIGHT, topics, "topics"))
    if lexical:
        channels.append((LEXICAL_RRF_WEIGHT, lexical, "lexical"))
    return _fuse_ranked_channels(channels, top_k)


def dual_retrieve(
    conn: psycopg.Connection,
    brief: Brief,
    top_k: int = 10,
    corpus: Corpus = CREATORS,
    intent_vec=None,
    context_vec=None,
    filters: dict[str, Any] | None = None,
    include_lexical: bool = False,
    include_topics: bool = False,
    exclude_ids: list[int] | None = None,
) -> list[Any]:
    """Fuse intent, keyword, and reviewed-context results with intent primary."""
    if intent_vec is None:
        intent_vec = get_cached_query_vector(brief.intent_query_text())
    resolved = resolve_filters(brief, corpus) if filters is None else filters
    facet = resolve_facet(brief, corpus)
    channel_k = _channel_depth(top_k)
    intent = vector_store.search(
        conn, intent_vec, corpus, facet, channel_k, filters=resolved, exclude_ids=exclude_ids,
    )
    topics = _creator_topic_candidates(
        conn, brief, intent_vec, corpus, facet, resolved, channel_k, exclude_ids
    ) if include_topics else []
    lexical = []
    if include_lexical and corpus.lexical_fields and terms(brief.intent_query_text()):
        lexical = vector_store.search(
            conn, intent_vec, corpus, facet, channel_k, filters=resolved,
            lexical_text=brief.intent_query_text(),
            exclude_ids=exclude_ids,
        )
    contextual = vector_store.search(
        conn, context_vec, corpus, facet, channel_k, filters=resolved, exclude_ids=exclude_ids,
    )
    channels = [(INTENT_RRF_WEIGHT, intent, "intent")]
    if topics:
        channels.append((TOPIC_RRF_WEIGHT, topics, "topics"))
    if lexical:
        channels.append((LEXICAL_RRF_WEIGHT, lexical, "lexical"))
    if contextual:
        channels.append((CONTEXT_RRF_WEIGHT, contextual, "context"))
    return _fuse_ranked_channels(channels, top_k)


def _fuse_ranked_channels(channels: list[tuple[float, list[Any], str]], top_k: int) -> list[Any]:
    """Merge independent candidate lists without comparing unlike score scales."""
    fused: dict[Any, dict[str, Any]] = {}
    for weight, rows, source in channels:
        for rank, candidate in enumerate(rows, start=1):
            item = fused.setdefault(candidate.id, {
                "candidate": candidate,
                "score": 0.0,
                "ranks": {},
                "intent_similarity": None,
                "similarity": getattr(candidate, "similarity", None),
            })
            item["score"] += weight / (RRF_RANK_CONSTANT + rank)
            item["ranks"][source] = rank
            if source == "intent":
                item["intent_similarity"] = candidate.similarity
            elif item["intent_similarity"] is None:
                item["similarity"] = getattr(candidate, "similarity", item["similarity"])

    active_weight = sum(weight for weight, rows, _ in channels if rows)
    max_score = active_weight / (RRF_RANK_CONSTANT + 1) if active_weight else 1.0
    ranked = sorted(
        fused.values(),
        key=lambda item: (
            -item["score"],
            item["ranks"].get("intent", top_k + 1),
            item["ranks"].get("topics", top_k + 1),
            item["ranks"].get("lexical", top_k + 1),
            item["ranks"].get("context", top_k + 1),
        ),
    )[:top_k]
    candidates = []
    for item in ranked:
        candidate = item["candidate"]
        candidate.similarity = item["intent_similarity"] or item["similarity"]
        candidate.retrieval_score = min(1.0, item["score"] / max_score)
        candidate.retrieval_channels = tuple(item["ranks"])
        candidates.append(candidate)
    return candidates


def retrieve_with_filters(
    conn: psycopg.Connection,
    brief: Brief,
    top_k: int = 10,
    corpus: Corpus = CREATORS,
    query_vec=None,
    context_vec=None,
    include_lexical: bool = False,
    include_topics: bool = False,
    exclude_ids: list[int] | None = None,
) -> tuple[list[Any], list[str]]:
    """Retrieve, relaxing filters until the result is not empty.

    Returns the candidates and the list of filter columns that were dropped. The
    corpus is small enough that a strict filter can match nothing -- "fintech
    between 51 and 200 staff" is four companies -- and a brief that asks for
    something the corpus does not contain should come back with results and an
    explanation, not an empty page that looks like a broken search.
    """
    filters = resolve_filters(brief, corpus)

    def search(remaining_filters):
        if context_vec is None:
            return hybrid_retrieve(
                conn, brief, top_k, corpus, query_vec, remaining_filters,
                include_lexical=include_lexical,
                include_topics=include_topics,
                exclude_ids=exclude_ids,
            )
        return dual_retrieve(
            conn, brief, top_k, corpus,
            intent_vec=query_vec, context_vec=context_vec,
            filters=remaining_filters, include_lexical=include_lexical,
            include_topics=include_topics,
            exclude_ids=exclude_ids,
        )

    if not filters:
        candidates = search({})
        return attach_filter_reasons(brief, candidates, corpus), []

    order = filter_order(filters, corpus)
    # The filters are relaxed only until the search returns something, and
    # every filter dropped is reported. Relaxing further than that would widen
    # the answer away from the brief for the sake of a longer list.
    floor = min(top_k, MIN_FILTERED_RESULTS)
    for attempt in range(len(order) + 1):
        remaining = {k: v for k, v in filters.items() if k not in order[:attempt]}
        candidates = search(remaining)
        if len(candidates) >= floor or attempt == len(order):
            return attach_filter_reasons(brief, candidates, corpus), order[:attempt]
    return [], order


def attach_filter_reasons(brief: Brief, candidates: list[Any], corpus: Corpus) -> list[Any]:
    """Record which of the brief's filters each record satisfied.

    A filter that is applied but not shown reads as a filter the user did not
    ask for, which is worse than not filtering at all: they cannot tell whether
    a result is a good match or a survivor.
    """
    for candidate in candidates:
        hits = []
        for spec in corpus.filters:
            wanted = getattr(brief, spec.brief_field, None)
            if not _is_requested(wanted):
                continue
            value = getattr(candidate, spec.column, None)
            if spec.column.startswith("s."):
                value = getattr(candidate, spec.column.split(".", 1)[1], None)
            hit = filter_hit(value, wanted, spec.mode)
            if hit is not None:
                hits.append(f"{spec.label} {hit}")
        existing = list(getattr(candidate, "match_reasons", []) or [])
        try:
            candidate.match_reasons = hits + existing
        except AttributeError:
            pass
    return candidates


def rerank_candidates(
    brief: Brief,
    candidates: list[Any],
    corpus: Corpus = CREATORS,
    weight: float = config.RERANK_WEIGHT,
) -> list[Any]:
    """Reorder retrieved candidates by how well they match the brief's structured fields.

    The embedding answers "is this about the right thing". The rerank answers "is
    this about the right thing, for the right people" -- and it is deliberately a
    reorder, never an exclusion, because the fields it reads are estimates.
    A creator whose audience is "25-34" when the brief asked for "18-24" is a
    worse match, not a non-match.

    `weight` blends the match score into the similarity. It is a single constant
    because the similarity scale is narrow -- the corpus sits in a 0.78-0.88 band
    -- so a small number is a large number.
    """
    if not candidates or not corpus.rerank:
        return candidates

    scored = []
    for candidate in candidates:
        match, reasons = _match_score(brief, candidate, corpus)
        # getattr, not attribute access: a record that never went through the
        # embedding path has no similarity, and a missing value is a zero rather
        # than a crash in the middle of a run.
        retrieval_score = getattr(candidate, "retrieval_score", None)
        # Keep fused rank influence inside the corpus's historical cosine band.
        similarity = (
            0.78 + 0.10 * retrieval_score
            if retrieval_score is not None
            else (getattr(candidate, "similarity", 0.0) or 0.0)
        )
        final = similarity + weight * match
        scored.append((final, candidate, reasons))
    scored.sort(key=lambda item: -item[0])
    return [_attach(item[1], item[2]) for item in scored]


def _is_requested(value: Any) -> bool:
    """Whether a brief value asks for anything.

    A zero floor and an "any" preference both look like values but ask for
    nothing, and counting them would put weight in the denominator that no
    candidate can ever satisfy -- so every candidate would score lower and the
    comparison between them would shift for no reason.
    """
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value.strip() != "" and value.strip().lower() != "any"
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) > 0
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def _match_score(brief: Brief, candidate: Any, corpus: Corpus) -> tuple[float, list[str]]:
    """The weighted match score and the human-readable reasons behind it.

    The denominator is the weight of every field the brief *asked for*, not of
    the ones that matched. Dividing by the matched weight instead would score a
    candidate that satisfied one field perfectly at 1.0 -- the same as one that
    satisfied everything -- and a candidate matching nothing would be excluded
    from the average rather than counted as a failure. The score is "how much of
    what was asked for did this get".
    """
    total = 0.0
    requested = 0.0
    reasons: list[str] = []
    for spec in corpus.rerank:
        wanted = getattr(brief, spec.brief_field, None)
        if not _is_requested(wanted):
            continue
        value = getattr(candidate, spec.column, None)
        if corpus.real_data and value is None:
            continue
        requested += spec.weight
        score = spec.scorer(value, wanted)
        if score <= 0:
            continue
        total += score * spec.weight
        reasons.append(f"{spec.label} {round(score * 100)}%")
    if not requested:
        return 0.0, []
    return total / requested, reasons


def _attach(candidate: Any, reasons: list[str]) -> Any:
    """Record why a candidate matched, for the UI to show.

    Merged rather than replaced: the filter hits are attached first, and
    overwriting them with the rerank's reasons would silently drop the
    explanation of the filter that actually selected the record.
    """
    try:
        existing = list(getattr(candidate, "match_reasons", []) or [])
        candidate.match_reasons = existing + [r for r in reasons if r not in existing]
    except AttributeError:
        pass
    return candidate
