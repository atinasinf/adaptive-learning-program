# SPDX-License-Identifier: MIT
"""SQLite STRICT schema and connection helpers for storage/learner_state.sqlite."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEARNER_DB = ROOT / "storage" / "learner_state.sqlite"

LEARNER_STATE_DDL = """
CREATE TABLE IF NOT EXISTS learners (
    learner_id          TEXT PRIMARY KEY,
    display_name        TEXT NOT NULL,
    target_role_id      TEXT,
    hours_per_week      REAL NOT NULL DEFAULT 8.0 CHECK (hours_per_week > 0 AND hours_per_week <= 80),
    target_weeks        INTEGER CHECK (target_weeks IS NULL OR target_weeks > 0),
    priority_mode       TEXT NOT NULL DEFAULT 'solid_foundation'
                        CHECK (priority_mode IN ('job_ready_fast', 'solid_foundation')),
    jd_parsed_json      TEXT,
    riasec_profile_json TEXT,
    experience_summary  TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS skill_assessments (
    learner_id     TEXT NOT NULL REFERENCES learners(learner_id) ON DELETE CASCADE,
    skill_id       TEXT NOT NULL,
    current_level  INTEGER NOT NULL CHECK (current_level BETWEEN 0 AND 3),
    source         TEXT NOT NULL CHECK (source IN ('cv_confirmed', 'self_rated', 'checkpoint_passed', 'manual_override')),
    confidence     REAL NOT NULL DEFAULT 1.0 CHECK (confidence BETWEEN 0.0 AND 1.0),
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (learner_id, skill_id)
) STRICT;

CREATE TABLE IF NOT EXISTS roadmaps (
    roadmap_id            TEXT PRIMARY KEY,
    learner_id            TEXT NOT NULL REFERENCES learners(learner_id) ON DELETE CASCADE,
    role_id               TEXT NOT NULL,
    catalog_version       TEXT NOT NULL,
    plan_version          INTEGER NOT NULL CHECK (plan_version >= 1),
    priority_mode         TEXT NOT NULL CHECK (priority_mode IN ('job_ready_fast', 'solid_foundation')),
    hours_per_week        REAL NOT NULL CHECK (hours_per_week > 0 AND hours_per_week <= 80),
    target_weeks          INTEGER CHECK (target_weeks IS NULL OR target_weeks > 0),
    total_estimated_hours REAL NOT NULL CHECK (total_estimated_hours >= 0.0),
    feasibility_status    TEXT NOT NULL CHECK (feasibility_status IN ('on_track', 'over_budget', 'unconstrained')),
    status                TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'completed')),
    replan_reason         TEXT,
    created_at            TEXT NOT NULL,
    UNIQUE (learner_id, plan_version),
    UNIQUE (roadmap_id, learner_id)
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_roadmap
    ON roadmaps(learner_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS roadmap_steps (
    step_id               TEXT PRIMARY KEY,
    roadmap_id            TEXT NOT NULL,
    learner_id            TEXT NOT NULL,
    sequence_order        INTEGER NOT NULL CHECK (sequence_order >= 1),
    skill_id              TEXT NOT NULL,
    from_level            INTEGER NOT NULL CHECK (from_level BETWEEN 0 AND 2),
    to_level              INTEGER NOT NULL CHECK (to_level BETWEEN 1 AND 3),
    estimated_hours       REAL NOT NULL CHECK (estimated_hours > 0),
    logged_hours          REAL NOT NULL DEFAULT 0.0 CHECK (logged_hours >= 0.0),
    resources_snapshot    TEXT NOT NULL,
    mini_project_title    TEXT NOT NULL,
    mini_project_brief    TEXT NOT NULL,
    checkpoint_spec_json  TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('pending', 'in_progress', 'completed', 'needs_review')),
    is_locked_history     INTEGER NOT NULL DEFAULT 0 CHECK (is_locked_history IN (0, 1)),
    completed_at          TEXT,
    updated_at            TEXT NOT NULL,
    CHECK (to_level = from_level + 1),
    UNIQUE (step_id, roadmap_id),
    UNIQUE (step_id, learner_id),
    FOREIGN KEY (roadmap_id, learner_id) REFERENCES roadmaps(roadmap_id, learner_id) ON DELETE CASCADE
) STRICT;

CREATE INDEX IF NOT EXISTS idx_roadmap_steps_roadmap
    ON roadmap_steps(roadmap_id, sequence_order);

CREATE TABLE IF NOT EXISTS roadmap_week_allocations (
    allocation_id   TEXT PRIMARY KEY,
    step_id         TEXT NOT NULL,
    roadmap_id      TEXT NOT NULL,
    week_number     INTEGER NOT NULL CHECK (week_number >= 1),
    allocated_hours REAL NOT NULL CHECK (allocated_hours > 0),
    part_index      INTEGER NOT NULL DEFAULT 1 CHECK (part_index >= 1),
    total_parts     INTEGER NOT NULL DEFAULT 1 CHECK (total_parts >= part_index),
    UNIQUE (step_id, part_index),
    FOREIGN KEY (step_id, roadmap_id) REFERENCES roadmap_steps(step_id, roadmap_id) ON DELETE CASCADE
) STRICT;

CREATE INDEX IF NOT EXISTS idx_week_alloc_roadmap_week
    ON roadmap_week_allocations(roadmap_id, week_number);

CREATE TABLE IF NOT EXISTS checkpoint_attempts (
    attempt_id      TEXT PRIMARY KEY,
    step_id         TEXT NOT NULL,
    learner_id      TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    attempt_type    TEXT NOT NULL CHECK (attempt_type IN ('quiz', 'practice_rubric', 'self_verify')),
    score           REAL NOT NULL CHECK (score BETWEEN 0.0 AND 100.0),
    passed          INTEGER NOT NULL CHECK (passed IN (0, 1)),
    evidence_note   TEXT,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (step_id, learner_id) REFERENCES roadmap_steps(step_id, learner_id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS interview_sessions (
    session_id      TEXT PRIMARY KEY,
    learner_id      TEXT NOT NULL REFERENCES learners(learner_id) ON DELETE CASCADE,
    role_id         TEXT NOT NULL,
    catalog_version TEXT NOT NULL,
    review_mode     TEXT NOT NULL CHECK (review_mode IN ('offline', 'llm')),
    status          TEXT NOT NULL CHECK (status IN ('active', 'completed')),
    llm_calls_used  INTEGER NOT NULL DEFAULT 0 CHECK (llm_calls_used >= 0),
    overall_score   REAL CHECK (overall_score IS NULL OR overall_score BETWEEN 0.0 AND 10.0),
    created_at      TEXT NOT NULL,
    completed_at    TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS interview_answers (
    answer_id              TEXT PRIMARY KEY,
    session_id             TEXT NOT NULL REFERENCES interview_sessions(session_id) ON DELETE CASCADE,
    question_id            TEXT NOT NULL,
    skill_id               TEXT NOT NULL,
    rubric_snapshot        TEXT NOT NULL,
    user_answer            TEXT NOT NULL,
    follow_up_question     TEXT,
    follow_up_answer       TEXT,
    score                  REAL NOT NULL CHECK (score BETWEEN 0.0 AND 10.0),
    criteria_verdicts_json TEXT NOT NULL,
    red_flags_hit_json     TEXT NOT NULL,
    review_mode            TEXT NOT NULL CHECK (review_mode IN ('offline', 'llm')),
    created_at             TEXT NOT NULL
) STRICT;

CREATE INDEX IF NOT EXISTS idx_interview_answers_session
    ON interview_answers(session_id);

CREATE TABLE IF NOT EXISTS replan_events (
    event_id        TEXT PRIMARY KEY,
    learner_id      TEXT NOT NULL REFERENCES learners(learner_id) ON DELETE CASCADE,
    old_roadmap_id  TEXT,
    new_roadmap_id  TEXT NOT NULL,
    trigger_type    TEXT NOT NULL CHECK (trigger_type IN (
                        'intake', 'checkpoint_pass', 'checkpoint_fail',
                        'skill_override', 'interview_weak_signal', 'budget_change'
                    )),
    trigger_payload TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (old_roadmap_id, learner_id) REFERENCES roadmaps(roadmap_id, learner_id),
    FOREIGN KEY (new_roadmap_id, learner_id) REFERENCES roadmaps(roadmap_id, learner_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_replan_events_learner
    ON replan_events(learner_id, created_at);
"""


def connect_learner_db(db_path: Path | str = DEFAULT_LEARNER_DB) -> sqlite3.Connection:
    """Open SQLite connection with mandatory WAL, foreign keys, and busy timeout."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def init_learner_db(db_path: Path | str = DEFAULT_LEARNER_DB) -> Path:
    """Create all STRICT learner-state tables and indexes idempotently."""
    path = Path(db_path)
    conn = connect_learner_db(path)
    try:
        conn.executescript(LEARNER_STATE_DDL)
        # Re-assert foreign_keys because executescript resets connection transaction state.
        conn.execute("PRAGMA foreign_keys = ON;")
    finally:
        conn.close()
    return path


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run state mutations inside a serialized BEGIN IMMEDIATE transaction."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        conn.execute("COMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


if __name__ == "__main__":
    created = init_learner_db()
    print(f"Initialized SQLite learner state DB at {created}")
