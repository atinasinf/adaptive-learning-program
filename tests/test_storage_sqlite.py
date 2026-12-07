# SPDX-License-Identifier: MIT
"""Unit and integration tests for SQLite STRICT learner-state schema and benchmark fixtures."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from storage.sqlite_schema import (
    connect_learner_db,
    immediate_transaction,
    init_learner_db,
)

ROOT = Path(__file__).resolve().parents[1]


def _seed_learner(conn: sqlite3.Connection, learner_id: str = "learner-1") -> None:
    now = "2026-12-07T05:00:00Z"
    conn.execute(
        """
        INSERT INTO learners (
            learner_id, display_name, target_role_id, hours_per_week, target_weeks,
            priority_mode, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (learner_id, "Nguyen Van A", "backend_developer_java", 10.0, 12, "solid_foundation", now, now),
    )


def test_sqlite_pragmas_strict_tables_and_cascade(tmp_path: Path) -> None:
    db_path = init_learner_db(tmp_path / "learner_state.sqlite")
    conn = connect_learner_db(db_path)
    try:
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000

        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        expected = {
            "learners",
            "skill_assessments",
            "roadmaps",
            "roadmap_steps",
            "roadmap_week_allocations",
            "checkpoint_attempts",
            "interview_sessions",
            "interview_answers",
            "replan_events",
        }
        assert expected.issubset(tables)

        _seed_learner(conn)
        # STRICT rejects float assigned to INTEGER column.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO skill_assessments
                VALUES ('learner-1', 'java', 1.5, 'self_rated', 1.0, '2026-12-07T05:00:00Z')
                """
            )

        # Foreign keys reject orphan learner_id.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO skill_assessments
                VALUES ('missing-learner', 'java', 1, 'self_rated', 1.0, '2026-12-07T05:00:00Z')
                """
            )

        conn.execute(
            """
            INSERT INTO skill_assessments
            VALUES ('learner-1', 'java', 1, 'cv_confirmed', 0.9, '2026-12-07T05:00:00Z')
            """
        )
        conn.execute("DELETE FROM learners WHERE learner_id = 'learner-1'")
        assert conn.execute("SELECT COUNT(*) FROM skill_assessments").fetchone()[0] == 0
    finally:
        conn.close()


def test_one_active_roadmap_index_week_splits_and_idempotency(tmp_path: Path) -> None:
    db_path = init_learner_db(tmp_path / "learner_state.sqlite")
    conn = connect_learner_db(db_path)
    try:
        now = "2026-12-07T05:00:00Z"
        _seed_learner(conn, "learner-1")
        _seed_learner(conn, "learner-2")

        with immediate_transaction(conn):
            conn.execute(
                """
                INSERT INTO roadmaps VALUES (
                    'rm-1', 'learner-1', 'backend_developer_java', 'kb_v1', 1,
                    'solid_foundation', 8.0, 10, 16.0, 'on_track', 'active', 'intake', ?
                )
                """,
                (now,),
            )
            # Second learner can also have an active roadmap.
            conn.execute(
                """
                INSERT INTO roadmaps VALUES (
                    'rm-other', 'learner-2', 'data_analyst', 'kb_v1', 1,
                    'job_ready_fast', 8.0, 8, 12.0, 'on_track', 'active', 'intake', ?
                )
                """,
                (now,),
            )

        # Partial unique index forbids two active roadmaps for the same learner.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO roadmaps VALUES (
                    'rm-2', 'learner-1', 'backend_developer_java', 'kb_v1', 2,
                    'solid_foundation', 8.0, 10, 16.0, 'on_track', 'active', 'replan', ?
                )
                """,
                (now,),
            )

        # Superseding v1 allows v2 active + replan_event audit record.
        with immediate_transaction(conn):
            conn.execute("UPDATE roadmaps SET status = 'superseded' WHERE roadmap_id = 'rm-1'")
            conn.execute(
                """
                INSERT INTO roadmaps VALUES (
                    'rm-2', 'learner-1', 'backend_developer_java', 'kb_v1', 2,
                    'solid_foundation', 8.0, 10, 16.0, 'on_track', 'active', 'checkpoint_pass', ?
                )
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO replan_events VALUES (
                    'ev-1', 'learner-1', 'rm-1', 'rm-2', 'checkpoint_pass', '{"step_id":"st-1"}', ?
                )
                """,
                (now,),
            )

        # Split one 16h roadmap step across 2 weekly allocations (8h + 8h).
        conn.execute(
            """
            INSERT INTO roadmap_steps VALUES (
                'st-1', 'rm-2', 'learner-1', 1, 'java', 0, 1, 16.0, 0.0,
                '[{"title":"Dev.java","url":"https://dev.java/learn/language-basics/","duration_hours":10.0}]',
                'CLI Inventory App', 'Build Java 17 inventory CLI', '["JUnit tests pass"]',
                'in_progress', 0, NULL, ?
            )
            """,
            (now,),
        )
        conn.execute("INSERT INTO roadmap_week_allocations VALUES ('al-1', 'st-1', 'rm-2', 1, 8.0, 1, 2)")
        conn.execute("INSERT INTO roadmap_week_allocations VALUES ('al-2', 'st-1', 'rm-2', 2, 8.0, 2, 2)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO roadmap_week_allocations VALUES ('al-dup', 'st-1', 'rm-2', 1, 8.0, 1, 2)")

        # Composite FKs block cross-roadmap allocation, cross-learner checkpoint, and cross-learner replan.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO roadmap_week_allocations VALUES ('al-x', 'st-1', 'rm-other', 1, 4.0, 1, 1)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO checkpoint_attempts VALUES (
                    'att-x', 'st-1', 'learner-2', 'idem-cross-learner', 'quiz', 80.0, 1, NULL, ?
                )
                """,
                (now,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO replan_events VALUES (
                    'ev-x', 'learner-2', 'rm-1', 'rm-other', 'budget_change', '{}', ?
                )
                """,
                (now,),
            )

        # Idempotency key prevents double checkpoint submission on Streamlit rerun.
        conn.execute(
            """
            INSERT INTO checkpoint_attempts VALUES (
                'att-1', 'st-1', 'learner-1', 'idem-st-1-run-1', 'practice_rubric', 90.0, 1, 'all checks pass', ?
            )
            """,
            (now,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO checkpoint_attempts VALUES (
                    'att-2', 'st-1', 'learner-1', 'idem-st-1-run-1', 'practice_rubric', 90.0, 1, 'duplicate submit', ?
                )
                """,
                (now,),
            )
    finally:
        conn.close()


def test_immediate_transaction_rolls_back_on_error_and_base_exception(tmp_path: Path) -> None:
    db_path = init_learner_db(tmp_path / "rollback.sqlite")
    conn = connect_learner_db(db_path)
    try:
        with pytest.raises(RuntimeError, match="abort"), immediate_transaction(conn):
            _seed_learner(conn, "learner-rollback")
            raise RuntimeError("abort")
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM learners").fetchone()[0] == 0

        with pytest.raises(KeyboardInterrupt), immediate_transaction(conn):
            _seed_learner(conn, "learner-interrupt")
            raise KeyboardInterrupt
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM learners").fetchone()[0] == 0
    finally:
        conn.close()


def test_benchmark_cases_fixture_integrity() -> None:
    fixture = json.loads((ROOT / "evals" / "sample_inputs" / "benchmark_cases.json").read_text(encoding="utf-8"))
    cases = fixture["cases"]
    assert 15 <= len(cases) <= 25
    tags = {t for c in cases for t in c["tags"]}
    assert {"multiline_negation", "csharp", "cpp", "dotnet", "out_of_scope"}.issubset(tags)
    assert any(not c["in_target_clusters"] for c in cases)
    assert sum(1 for c in cases if c["slice"] == "slice3") >= 9
