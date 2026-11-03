from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from src import vector_store
from src.corpora import DEFAULT_KIND as DEFAULT_RUN_KIND


class InvalidCursor(ValueError):
    pass


class PostgresRunRepository:
    def __init__(self, connection_factory: Callable | None = None):
        self._connection_factory = connection_factory or vector_store.get_connection

    def ensure_schema(self) -> None:
        migration_dir = Path(__file__).resolve().parents[2] / "migrations"
        with self._connection_factory() as conn:
            # The creator account table is the referenced base for migrations
            # that add source, identity, and observation tables. Initialize it
            # before replaying migrations; company tables are created by their
            # own earlier migrations in that same sequence.
            vector_store.init_schema(conn)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            for migration in sorted(migration_dir.glob("*.sql")):
                already_applied = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE filename = %s",
                    (migration.name,),
                ).fetchone()
                if already_applied:
                    continue
                with conn.transaction():
                    conn.execute(migration.read_text(encoding="utf-8"))
                    conn.execute(
                        "INSERT INTO schema_migrations (filename) VALUES (%s)",
                        (migration.name,),
                    )

    def create(self, record: dict, owner_id=None) -> dict:
        owner = _as_uuid(owner_id or record.get("owner_id"))
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                INSERT INTO match_runs
                    (id, owner_id, kind, brief, params, result, warnings, summary)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, owner_id, kind, brief, params, result, warnings, summary,
                          created_at, updated_at
                """,
                (
                    record["id"],
                    owner,
                    # Defaulted rather than required: a record built before the
                    # two panels existed carries no kind, and the column default
                    # is the same 'creator' the summary would report.
                    record.get("kind", DEFAULT_RUN_KIND),
                    Jsonb(record["brief"]),
                    Jsonb(record["params"]),
                    Jsonb(record["result"]),
                    Jsonb(record["warnings"]),
                    Jsonb(record["summary"]),
                ),
            ).fetchone()
        return _record_from_row(row)

    def list(
        self,
        limit: int,
        cursor: str | None = None,
        owner_id=None,
        kind: str | None = None,
    ) -> tuple[list[dict], str | None]:
        conditions: list[str] = []
        params: list[Any] = []
        owner = _as_uuid(owner_id)
        if owner is not None:
            conditions.append("owner_id = %s")
            params.append(owner)
        # None means "every corpus", which is what an unfiltered caller wants.
        # The two panels always pass one, so neither ever sees the other's runs.
        if kind is not None:
            conditions.append("kind = %s")
            params.append(kind)
        if cursor:
            created_at, run_id = _decode_cursor(cursor)
            conditions.append("(created_at < %s OR (created_at = %s AND id < %s))")
            params.extend([created_at, created_at, run_id])
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit + 1)
        with self._connection_factory() as conn:
            rows = conn.execute(
                f"""
                SELECT id, created_at, kind, brief, warnings, summary
                FROM match_runs
                {where}
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = _encode_cursor(visible[-1][1], visible[-1][0]) if has_more and visible else None
        return [
            {
                "id": row[0],
                "created_at": row[1],
                # Defaults rather than indexing blindly: the SELECT order here
                # differs from `get`, so a shared positional reader would be a
                # silent mismatch waiting to happen.
                "kind": row[2],
                "brief": row[3],
                "warnings": row[4],
                "summary": row[5],
            }
            for row in visible
        ], next_cursor

    def get(self, run_id: UUID, owner_id=None) -> dict | None:
        owner = _as_uuid(owner_id)
        where = "id = %s"
        params: list[Any] = [run_id]
        if owner is not None:
            where += " AND owner_id = %s"
            params.append(owner)
        with self._connection_factory() as conn:
            row = conn.execute(
                f"""
                SELECT id, owner_id, kind, brief, params, result, warnings, summary,
                       created_at, updated_at
                FROM match_runs
                WHERE {where}
                """,
                params,
            ).fetchone()
        return _record_from_row(row) if row else None

    def delete(self, run_id: UUID, owner_id=None) -> bool:
        owner = _as_uuid(owner_id)
        where = "id = %s"
        params: list[Any] = [run_id]
        if owner is not None:
            where += " AND owner_id = %s"
            params.append(owner)
        with self._connection_factory() as conn:
            row = conn.execute(
                f"DELETE FROM match_runs WHERE {where} RETURNING id",
                params,
            ).fetchone()
        return row is not None

    def save_match(self, run_id: UUID, candidate_id: int, owner_id=None) -> dict | None:
        owner = _as_uuid(owner_id)
        run = self.get(run_id, owner_id=owner)
        if run is None:
            return None
        result = run.get("result") or {}
        candidate = next(
            (item for item in result.get("candidates", []) if item.get("id") == candidate_id),
            None,
        )
        ranked = next(
            (item for item in result.get("ranked", []) if item.get("id") == candidate_id),
            None,
        )
        if candidate is None or ranked is None:
            return None

        saved_id = uuid4()
        with self._connection_factory() as conn:
            conn.execute(
                """
                INSERT INTO saved_matches
                    (id, owner_id, run_id, candidate_id, kind, brief, candidate,
                     ranked, source_created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (
                    saved_id,
                    owner,
                    run_id,
                    candidate_id,
                    run["kind"],
                    Jsonb(run["brief"]),
                    Jsonb(candidate),
                    Jsonb(ranked),
                    run["created_at"],
                ),
            )
            row = conn.execute(
                """
                SELECT saved.id, saved.run_id, saved.kind, saved.brief, saved.candidate,
                       saved.ranked, saved.status, saved.note, saved.source_created_at,
                       saved.created_at, saved.updated_at,
                       COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM saved_matches AS saved
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                WHERE saved.owner_id IS NOT DISTINCT FROM %s
                  AND saved.run_id = %s AND saved.candidate_id = %s
                """,
                (owner, run_id, candidate_id),
            ).fetchone()
        return _saved_match_from_row(row) if row else None

    def list_saved_matches(self, owner_id=None, kind: str | None = None) -> list[dict]:
        owner = _as_uuid(owner_id)
        where = ["saved.owner_id IS NOT DISTINCT FROM %s"]
        params: list[Any] = [owner]
        if kind is not None:
            where.append("saved.kind = %s")
            params.append(kind)
        with self._connection_factory() as conn:
            rows = conn.execute(
                f"""
                SELECT saved.id, saved.run_id, saved.kind, saved.brief, saved.candidate,
                       saved.ranked, saved.status, saved.note, saved.source_created_at,
                       saved.created_at, saved.updated_at,
                       COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM saved_matches AS saved
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                WHERE {' AND '.join(where)}
                ORDER BY saved.created_at DESC, saved.id DESC
                """,
                params,
            ).fetchall()
        return [_saved_match_from_row(row) for row in rows]

    def update_saved_match(self, saved_id, owner_id=None, *, status=None, note=None) -> dict | None:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                WITH updated AS (
                    UPDATE saved_matches
                    SET status = COALESCE(%s, status),
                        note = COALESCE(%s, note),
                        updated_at = NOW()
                    WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s
                    RETURNING *
                )
                SELECT updated.id, updated.run_id, updated.kind, updated.brief,
                       updated.candidate, updated.ranked, updated.status, updated.note,
                       updated.source_created_at, updated.created_at, updated.updated_at,
                       COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM updated
                JOIN match_runs AS source_run ON source_run.id = updated.run_id
                """,
                (status, note, _as_uuid(saved_id), owner),
            ).fetchone()
        return _saved_match_from_row(row) if row else None

    def save_match_feedback(
        self, run_id, candidate_id: int, kind: str, rating: str, reason: str = "", owner_id=None
    ) -> dict | None:
        owner = _as_uuid(owner_id)
        feedback_id = uuid4()
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                INSERT INTO match_feedback
                    (id, owner_id, run_id, candidate_id, kind, rating, reason)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (
                    (COALESCE(owner_id, '00000000-0000-0000-0000-000000000000'::UUID)),
                    run_id, candidate_id
                ) DO UPDATE SET
                    kind = EXCLUDED.kind,
                    rating = EXCLUDED.rating,
                    reason = EXCLUDED.reason,
                    updated_at = NOW()
                RETURNING run_id, candidate_id, kind, rating, reason, updated_at
                """,
                (feedback_id, owner, _as_uuid(run_id), candidate_id, kind, rating, reason),
            ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row[0],
            "candidate_id": row[1],
            "kind": row[2],
            "rating": row[3],
            "reason": row[4],
            "updated_at": row[5],
        }

    def list_match_feedback(self, run_id, owner_id=None) -> list[dict] | None:
        owner = _as_uuid(owner_id)
        run_uuid = _as_uuid(run_id)
        with self._connection_factory() as conn:
            exists = conn.execute(
                "SELECT 1 FROM match_runs WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s",
                (run_uuid, owner),
            ).fetchone()
            if not exists:
                return None
            rows = conn.execute(
                """
                SELECT run_id, candidate_id, kind, rating, reason, updated_at
                FROM match_feedback
                WHERE run_id = %s AND owner_id IS NOT DISTINCT FROM %s
                ORDER BY candidate_id
                """,
                (run_uuid, owner),
            ).fetchall()
        return [
            {
                "run_id": row[0],
                "candidate_id": row[1],
                "kind": row[2],
                "rating": row[3],
                "reason": row[4],
                "updated_at": row[5],
            }
            for row in rows
        ]

    def save_candidate_control(self, run_id, candidate_id: int, kind: str, action: str, owner_id=None):
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            if action == "none":
                conn.execute(
                    """
                    DELETE FROM run_candidate_controls
                    WHERE run_id = %s AND candidate_id = %s
                      AND owner_id IS NOT DISTINCT FROM %s
                    """,
                    (_as_uuid(run_id), candidate_id, owner),
                )
                return None
            row = conn.execute(
                """
                INSERT INTO run_candidate_controls
                    (id, owner_id, run_id, candidate_id, kind, action)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (
                    (COALESCE(owner_id, '00000000-0000-0000-0000-000000000000'::UUID)),
                    run_id, candidate_id
                ) DO UPDATE SET kind = EXCLUDED.kind, action = EXCLUDED.action,
                                updated_at = NOW()
                RETURNING run_id, candidate_id, kind, action, updated_at
                """,
                (uuid4(), owner, _as_uuid(run_id), candidate_id, kind, action),
            ).fetchone()
        return _candidate_control_from_row(row) if row else None

    def list_candidate_controls(self, run_id, owner_id=None) -> list[dict] | None:
        owner = _as_uuid(owner_id)
        run_uuid = _as_uuid(run_id)
        with self._connection_factory() as conn:
            exists = conn.execute(
                "SELECT 1 FROM match_runs WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s",
                (run_uuid, owner),
            ).fetchone()
            if not exists:
                return None
            rows = conn.execute(
                """
                SELECT run_id, candidate_id, kind, action, updated_at
                FROM run_candidate_controls
                WHERE run_id = %s AND owner_id IS NOT DISTINCT FROM %s
                ORDER BY candidate_id
                """,
                (run_uuid, owner),
            ).fetchall()
        return [_candidate_control_from_row(row) for row in rows]

    def delete_saved_match(self, saved_id: UUID, owner_id=None) -> bool:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                DELETE FROM saved_matches
                WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s
                RETURNING id
                """,
                (saved_id, owner),
            ).fetchone()
        return row is not None

    def list_saved_lists(self, owner_id=None, kind: str | None = None) -> list[dict]:
        owner = _as_uuid(owner_id)
        conditions = ["saved_lists.owner_id IS NOT DISTINCT FROM %s"]
        params: list[Any] = [owner]
        if kind is not None:
            conditions.append("saved_lists.kind = %s")
            params.append(kind)
        with self._connection_factory() as conn:
            rows = conn.execute(
                f"""
                SELECT saved_lists.id, saved_lists.kind, saved_lists.name, saved_lists.dataset,
                       COUNT(entries.saved_match_id), saved_lists.created_at,
                       saved_lists.updated_at
                FROM saved_lists
                LEFT JOIN saved_list_entries AS entries ON entries.list_id = saved_lists.id
                WHERE {' AND '.join(conditions)}
                GROUP BY saved_lists.id
                ORDER BY lower(saved_lists.name), saved_lists.created_at
                """,
                params,
            ).fetchall()
        return [_saved_list_from_row(row) for row in rows]

    def create_saved_list(self, name: str, kind: str, owner_id=None) -> dict | None:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                INSERT INTO saved_lists (id, owner_id, kind, name)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING id, kind, name, dataset, 0, created_at, updated_at
                """,
                (uuid4(), owner, kind, name),
            ).fetchone()
        return _saved_list_from_row(row) if row else None

    def get_saved_list(self, list_id, owner_id=None) -> dict | None:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                SELECT lists.id, lists.kind, lists.name, lists.dataset, COUNT(entries.saved_match_id),
                       lists.created_at, lists.updated_at
                FROM saved_lists AS lists
                LEFT JOIN saved_list_entries AS entries ON entries.list_id = lists.id
                WHERE lists.id = %s AND lists.owner_id IS NOT DISTINCT FROM %s
                GROUP BY lists.id
                """,
                (_as_uuid(list_id), owner),
            ).fetchone()
        return _saved_list_from_row(row) if row else None

    def delete_saved_list(self, list_id, owner_id=None) -> bool:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                DELETE FROM saved_lists
                WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s
                RETURNING id
                """,
                (_as_uuid(list_id), owner),
            ).fetchone()
        return row is not None

    def list_saved_list_entries(self, list_id, owner_id=None) -> list[dict] | None:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            rows = conn.execute(
                """
                SELECT entries.status, entries.note, entries.created_at, entries.updated_at,
                       saved.id, saved.run_id, saved.kind, saved.brief, saved.candidate,
                       saved.ranked, saved.status, saved.note, saved.source_created_at,
                       saved.created_at, saved.updated_at,
                       COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM saved_lists AS lists
                JOIN saved_list_entries AS entries ON entries.list_id = lists.id
                JOIN saved_matches AS saved ON saved.id = entries.saved_match_id
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                WHERE lists.id = %s AND lists.owner_id IS NOT DISTINCT FROM %s
                ORDER BY entries.created_at, saved.id
                """,
                (_as_uuid(list_id), owner),
            ).fetchall()
            exists = conn.execute(
                "SELECT 1 FROM saved_lists WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s",
                (_as_uuid(list_id), owner),
            ).fetchone()
        if not exists:
            return None
        return [_saved_list_entry_from_row(row) for row in rows]

    def add_saved_list_entry(self, list_id, saved_id, owner_id=None) -> dict | None:
        owner = _as_uuid(owner_id)
        list_uuid, saved_uuid = _as_uuid(list_id), _as_uuid(saved_id)
        with self._connection_factory() as conn:
            source = conn.execute(
                """
                SELECT lists.dataset, COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM saved_lists AS lists
                JOIN saved_matches AS saved
                  ON saved.id = %s AND saved.owner_id IS NOT DISTINCT FROM lists.owner_id
                 AND saved.kind = lists.kind
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                WHERE lists.id = %s AND lists.owner_id IS NOT DISTINCT FROM %s
                FOR UPDATE OF lists
                """,
                (saved_uuid, list_uuid, owner),
            ).fetchone()
            if source is None:
                return None
            if source[0] is not None and source[0] != source[1]:
                return {"error": "SAVED_LIST_DATASET_MISMATCH"}
            conn.execute(
                "UPDATE saved_lists SET dataset = %s, updated_at = NOW() WHERE id = %s",
                (source[1], list_uuid),
            )
            conn.execute(
                """
                INSERT INTO saved_list_entries (list_id, saved_match_id)
                SELECT lists.id, saved.id
                FROM saved_lists AS lists
                JOIN saved_matches AS saved
                  ON saved.id = %s AND saved.owner_id IS NOT DISTINCT FROM lists.owner_id
                 AND saved.kind = lists.kind
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                WHERE lists.id = %s AND lists.owner_id IS NOT DISTINCT FROM %s
                  AND lists.dataset = COALESCE(source_run.summary->>'dataset', 'synthetic')
                ON CONFLICT (list_id, saved_match_id) DO NOTHING
                """,
                (saved_uuid, list_uuid, owner),
            )
            row = conn.execute(
                """
                SELECT entries.status, entries.note, entries.created_at, entries.updated_at,
                       saved.id, saved.run_id, saved.kind, saved.brief, saved.candidate,
                       saved.ranked, saved.status, saved.note, saved.source_created_at,
                       saved.created_at, saved.updated_at,
                       COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM saved_lists AS lists
                JOIN saved_list_entries AS entries ON entries.list_id = lists.id
                JOIN saved_matches AS saved ON saved.id = entries.saved_match_id
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                WHERE lists.id = %s AND saved.id = %s
                  AND lists.owner_id IS NOT DISTINCT FROM %s
                """,
                (list_uuid, saved_uuid, owner),
            ).fetchone()
        return _saved_list_entry_from_row(row) if row else None

    def update_saved_list_entry(
        self, list_id, saved_id, owner_id=None, *, status=None, note=None
    ) -> dict | None:
        owner = _as_uuid(owner_id)
        list_uuid, saved_uuid = _as_uuid(list_id), _as_uuid(saved_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                WITH updated AS (
                    UPDATE saved_list_entries AS entries
                    SET status = COALESCE(%s, entries.status),
                        note = COALESCE(%s, entries.note), updated_at = NOW()
                    FROM saved_lists AS lists
                    WHERE entries.list_id = lists.id AND entries.list_id = %s
                      AND entries.saved_match_id = %s
                      AND lists.owner_id IS NOT DISTINCT FROM %s
                    RETURNING entries.status, entries.note, entries.created_at, entries.updated_at
                )
                SELECT updated.status, updated.note, updated.created_at, updated.updated_at,
                       saved.id, saved.run_id, saved.kind, saved.brief, saved.candidate,
                       saved.ranked, saved.status, saved.note, saved.source_created_at,
                       saved.created_at, saved.updated_at,
                       COALESCE(source_run.summary->>'dataset', 'synthetic')
                FROM updated
                JOIN saved_matches AS saved ON saved.id = %s
                JOIN match_runs AS source_run ON source_run.id = saved.run_id
                """,
                (status, note, list_uuid, saved_uuid, owner, saved_uuid),
            ).fetchone()
            if row:
                conn.execute("UPDATE saved_lists SET updated_at = NOW() WHERE id = %s", (list_uuid,))
        return _saved_list_entry_from_row(row) if row else None

    def delete_saved_list_entry(self, list_id, saved_id, owner_id=None) -> bool:
        owner = _as_uuid(owner_id)
        with self._connection_factory() as conn:
            row = conn.execute(
                """
                DELETE FROM saved_list_entries AS entries
                USING saved_lists AS lists
                WHERE entries.list_id = lists.id AND entries.list_id = %s
                  AND entries.saved_match_id = %s
                  AND lists.owner_id IS NOT DISTINCT FROM %s
                RETURNING entries.saved_match_id
                """,
                (_as_uuid(list_id), _as_uuid(saved_id), owner),
            ).fetchone()
            if row:
                conn.execute("UPDATE saved_lists SET updated_at = NOW() WHERE id = %s", (_as_uuid(list_id),))
        return row is not None


def _record_from_row(row) -> dict:
    return {
        "id": row[0],
        "owner_id": row[1],
        # The column is NOT NULL, so row[2] is always present once migration 010
        # has run. The fallback is for a row read before it, which is the same
        # reason the column defaults to 'creator'.
        "kind": row[2] or DEFAULT_RUN_KIND,
        "brief": row[3],
        "params": row[4],
        "result": row[5],
        "warnings": row[6],
        "summary": row[7],
        "created_at": row[8],
        "updated_at": row[9],
    }


def _saved_match_from_row(row) -> dict:
    return {
        "id": row[0],
        "run_id": row[1],
        "kind": row[2],
        "brief": row[3],
        "candidate": row[4],
        "ranked": row[5],
        "status": row[6],
        "note": row[7],
        "source_created_at": row[8],
        "created_at": row[9],
        "updated_at": row[10],
        "dataset": row[11],
    }


def _saved_list_from_row(row) -> dict:
    return {
        "list_id": row[0],
        "kind": row[1],
        "name": row[2],
        "dataset": row[3],
        "entry_count": row[4],
        "created_at": row[5],
        "updated_at": row[6],
    }


def _saved_list_entry_from_row(row) -> dict:
    return {
        "saved_id": row[4],
        "status": row[0],
        "note": row[1],
        "created_at": row[2],
        "updated_at": row[3],
        "match": _saved_match_from_row((row[4], *row[5:])),
    }


def _candidate_control_from_row(row) -> dict:
    return {
        "run_id": row[0],
        "candidate_id": row[1],
        "kind": row[2],
        "action": row[3],
        "updated_at": row[4],
    }


def _as_uuid(value):
    if value is None or value == "":
        return None
    return value if isinstance(value, UUID) else UUID(str(value))


def _encode_cursor(created_at, run_id: UUID) -> str:
    value = f"{created_at.isoformat()}|{run_id}".encode("utf-8")
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[Any, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        created_at, run_id = value.split("|", 1)
        from datetime import datetime

        return datetime.fromisoformat(created_at), UUID(run_id)
    except (ValueError, UnicodeError) as exc:
        raise InvalidCursor("Invalid history cursor") from exc
