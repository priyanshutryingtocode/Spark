from __future__ import annotations

import asyncio
import logging
import os
import time
from html import escape
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from api.auth import current_user_id
from api.jobs.manager import JobManager, JobQueueFullError
from api.rate_limit import RateLimitExceeded, SlidingWindowRateLimiter
from api.repositories.postgres_run_repository import InvalidCursor, PostgresRunRepository
from api.schemas.models import (
    ComparisonRequest,
    CorpusKind,
    ComparisonResponse,
    DatasetMode,
    MatchJobRequest,
    MatchJobResponse,
    ContextExtractionRequest,
    ContextExtractionResponse,
    MatchFeedbackRequest,
    MatchFeedbackResponse,
    MatchFeedbackListResponse,
    RunCandidateControlRequest,
    RunCandidateControlListResponse,
    LookalikeRequest,
    LookalikeResponse,
    MetaResponse,
    RunDetail,
    RunListResponse,
    SaveMatchRequest,
    SavedMatchListResponse,
    SavedMatchResponse,
    SavedMatchUpdateRequest,
    SavedListCreateRequest,
    SavedListEntryCreateRequest,
    SavedListEntryUpdateRequest,
    SavedListListResponse,
    SavedListResponse,
    SavedListDetailResponse,
)
from api.serialization import (
    creator_to_snapshot,
    prospect_to_snapshot,
    run_detail,
    run_list_item,
    saved_match_response,
    saved_list_response,
    saved_list_detail_response,
)
from api.services.compare_service import compare_runs
from api.services.context_extractor import extract_product_context
from api.services.csv_export import build_csv, build_saved_list_csv
from src import config, vector_store
from src.corpora import ALL_KINDS, DEFAULT_KIND, KINDS, dataset_for_record, get_corpus, kind_for_record
from src.platforms import PLATFORMS

logger = logging.getLogger(__name__)


def _unavailable(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": code, "message": message},
    )


def _require_ready(request: Request, kind: str = DEFAULT_KIND, dataset: str | None = None) -> None:
    """The single readiness gate, so the two callers cannot disagree.

    These were two ladders over the same three conditions in a different order,
    and they did disagree: /health/ready reported NOT_READY where
    /match-jobs reported INDEX_NOT_READY for an empty index, so a client had to
    know two codes for one state. The mismatch check was also missing from the
    match path entirely, which is how a stale index reached ranking.

    `kind` matters for the last condition only. A corpus that has never been
    indexed has to fail here with its own name, or a Companies search on an
    unindexed corpus returns an empty shortlist and reads as "no companies match"
    -- which is a false statement about the data rather than about the app.
    """
    state = request.app.state
    noun = "creators" if kind == DEFAULT_KIND else "companies"
    if not state.database_available:
        raise _unavailable("DATABASE_UNAVAILABLE", f"The {noun} database is unavailable.")
    if state.index_model_mismatch:
        raise _unavailable(
            "INDEX_MODEL_MISMATCH",
            f"The {noun} index was built with a different embedding model than "
            f"{config.EMBED_MODEL}. It must be re-embedded before matching works.",
        )
    if _count_for(state, kind, dataset) <= 0:
        raise _unavailable("NOT_READY", f"The {noun} index is not ready.")


def create_app(
    repository=None,
    job_manager=None,
    initialize_database: bool = True,
    indexed_count: int | None = None,
    indexed_counts: dict[str, int] | None = None,
) -> FastAPI:
    ip_rate_limiter = SlidingWindowRateLimiter(
        config.MAX_MATCH_JOBS_PER_IP_PER_HOUR,
        window_seconds=3600,
    )
    context_rate_limiter = SlidingWindowRateLimiter(20, window_seconds=3600)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if config.APP_ENV in {"demo", "production"}:
            _validate_public_configuration()
        repo = application.state.run_repository
        manager = application.state.job_manager
        application.state.db_ready = False
        application.state.database_available = False
        application.state.index_model_mismatch = False
        application.state.indexed_count = indexed_count or 0
        # Keep the legacy count creator-only; never infer other corpus counts from it.
        # Database initialization replaces this seed with actual per-corpus counts.
        application.state.indexed_counts = (
            indexed_counts
            if indexed_counts is not None
            else ({DEFAULT_KIND: indexed_count} if indexed_count else {})
        )
        application.state.index_checked_at = 0.0
        application.state.startup_error = None
        if initialize_database:
            repo = repo or PostgresRunRepository()
            application.state.run_repository = repo
            try:
                if config.RUN_SCHEMA_ON_STARTUP:
                    counted = await asyncio.to_thread(_initialize_database, repo)
                else:
                    counted = await asyncio.to_thread(_check_database)
                application.state.indexed_counts = counted
                application.state.indexed_count = counted.get(DEFAULT_KIND, 0)
                application.state.database_available = True
                application.state.index_checked_at = time.monotonic()
                application.state.db_ready = application.state.indexed_count > 0
            except vector_store.IndexModelMismatch as exc:
                application.state.database_available = True
                application.state.index_model_mismatch = True
                application.state.indexed_count = 0
                application.state.db_ready = False
                application.state.startup_error = "INDEX_MODEL_MISMATCH"
                logger.error("Creator index needs a reindex: %s", exc)
            except Exception as exc:
                application.state.database_available = False
                application.state.startup_error = type(exc).__name__
                logger.warning("API startup dependency check failed: %s", type(exc).__name__)
        else:
            application.state.database_available = repo is not None
            application.state.db_ready = application.state.database_available and application.state.indexed_count > 0
        if manager is None and repo is not None:
            # Jobs are in-process. The free tier cannot afford a worker, so a
            # restart loses an in-flight match; completed runs are persisted.
            manager = JobManager(
                repo,
                max_jobs=config.MAX_MEMORY_JOBS,
            )
            application.state.job_manager = manager
        yield
        if manager is not None:
            manager.shutdown()

    application = FastAPI(
        title="Influencer Matcher API",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.run_repository = repository
    application.state.job_manager = job_manager
    application.state.db_ready = False
    application.state.database_available = repository is not None
    application.state.indexed_count = indexed_count or 0
    application.state.index_checked_at = 0.0
    application.state.startup_error = None
    application.state.uses_database = initialize_database
    application.state.index_model_mismatch = False

    origins = [
        origin.strip()
        for origin in os.environ.get("CORS_ALLOWED_ORIGINS", "http://localhost:5173").split(",")
        if origin.strip()
    ]
    application.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization"],
    )

    @application.get("/", response_class=HTMLResponse, include_in_schema=False)
    def service_home():
        app_url = next((origin for origin in origins if origin.startswith("https://")), None)
        workspace_link = (
            f'<a class="action action-primary" href="{escape(app_url, quote=True)}">Open Spark</a>'
            if app_url
            else ""
        )
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#0c0e10">
  <meta name="description" content="Spark matching service for creator and company intelligence.">
  <title>Spark — Matching service</title>
  <style>
    :root {{ color-scheme: dark; font-family: "Segoe UI", "Helvetica Neue", Arial, sans-serif; color: #eef1f2; background: #0c0e10; font-synthesis: none; text-rendering: optimizeLegibility; }}
    * {{ box-sizing: border-box; }}
    body {{ min-width: 320px; min-height: 100vh; margin: 0; background: #0c0e10; }}
    a {{ color: inherit; }}
    .page {{ display: flex; min-height: 100vh; flex-direction: column; }}
    .wrap {{ width: min(100% - 48px, 1160px); margin-inline: auto; }}
    header {{ border-bottom: 1px solid #2d363d; }}
    .masthead {{ display: flex; min-height: 76px; align-items: center; justify-content: space-between; gap: 24px; }}
    .brand {{ color: #f0f1f2; font-family: Georgia, "Times New Roman", serif; font-size: 27px; letter-spacing: -.04em; text-decoration: none; }}
    .service-label, .eyebrow, .footer-label {{ color: #91a0aa; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11px; font-weight: 600; letter-spacing: .13em; text-transform: uppercase; }}
    .service-label {{ display: inline-flex; align-items: center; gap: 10px; }}
    .service-label::before {{ width: 7px; height: 7px; border-radius: 50%; background: #5eb8f5; content: ""; }}
    main {{ flex: 1; }}
    .hero {{ padding-block: clamp(84px, 14vh, 150px) 88px; }}
    .eyebrow {{ margin: 0 0 24px; color: #5eb8f5; }}
    h1 {{ max-width: 900px; margin: 0; color: #f0f1f2; font-family: "Newsreader", "Iowan Old Style", Georgia, serif; font-size: clamp(48px, 7.5vw, 88px); font-weight: 400; letter-spacing: -.045em; line-height: .99; text-wrap: balance; }}
    .lead {{ max-width: 630px; margin: 30px 0 0; color: #b8c0c6; font-size: clamp(16px, 1.8vw, 19px); line-height: 1.7; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 12px; margin-top: 34px; }}
    .action {{ display: inline-flex; min-height: 46px; align-items: center; justify-content: center; padding: 0 18px; border: 1px solid #45515a; color: #e8ecef; font-size: 14px; font-weight: 600; text-decoration: none; transition: background-color 140ms ease, border-color 140ms ease; }}
    .action:hover {{ border-color: #748693; background: #151a1e; }}
    .action-primary {{ border-color: #5eb8f5; color: #0c0e10; background: #5eb8f5; }}
    .action-primary:hover {{ border-color: #8fd0ff; background: #8fd0ff; }}
    .action:focus-visible {{ outline: 2px solid #8fd0ff; outline-offset: 3px; }}
    .details {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); margin-top: 26px; border-top: 1px solid #2d363d; }}
    .detail {{ padding: 20px 24px 20px 0; }}
    .detail + .detail {{ padding-left: 24px; border-left: 1px solid #2d363d; }}
    .detail h2 {{ margin: 0; color: #eef1f2; font-size: 15px; font-weight: 600; }}
    .detail p {{ margin: 8px 0 0; color: #929ca4; font-size: 13px; line-height: 1.6; }}
    .detail a {{ color: #8fc8ee; text-decoration: none; }}
    .detail a:hover {{ color: #b2ddf8; text-decoration: underline; text-underline-offset: 3px; }}
    footer {{ border-top: 1px solid #2d363d; }}
    .footer-inner {{ display: flex; min-height: 64px; align-items: center; justify-content: space-between; gap: 16px; color: #818b93; font-size: 12px; }}
    @media (max-width: 640px) {{
      .wrap {{ width: min(100% - 36px, 1160px); }}
      .masthead {{ min-height: 66px; }}
      .service-label {{ font-size: 9px; letter-spacing: .09em; }}
      .hero {{ padding-block: 78px 64px; }}
      .eyebrow {{ margin-bottom: 18px; }}
      h1 {{ font-size: clamp(46px, 13vw, 64px); }}
      .lead {{ margin-top: 22px; }}
      .actions {{ margin-top: 26px; }}
      .details {{ grid-template-columns: 1fr; margin-top: 30px; }}
      .detail, .detail + .detail {{ padding: 17px 0; border-left: 0; }}
      .detail + .detail {{ border-top: 1px solid #2d363d; }}
      .footer-inner {{ min-height: 58px; }}
    }}
    @media (prefers-reduced-motion: reduce) {{ *, *::before, *::after {{ scroll-behavior: auto !important; transition-duration: .01ms !important; }} }}
  </style>
</head>
<body>
  <div class="page">
    <header><div class="wrap masthead"><a class="brand" href="/">Spark</a><span class="service-label">Matching service</span></div></header>
    <main class="wrap">
      <section class="hero" aria-labelledby="title">
        <p class="eyebrow">Creator and company intelligence</p>
        <h1 id="title">From a rough brief to a shortlist you can defend.</h1>
        <p class="lead">Spark ranks creator and company matches, with the evidence behind each recommendation. This service powers the Spark workspace.</p>
        <div class="actions">{workspace_link}<a class="action" href="/docs">API reference</a></div>
        <div class="details">
          <section class="detail"><h2>Service status</h2><p>The matching API is responding. For a lightweight health check, visit <a href="/health/live">/health/live</a>.</p></section>
          <section class="detail"><h2>For developers</h2><p>Explore available endpoints and schemas in the <a href="/docs">API reference</a>.</p></section>
        </div>
      </section>
    </main>
    <footer><div class="wrap footer-inner"><span>Spark</span><span class="footer-label">Matching API</span></div></footer>
  </div>
</body>
</html>"""

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        if errors:
            first = errors[0]
            location = ".".join(str(part) for part in first.get("loc", []))
            message = first.get("msg", "Invalid request.")
            if location:
                message = f"{location}: {message}"
        else:
            message = "Invalid request."
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": "VALIDATION_ERROR", "message": message}},
        )

    @application.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception):
        logger.error("Unhandled API error: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "INTERNAL_ERROR",
                    "message": "The API could not complete the request.",
                }
            },
        )

    @application.get("/health/live")
    def live():
        return {"status": "ok", "memory_rss_mb": _rss_mb()}

    @application.get("/health/ready")
    def ready(request: Request):
        _refresh_index_state(request)
        _require_ready(request)
        return {
            "status": "ready",
            "database": True,
            "indexed_creator_count": request.app.state.indexed_count,
            "embedding_model": config.EMBED_MODEL,
            "embed_dimensions": config.EMBED_DIMENSIONS,
            "memory_rss_mb": _rss_mb(),
        }

    @application.get("/api/v1/meta", response_model=MetaResponse)
    def meta(request: Request, kind: CorpusKind = DEFAULT_KIND, dataset: DatasetMode | None = None):
        _refresh_index_state(request)
        selected_dataset = dataset or config.DATASET_MODE
        corpus = get_corpus(kind, selected_dataset)
        return {
            # A corpus without this facet gets no options, since it cannot filter on them.
            "platforms": ["Any", *PLATFORMS] if corpus.facet_column == "platform" else [],
            "defaults": {
                # Keep optional brief fields empty; non-empty defaults would alter every search.
                # Starter prompts belong in the UI, not in the API configuration.
                "goal": "",
                "audience": "",
                "vibe": "",
                "top_k": config.DEFAULT_TOP_K_RETRIEVAL,
                "top_n": config.DEFAULT_TOP_N_RANKED,
            },
            "limits": {
                "top_k_min": 1,
                "top_k_max": config.MAX_TOP_K,
                "top_n_min": 1,
                "top_n_max": config.MAX_TOP_K,
                "audience_max_length": config.AUDIENCE_MAX_LENGTH,
                "vibe_max_length": config.VIBE_MAX_LENGTH,
                "goal_min_length": config.MIN_GOAL_LENGTH,
                "goal_max_length": config.MAX_GOAL_LENGTH,
            },
            "index": {
                # Report readiness from the selected corpus count, matching the request gate.
                "status": (
                    "reindex_required"
                    if request.app.state.index_model_mismatch
                    else "ready" if _count_for(request.app.state, kind, selected_dataset) > 0 else "unavailable"
                ),
                "count": _count_for(request.app.state, kind, selected_dataset),
                "embedding_model": config.EMBED_MODEL,
                "embed_dimensions": config.EMBED_DIMENSIONS,
            },
            "ranking": {
                "model": config.GEN_MODEL,
                "fit_levels": ["strong", "partial", "weak", "unknown"],
            },
            "dataset": selected_dataset,
        }

    @application.post(
        "/api/v1/match-jobs",
        response_model=MatchJobResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def create_match_job(payload: MatchJobRequest, request: Request):
        corpus = get_corpus(payload.kind, payload.dataset)
        _validate_brief(payload.brief.goal, payload.brief.platform, corpus)
        owner_id = current_user_id(request)
        _refresh_index_state(request)
        _require_ready(request, corpus.kind, payload.dataset)
        manager = request.app.state.job_manager
        if manager is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "MATCH_SERVICE_UNAVAILABLE", "message": "The match service is unavailable."},
            )
        if config.APP_ENV == "demo":
            try:
                ip_rate_limiter.check(_client_ip(request))
            except RateLimitExceeded as exc:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail={"code": "MATCH_IP_RATE_LIMIT", "message": "The demo match limit has been reached for this network."},
                ) from exc
        try:
            brief = payload.brief.to_domain()
            steering = {}
            if payload.based_on_run_id:
                previous = _repository(request).get(payload.based_on_run_id, owner_id=owner_id)
                if previous is None:
                    raise _not_found("RUN_NOT_FOUND", "The source run was not found.")
                if kind_for_record(previous) != corpus.kind or dataset_for_record(previous) != payload.dataset:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={"code": "INCOMPATIBLE_SOURCE_RUN", "message": "Refinement must use the same panel and data source as its source run."},
                    )
                available = {candidate.get("id") for candidate in (previous.get("result") or {}).get("candidates", [])}
                if not (set(payload.pinned_ids) | set(payload.excluded_ids)).issubset(available):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={"code": "INVALID_RUN_CONTROL", "message": "A pinned or excluded match was not found in the source run."},
                    )
                steering = {
                    "based_on_run_id": payload.based_on_run_id,
                    "pinned_ids": payload.pinned_ids,
                    "excluded_ids": payload.excluded_ids,
                }
            return manager.submit(brief, payload.params, owner_id=owner_id, corpus=corpus, steering=steering)
        except JobQueueFullError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": "MATCH_QUEUE_FULL", "message": "The match queue is full. Try again shortly."},
            ) from exc

    @application.post(
        "/api/v1/product-context/extract",
        response_model=ContextExtractionResponse,
    )
    def extract_context(payload: ContextExtractionRequest, request: Request):
        owner_id = current_user_id(request)
        try:
            context_rate_limiter.check(owner_id or _client_ip(request))
        except RateLimitExceeded as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": "CONTEXT_RATE_LIMIT", "message": "The context extraction limit has been reached. Try again later."},
            ) from exc
        try:
            return extract_product_context(payload.text.strip(), payload.kind)
        except Exception as exc:
            logger.warning("Product context extraction failed: %s", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"code": "CONTEXT_EXTRACTION_FAILED", "message": "Could not extract product context. Check the text and try again."},
            ) from exc

    @application.get("/api/v1/match-jobs/{job_id}", response_model=MatchJobResponse)
    def get_match_job(job_id: UUID, request: Request):
        owner_id = current_user_id(request)
        manager = request.app.state.job_manager
        job = manager.get(job_id, owner_id=owner_id) if manager else None
        if job is None:
            raise _not_found("MATCH_JOB_NOT_FOUND", "Match job not found.")
        return job

    @application.get("/api/v1/runs", response_model=RunListResponse)
    def list_runs(
        request: Request,
        limit: int = Query(default=20, ge=1, le=100),
        cursor: str | None = None,
        kind: CorpusKind | None = None,
    ):
        owner_id = current_user_id(request)
        try:
            repository = _repository(request)
            records, next_cursor = repository.list(
                limit=limit, cursor=cursor, owner_id=owner_id, kind=kind,
            )
        except InvalidCursor as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_CURSOR", "message": str(exc)},
            ) from exc
        return {
            "items": [run_list_item(record) for record in records],
            "next_cursor": next_cursor,
        }

    @application.get("/api/v1/runs/{run_id}/export.csv")
    def export_run(run_id: UUID, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        record = repository.get(run_id, owner_id=owner_id)
        if record is None:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        return Response(
            content=build_csv(record),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="shortlist-{run_id}.csv"'},
        )

    @application.get("/api/v1/runs/{run_id}", response_model=RunDetail)
    def get_run(run_id: UUID, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        record = repository.get(run_id, owner_id=owner_id)
        if record is None:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        return run_detail(record)

    @application.delete("/api/v1/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_run(run_id: UUID, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        deleted = repository.delete(run_id, owner_id=owner_id)
        if not deleted:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @application.post("/api/v1/comparisons", response_model=ComparisonResponse)
    def compare(payload: ComparisonRequest, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        run_a = repository.get(payload.run_id_a, owner_id=owner_id)
        run_b = repository.get(payload.run_id_b, owner_id=owner_id)
        if run_a is None or run_b is None:
            raise _not_found("RUN_NOT_FOUND", "One or both runs were not found.")
        # Refused rather than answered. The comparison joins the two runs on
        # candidate keys and differences their summaries; across two corpora
        # every key is distinct, so the honest answer is an empty overlap and
        # a meaningless delta row rather than a 200. Silently succeeding here
        # would look like "these two briefs found nothing in common".
        kind_a = kind_for_record(run_a)
        kind_b = kind_for_record(run_b)
        if kind_a != kind_b:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "CROSS_CORPUS_COMPARE",
                    "message": "Both runs must come from the same panel. "
                               f"One searched {kind_a} and the other {kind_b}.",
                },
            )
        dataset_a = dataset_for_record(run_a)
        dataset_b = dataset_for_record(run_b)
        if dataset_a != dataset_b:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "CROSS_DATASET_COMPARE",
                    "message": "Both runs must use the same data source.",
                },
            )
        return compare_runs(run_a, run_b, get_corpus(kind_a, dataset_a))

    @application.get("/api/v1/saved-matches", response_model=SavedMatchListResponse)
    def list_saved_matches(request: Request, kind: CorpusKind | None = None):
        owner_id = current_user_id(request)
        repository = _repository(request)
        records = repository.list_saved_matches(owner_id=owner_id, kind=kind)
        return {"items": [saved_match_response(record) for record in records]}

    @application.post(
        "/api/v1/saved-matches",
        response_model=SavedMatchResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def save_match(payload: SaveMatchRequest, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        record = repository.save_match(payload.run_id, payload.candidate_id, owner_id=owner_id)
        if record is None:
            raise _not_found("RUN_MATCH_NOT_FOUND", "Match not found in your run.")
        return saved_match_response(record)

    @application.patch("/api/v1/saved-matches/{saved_id}", response_model=SavedMatchResponse)
    def update_saved_match(saved_id: UUID, payload: SavedMatchUpdateRequest, request: Request):
        owner_id = current_user_id(request)
        record = _repository(request).update_saved_match(
            saved_id,
            owner_id=owner_id,
            status=payload.status,
            note=payload.note,
        )
        if record is None:
            raise _not_found("SAVED_MATCH_NOT_FOUND", "Saved match not found.")
        return saved_match_response(record)

    @application.get("/api/v1/saved-lists", response_model=SavedListListResponse)
    def list_saved_lists(request: Request, kind: CorpusKind | None = None):
        owner_id = current_user_id(request)
        records = _repository(request).list_saved_lists(owner_id=owner_id, kind=kind)
        return {"items": [saved_list_response(record) for record in records]}

    @application.post(
        "/api/v1/saved-lists",
        response_model=SavedListResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_saved_list(payload: SavedListCreateRequest, request: Request):
        record = _repository(request).create_saved_list(
            payload.name, payload.kind, owner_id=current_user_id(request),
        )
        if record is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "SAVED_LIST_EXISTS", "message": "A list with this name already exists."},
            )
        return saved_list_response(record)

    @application.get("/api/v1/saved-lists/{list_id}", response_model=SavedListDetailResponse)
    def get_saved_list(list_id: UUID, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        record = repository.get_saved_list(list_id, owner_id=owner_id)
        if record is None:
            raise _not_found("SAVED_LIST_NOT_FOUND", "Saved list not found.")
        entries = repository.list_saved_list_entries(list_id, owner_id=owner_id) or []
        return saved_list_detail_response(record, entries)

    @application.delete("/api/v1/saved-lists/{list_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_saved_list(list_id: UUID, request: Request):
        if not _repository(request).delete_saved_list(list_id, owner_id=current_user_id(request)):
            raise _not_found("SAVED_LIST_NOT_FOUND", "Saved list not found.")

    @application.post(
        "/api/v1/saved-lists/{list_id}/items",
        response_model=SavedListDetailResponse,
    )
    def add_saved_list_item(list_id: UUID, payload: SavedListEntryCreateRequest, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        entry = repository.add_saved_list_entry(list_id, payload.saved_id, owner_id=owner_id)
        if entry is None:
            raise _not_found("SAVED_LIST_ITEM_NOT_FOUND", "List or saved match not found.")
        if entry.get("error") == "SAVED_LIST_DATASET_MISMATCH":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": entry["error"], "message": "A list can only contain matches from one data source."},
            )
        record = repository.get_saved_list(list_id, owner_id=owner_id)
        if record is None:
            raise _not_found("SAVED_LIST_NOT_FOUND", "Saved list not found.")
        entries = repository.list_saved_list_entries(list_id, owner_id=owner_id) or []
        return saved_list_detail_response(record, entries)

    @application.patch(
        "/api/v1/saved-lists/{list_id}/items/{saved_id}", response_model=SavedListDetailResponse,
    )
    def update_saved_list_item(
        list_id: UUID, saved_id: UUID, payload: SavedListEntryUpdateRequest, request: Request,
    ):
        owner_id = current_user_id(request)
        repository = _repository(request)
        entry = repository.update_saved_list_entry(
            list_id, saved_id, owner_id=owner_id, status=payload.status, note=payload.note,
        )
        if entry is None:
            raise _not_found("SAVED_LIST_ITEM_NOT_FOUND", "Saved match is not in this list.")
        record = repository.get_saved_list(list_id, owner_id=owner_id)
        if record is None:
            raise _not_found("SAVED_LIST_NOT_FOUND", "Saved list not found.")
        entries = repository.list_saved_list_entries(list_id, owner_id=owner_id) or []
        return saved_list_detail_response(record, entries)

    @application.delete(
        "/api/v1/saved-lists/{list_id}/items/{saved_id}", status_code=status.HTTP_204_NO_CONTENT,
    )
    def remove_saved_list_item(list_id: UUID, saved_id: UUID, request: Request):
        if not _repository(request).delete_saved_list_entry(
            list_id, saved_id, owner_id=current_user_id(request),
        ):
            raise _not_found("SAVED_LIST_ITEM_NOT_FOUND", "Saved match is not in this list.")

    @application.get("/api/v1/saved-lists/{list_id}/export.csv")
    def export_saved_list(list_id: UUID, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        record = repository.get_saved_list(list_id, owner_id=owner_id)
        if record is None:
            raise _not_found("SAVED_LIST_NOT_FOUND", "Saved list not found.")
        entries = repository.list_saved_list_entries(list_id, owner_id=owner_id) or []
        csv_name = "".join(char.lower() if char.isalnum() else "-" for char in record["name"]).strip("-")
        return Response(
            content=build_saved_list_csv(record["kind"], entries),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{csv_name or "saved-list"}.csv"'},
        )

    @application.get("/api/v1/runs/{run_id}/feedback", response_model=MatchFeedbackListResponse)
    def list_match_feedback(run_id: UUID, request: Request):
        owner_id = current_user_id(request)
        records = _repository(request).list_match_feedback(run_id, owner_id=owner_id)
        if records is None:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        return {"run_id": run_id, "items": records}

    @application.get("/api/v1/runs/{run_id}/controls", response_model=RunCandidateControlListResponse)
    def list_candidate_controls(run_id: UUID, request: Request):
        owner_id = current_user_id(request)
        records = _repository(request).list_candidate_controls(run_id, owner_id=owner_id)
        if records is None:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        return {"run_id": run_id, "items": records}

    @application.post("/api/v1/run-controls", response_model=RunCandidateControlListResponse)
    def save_candidate_control(payload: RunCandidateControlRequest, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        run = repository.get(payload.run_id, owner_id=owner_id)
        if run is None:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        candidates = (run.get("result") or {}).get("candidates", [])
        if not any(candidate.get("id") == payload.candidate_id for candidate in candidates):
            raise _not_found("RUN_MATCH_NOT_FOUND", "Match not found in your run.")
        repository.save_candidate_control(
            payload.run_id, payload.candidate_id, run["kind"], payload.action, owner_id=owner_id,
        )
        return {"run_id": payload.run_id, "items": repository.list_candidate_controls(payload.run_id, owner_id=owner_id)}

    @application.post("/api/v1/match-feedback", response_model=MatchFeedbackResponse)
    def submit_match_feedback(payload: MatchFeedbackRequest, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        run = repository.get(payload.run_id, owner_id=owner_id)
        if run is None:
            raise _not_found("RUN_NOT_FOUND", "Run not found.")
        candidates = (run.get("result") or {}).get("candidates", [])
        if not any(candidate.get("id") == payload.candidate_id for candidate in candidates):
            raise _not_found("RUN_MATCH_NOT_FOUND", "Match not found in your run.")
        feedback = repository.save_match_feedback(
            payload.run_id,
            payload.candidate_id,
            run["kind"],
            payload.rating,
            payload.reason,
            owner_id=owner_id,
        )
        return feedback

    @application.post("/api/v1/lookalikes", response_model=LookalikeResponse)
    def find_lookalikes(payload: LookalikeRequest, request: Request):
        current_user_id(request)
        corpus = get_corpus(payload.kind, payload.dataset)
        _refresh_index_state(request)
        _require_ready(request, corpus.kind, payload.dataset)
        with vector_store.get_connection() as conn:
            candidates = vector_store.search_similar_to_record(
                conn,
                candidate_id=payload.candidate_id,
                corpus=corpus,
                top_k=payload.top_k,
            )
        if candidates is None:
            raise _not_found("PROFILE_NOT_FOUND", "Profile not found in the selected index.")
        serialize = creator_to_snapshot if corpus.kind == "creator" else prospect_to_snapshot
        return {
            "kind": corpus.kind,
            "dataset": payload.dataset,
            "source_id": payload.candidate_id,
            "candidates": [serialize(candidate) for candidate in candidates],
        }

    @application.delete("/api/v1/saved-matches/{saved_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_saved_match(saved_id: UUID, request: Request):
        owner_id = current_user_id(request)
        repository = _repository(request)
        if not repository.delete_saved_match(saved_id, owner_id=owner_id):
            raise _not_found("SAVED_MATCH_NOT_FOUND", "Saved match not found.")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return application


def _validate_public_configuration() -> None:
    missing = []
    if not config.AUTH_REQUIRED:
        missing.append("AUTH_REQUIRED=true")
    if not config.DATABASE_URL:
        missing.append("DATABASE_URL")
    if not config.GEMINI_API_KEY:
        missing.append("GEMINI_API_KEY")
    if not config.SUPABASE_URL:
        missing.append("SUPABASE_URL")
    if not (config.SUPABASE_JWT_SECRET or config.SUPABASE_JWKS_URL):
        missing.append("SUPABASE_JWT_SECRET or SUPABASE_JWKS_URL")
    if not os.environ.get("CORS_ALLOWED_ORIGINS", "").strip():
        missing.append("CORS_ALLOWED_ORIGINS")
    if missing:
        raise RuntimeError("Public deployment configuration is missing: " + ", ".join(missing))


def _count_all_corpora(conn) -> dict[str, int]:
    """Every corpus's row count, in one connection.

    Both startup probes and `_refresh_index_state` use this so there is a single
    definition of "how many records are indexed". Counting only the creator table
    and letting the next refresh fill in the rest leaves the company panel showing
    an empty index for as long as the refresh cache holds.
    """
    counts = {
        f"{'real' if corpus.real_data else 'synthetic'}:{corpus.kind}":
            vector_store.count_records(conn, table=corpus.table)
        for corpus in ALL_KINDS
    }
    counts.update({kind: counts[f"{config.DATASET_MODE}:{kind}"] for kind in KINDS})
    return counts


def _initialize_database(repository) -> dict[str, int]:
    repository.ensure_schema()
    with vector_store.get_connection() as conn:
        vector_store.init_schema(conn)
        for corpus in ALL_KINDS:
            vector_store.assert_index_matches_config(conn, table=corpus.table)
        return _count_all_corpora(conn)


def _check_database() -> dict[str, int]:
    with vector_store.get_connection() as conn:
        for corpus in ALL_KINDS:
            vector_store.assert_index_matches_config(conn, table=corpus.table)
        return _count_all_corpora(conn)


def _rss_mb() -> float | None:
    """Current resident set size in MB, or None where /proc is unavailable.

    The free service dies at 512 MB, so the number that matters is what the
    process is holding right now, not its peak.
    """
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            resident_pages = int(handle.read().split()[1])
        return round(resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 1)
    except (OSError, IndexError, ValueError):
        return None


def _refresh_index_state(request: Request) -> None:
    application = request.app
    if not application.state.uses_database:
        return
    now = time.monotonic()
    if application.state.index_checked_at and now - application.state.index_checked_at < 5:
        return
    try:
        with vector_store.get_connection() as conn:
            # Every corpus, not just the default table: migration 009 makes
            # prospects.embedding a literal VECTOR(768), and a deployment with a
            # different EMBED_DIMENSIONS must be caught on both.
            for corpus in ALL_KINDS:
                vector_store.assert_index_matches_config(conn, table=corpus.table)
            counts = _count_all_corpora(conn)
        application.state.indexed_counts = counts
        # Kept in step with the creator count so the readiness endpoint and the
        # injected `indexed_count=` path keep meaning what they meant.
        application.state.indexed_count = counts.get(DEFAULT_KIND, 0)
        application.state.database_available = True
        application.state.index_checked_at = now
        application.state.startup_error = None
        application.state.index_model_mismatch = False
        application.state.db_ready = application.state.indexed_count > 0
    except vector_store.IndexModelMismatch:
        # Re-checked on every refresh so a reindex run against the live
        # database flips the service back to ready without a redeploy.
        application.state.database_available = True
        application.state.index_checked_at = now
        application.state.index_model_mismatch = True
        application.state.indexed_count = 0
        application.state.db_ready = False
        application.state.startup_error = "INDEX_MODEL_MISMATCH"
    except Exception as exc:
        application.state.database_available = False
        application.state.index_checked_at = now
        application.state.db_ready = False
        application.state.startup_error = type(exc).__name__


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        candidate = forwarded.split(",")[-1].strip()
        if candidate:
            return candidate
    return request.client.host if request.client else "unknown"


def _repository(request: Request):
    repository = request.app.state.run_repository
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "HISTORY_UNAVAILABLE", "message": "Run history is unavailable."},
        )
    return repository


def _validate_brief(goal: str, platform: str, corpus=None) -> None:
    """Free-text briefs are open-ended; only length and platform are checked.

    The old check rejected anything outside the generator's 30 verticals,
    which is what forced brief input to be a taxonomy value rather than a
    description of what the brand actually wants.
    """
    text = (goal or "").strip()
    if len(text) < config.MIN_GOAL_LENGTH:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "GOAL_TOO_SHORT",
                "message": f"Describe what you are promoting in at least {config.MIN_GOAL_LENGTH} characters.",
            },
        )
    if len(text) > config.MAX_GOAL_LENGTH:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "GOAL_TOO_LONG",
                "message": f"Keep the brief under {config.MAX_GOAL_LENGTH} characters.",
            },
        )
    if not any(char.isalnum() for char in text):
        raise HTTPException(
            status_code=422,
            detail={"code": "GOAL_EMPTY", "message": "Describe what you are promoting in words."},
        )
    # Same predicate retrieval uses. A corpus with a facet it does not filter on
    # would otherwise have its brief validated against a list it ignores.
    if corpus is not None and not corpus.filters_by_facet():
        return
    if platform not in {"Any", *PLATFORMS}:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_PLATFORM", "message": "Choose a supported platform."},
        )



def _count_for(state, kind: str, dataset: str | None = None) -> int:
    """How many records of `kind` are indexed.

    Reads the per-corpus map and falls back to zero for a corpus the app has no
    count for. The fallback is zero rather than `state.indexed_count` on purpose:
    the creator count means creators, and reusing it would let an unindexed
    corpus pass the readiness gate.
    """
    counts = getattr(state, "indexed_counts", None) or {}
    selected = dataset or config.DATASET_MODE
    key = f"{selected}:{kind}"
    if key in counts:
        return counts[key]
    return counts.get(kind, 0) if selected == config.DATASET_MODE else 0


def _not_found(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": code, "message": message},
    )


app = create_app()
