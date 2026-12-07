---
name: remaster-data-duckdb
description: Audit and design the Bronze->Silver->Gold data pipeline, DuckDB knowledge schema, SQLite state schema, and data quality gates for AI-Career-Coach Remaster.
---

# Data & Storage Remaster Standards

When auditing existing `data/` or designing `pipeline/` and `storage/`:

1. **Separate Knowledge vs State:**
   - **DuckDB (`storage/knowledge.duckdb`):** `roles`, `skills`, `skill_aliases`, `skill_prerequisites`, `role_skills`, `resources`, `interview_questions`, plus optional local embedding/FTS indexes.
   - **SQLite (`storage/learner_state.sqlite`):** `learners`, `skill_assessments`, `roadmaps`, `roadmap_milestones`, `interview_sessions`, `checkpoint_attempts`.

2. **Audit Legacy Debt Explicitly:**
   - Identify missing skill prerequisites, null/unverified durations, boilerplate duplicated rubrics/`red_flags`, thin `skill_aliases`, and template-generated learning steps.
   - Trace what breaks in `modules/recommender.py`, `modules/curriculum.py`, `modules/skill_extractor.py`, and `modules/interview.py`.

3. **Enforce Quality Gates (in target 1–2 clusters):**
   - Acyclic prerequisite DAG (`skill_prerequisites`).
   - Non-null realistic effort ranges (`min_hours`, `max_hours`) per `(skill, from_level -> to_level)`.
   - Verified/reachable learning resources and distinct scenario-grounded interview rubrics (no duplicated generic `red_flags`).
   - Reproducible `pipeline/` build from source data into DuckDB.

4. **Benchmarking (`evals/`):**
   - Maintain a labeled CV/JD benchmark set (`evals/sample_inputs/`) to compare extraction and matching accuracy against tag `v0.4.0`.
