# AI-Career-Coach Remaster — Project Rules

## 1. Locked Architecture Decisions
- **App Stack (Option A):** Multi-page Streamlit (`ui/` -> `services/` -> `core/` -> `storage/`). Do not introduce FastAPI/React; remove legacy `components/ui/` and `lib/` during refactor.
- **100% Self-Contained Packaging:** Must boot and run offline in 1 command (Docker or `.venv`) without external DB servers or mandatory API keys.
  - Knowledge catalog: **DuckDB** (`storage/knowledge.duckdb`) built reproducibly via `pipeline/`.
  - Learner state & progress: **SQLite** (`storage/learner_state.sqlite`).
  - AI Core: Hybrid (Rules + local lightweight semantic matching/embeddings + optional OpenAI-compatible LLM for interview coaching/follow-ups).
- **Data Scope (Deep > Wide):** Narrow from 131 shallow roles (`v0.4.0` / `main` baseline) to **1–2 flagship domain clusters** (15–25 deeply curated roles) with verified skill taxonomy, acyclic prerequisite DAG, realistic effort estimates, verified resources, and non-boilerplate interview rubrics.
- **Flagship Feature — Closed-Loop Adaptive Roadmap:** Multi-factor intake (levels 0–3, target role/JD, hours/week, deadline, priority mode) -> Prerequisite DAG topological sort + gap priority -> weekly milestones (resources + mini-project + checkpoint) -> persistent SQLite state -> automatic re-plan on milestone completion or weak interview signals.

## 2. Environment & Checks
- Always use `.venv\Scripts\python.exe` (Python 3.12).
- Run tests: `.venv\Scripts\python.exe -m pytest -q`
- Run lint: `.venv\Scripts\ruff.exe check .`
- Baseline commit for before/after benchmarks: tag `v0.4.0` (`main`).

## 3. Scope Guardrail (for Ponytail rule)
- Keep infra lean (no Airflow/Kafka/Postgres/microservices).
- Do NOT cut: data schema validation, pipeline lineage, evaluation benchmarks (`evals/`), prerequisite DAG integrity, or persistent roadmap state/re-plan logic.
