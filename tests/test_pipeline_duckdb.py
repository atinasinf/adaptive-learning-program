# SPDX-License-Identifier: MIT
"""Unit and integration tests for Bronze -> Silver -> Gold DuckDB pipeline and 7 Quality Gates."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from pipeline.build_knowledge_db import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL,
    build_knowledge_db,
    run_quality_gates,
)
from pipeline.build_knowledge_db import (
    main as build_cli_main,
)
from pipeline.text_norm import normalize_skill_name, normalize_url, slugify_skill_id


def test_slugify_skill_id_handles_vietnamese_and_special_tokens() -> None:
    assert slugify_skill_id("đọc hiểu tài liệu") == "doc_hieu_tai_lieu"
    assert slugify_skill_id("Đánh giá dữ liệu") == "danh_gia_du_lieu"
    assert slugify_skill_id("C#") == "c_sharp"
    assert slugify_skill_id("C++") == "c_plus_plus"
    assert slugify_skill_id(".NET Core") == "dotnet_core"
    assert slugify_skill_id("ASP.NET Core") == "asp_net_core"
    assert slugify_skill_id("CI/CD") == "ci_cd"
    assert normalize_skill_name("  Spring   Boot ") == "spring boot"
    assert len({slugify_skill_id(x) for x in ("c", "c#", "c++", ".net", ".net core")}) == 5
    assert normalize_url(" HTTPS://Docs.Python.org/3/tutorial/#intro ") == "https://docs.python.org/3/tutorial"
    with pytest.raises(ValueError, match="HTTP"):
        normalize_url("ftp://example.com/file")


def test_build_knowledge_db_slice3_passes_all_7_gates(tmp_path: Path) -> None:
    out_db = tmp_path / "knowledge.duckdb"
    summary = build_knowledge_db(output_path=out_db, scope="slice3")

    assert out_db.exists()
    assert not list(tmp_path.glob("knowledge.duckdb.*.tmp"))
    assert all(g["passed"] for g in summary["gates"].values())
    assert summary["counts"]["roles"] == 3
    assert summary["counts"]["skills"] == 24
    assert summary["counts"]["effort_tiers"] == 63
    assert summary["counts"]["questions"] == 36

    # Verify read-only runtime query + native FLOAT[384] cosine similarity.
    conn = duckdb.connect(str(out_db), read_only=True)
    try:
        meta = conn.execute(
            "SELECT role_count, skill_count, gate_status, embedding_model FROM pipeline_metadata"
        ).fetchone()
        assert meta == (3, 24, "PASSED", EMBEDDING_MODEL)

        cos = conn.execute(
            "SELECT array_cosine_similarity(embedding, embedding) FROM skills WHERE skill_id = 'java'"
        ).fetchone()[0]
        assert 0.99 <= cos <= 1.01

        # Verify role-scoped REST API prerequisites stay isolated by role.
        java_rest_prereqs = {
            r[0]
            for r in conn.execute(
                "SELECT prereq_skill_id FROM skill_prerequisites WHERE skill_id = 'rest_api' AND scope_key = 'backend_developer_java'"
            ).fetchall()
        }
        react_rest_prereqs = {
            r[0]
            for r in conn.execute(
                "SELECT prereq_skill_id FROM skill_prerequisites WHERE skill_id = 'rest_api' AND scope_key = 'frontend_developer_react'"
            ).fetchall()
        }
        assert "spring_boot" in java_rest_prereqs and "reactjs" not in java_rest_prereqs
        assert "reactjs" in react_rest_prereqs and "spring_boot" not in react_rest_prereqs
    finally:
        conn.close()


def test_quality_gates_catch_cycles_missing_efforts_bad_resources_boilerplate_and_embeddings(tmp_path: Path) -> None:
    db_path = tmp_path / "knowledge_mut.duckdb"
    build_knowledge_db(output_path=db_path, scope="slice3")

    conn = duckdb.connect(str(db_path))
    try:
        # 1. Inject a role-scoped Step-DAG cycle: java L1 depends on spring_boot L1 (while spring_boot L1 depends on java L1).
        conn.execute(
            """
            INSERT INTO skill_prerequisites
            VALUES ('java', 1, 'spring_boot', 1, 'hard', 'backend_developer_java', 'backend_developer_java', 'cycle test')
            """
        )
        # 2. Corrupt effort tier with non-finite Infinity AND delete another tier.
        conn.execute(
            "UPDATE skill_effort_tiers SET default_hours = 'inf'::DOUBLE, max_hours = 'inf'::DOUBLE WHERE skill_id = 'java' AND from_level = 0"
        )
        conn.execute("DELETE FROM skill_effort_tiers WHERE skill_id = 'java' AND from_level = 1 AND to_level = 2")
        # 3. Mark all resources for docker L0->1 unverified.
        conn.execute("UPDATE resources SET verified = FALSE WHERE skill_id = 'docker' AND level_from = 0")
        # 4. Inject deep-JSON null rubric field, empty follow_up item, cross-role skill mismatch, and boilerplate red_flags.
        conn.execute(
            """
            UPDATE interview_questions
            SET evaluation_rubric = ?, follow_ups = ?, skill_id = 'reactjs'
            WHERE question_id = 'backend_developer_java_q01'
            """,
            [
                json.dumps({"level_1_criteria": "ok", "level_2_criteria": None, "level_3_criteria": "ok"}),
                json.dumps([""]),
            ],
        )
        for qid in ("backend_developer_java_q02", "backend_developer_java_q03", "backend_developer_java_q04"):
            conn.execute(
                "UPDATE interview_questions SET red_flags = ? WHERE question_id = ?",
                [json.dumps(["Boilerplate repeated flag across skills"]), qid],
            )
        # 5. Corrupt an embedding vector (zero norm) on a child table without incoming FKs.
        conn.execute(
            "UPDATE interview_questions SET embedding = ? WHERE question_id = 'backend_developer_java_q05'",
            [[0.0] * EMBEDDING_DIM],
        )

        report = run_quality_gates(conn, manifest_hash="test_hash", git_sha="deadbeef")
        assert report["gate_1_schema_fk"]["passed"] is True
        assert report["gate_2_step_dag_acyclic"]["passed"] is False
        assert report["gate_3_effort_completeness"]["passed"] is False
        assert any("non-finite" in v for v in report["gate_3_effort_completeness"]["violations"])
        assert report["gate_4_resource_coverage_attestation"]["passed"] is False
        assert report["gate_5_interview_anti_boilerplate"]["passed"] is False
        assert any("does not belong to role_id" in v for v in report["gate_5_interview_anti_boilerplate"]["violations"])
        assert any("Empty item in follow_ups" in v for v in report["gate_5_interview_anti_boilerplate"]["violations"])
        assert report["gate_6_embedding_integrity"]["passed"] is False
        assert report["gate_7_lineage"]["passed"] is False

        # Verify Gate 6 also rejects mismatched embedding_model label.
        report_bad_model = run_quality_gates(conn, manifest_hash="test_hash", git_sha="deadbeef", embedding_model="wrong-model-v9")
        assert any("mismatched embedding_model" in v for v in report_bad_model["gate_6_embedding_integrity"]["violations"])
    finally:
        conn.close()


def test_atomic_swap_preserves_existing_db_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_db = tmp_path / "knowledge.duckdb"
    out_db.write_bytes(b"sentinel-previous-db")

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated gate crash")

    monkeypatch.setattr("pipeline.build_knowledge_db.run_quality_gates", _boom)
    with pytest.raises(RuntimeError, match="simulated gate crash"):
        build_knowledge_db(output_path=out_db, scope="slice3")

    assert out_db.read_bytes() == b"sentinel-previous-db"
    assert not list(tmp_path.glob("knowledge.duckdb.*.tmp"))


def test_unknown_prereq_scope_role_fails_loudly(tmp_path: Path) -> None:
    import shutil

    from pipeline.build_knowledge_db import ROOT, load_silver_bundle

    fake_root = tmp_path / "repo"
    shutil.copytree(ROOT / "data", fake_root / "data")
    dag_path = fake_root / "data" / "curated" / "skill_taxonomy_dag.json"
    dag = json.loads(dag_path.read_text(encoding="utf-8"))
    dag["skill_prerequisites"][0]["scope_role_id"] = "typo_role_id"
    dag_path.write_text(json.dumps(dag, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="unknown scope_role_id"):
        load_silver_bundle(fake_root, scope="slice3")


def test_build_knowledge_db_data_ai_cluster_passes_all_7_gates(tmp_path: Path) -> None:
    out_db = tmp_path / "knowledge_data_ai.duckdb"
    summary = build_knowledge_db(output_path=out_db, cluster="data_ai")

    assert out_db.exists()
    assert all(g["passed"] for g in summary["gates"].values())
    assert summary["counts"]["clusters"] == 1
    assert summary["counts"]["roles"] == 10
    assert summary["counts"]["skills"] == 36

    conn = duckdb.connect(str(out_db), read_only=True)
    try:
        meta = conn.execute(
            "SELECT role_count, skill_count, gate_status FROM pipeline_metadata"
        ).fetchone()
        assert meta == (10, 36, "PASSED")

        q_counts = conn.execute(
            """
            SELECT r.role_id, COUNT(q.question_id)
            FROM roles r
            LEFT JOIN interview_questions q ON r.role_id = q.role_id
            GROUP BY r.role_id
            ORDER BY r.role_id
            """
        ).fetchall()
        assert len(q_counts) == 10
        assert all(cnt >= 8 for _, cnt in q_counts)
    finally:
        conn.close()


def test_build_knowledge_db_all_22_roles_passes_all_7_gates(tmp_path: Path) -> None:
    out_db = tmp_path / "knowledge_all.duckdb"
    summary = build_knowledge_db(output_path=out_db, scope="all")

    assert out_db.exists()
    assert all(g["passed"] for g in summary["gates"].values())
    assert summary["counts"]["clusters"] == 2
    assert summary["counts"]["roles"] == 22
    assert summary["counts"]["skills"] == 78
    assert summary["counts"]["effort_tiers"] == 222

    conn = duckdb.connect(str(out_db), read_only=True)
    try:
        meta = conn.execute(
            "SELECT role_count, skill_count, gate_status FROM pipeline_metadata"
        ).fetchone()
        assert meta == (22, 78, "PASSED")

        q_counts = conn.execute(
            """
            SELECT r.role_id, COUNT(q.question_id)
            FROM roles r
            LEFT JOIN interview_questions q ON r.role_id = q.role_id
            GROUP BY r.role_id
            """
        ).fetchall()
        assert len(q_counts) == 22
        assert all(cnt >= 8 for _, cnt in q_counts)

        # Verify step-level DAG closure (both hard and recommended edges) for Mobile & Node.js
        # does not pull Web HTML/CSS via global prerequisites.
        for isolated_role in (
            "mobile_developer_react_native",
            "backend_developer_nodejs",
            "mobile_developer_ios",
            "mobile_developer_android",
            "mobile_developer_flutter",
        ):
            seeds = {
                (r[0], lvl)
                for r in conn.execute(
                    "SELECT skill_id, required_level FROM role_skills WHERE role_id = ?",
                    [isolated_role],
                ).fetchall()
                for lvl in range(1, int(r[1]) + 1)
            }
            edges = conn.execute(
                """
                SELECT skill_id, target_step_level, prereq_skill_id, min_prereq_level
                FROM skill_prerequisites
                WHERE scope_key IN ('__global__', ?)
                """,
                [isolated_role],
            ).fetchall()
            closure = set(seeds)
            changed = True
            while changed:
                changed = False
                for sk_id, tgt_lvl, pr_id, min_lvl in edges:
                    if (sk_id, int(tgt_lvl)) in closure:
                        for req_lvl in range(1, int(min_lvl) + 1):
                            if (pr_id, req_lvl) not in closure:
                                closure.add((pr_id, req_lvl))
                                changed = True
                for sk_id, lvl in list(closure):
                    if lvl > 1 and (sk_id, lvl - 1) not in closure:
                        closure.add((sk_id, lvl - 1))
                        changed = True
            closure_skills = {sk_id for sk_id, _ in closure}
            assert "html" not in closure_skills, f"{isolated_role} unexpectedly pulled html"
            assert "css" not in closure_skills, f"{isolated_role} unexpectedly pulled css"
    finally:
        conn.close()


def test_out_of_scope_resource_or_question_typo_and_subset_cli_guards(tmp_path: Path) -> None:
    import shutil

    from pipeline.build_knowledge_db import ROOT, load_silver_bundle

    # 1. Unknown resource skill fails loudly even outside slice3 scope.
    fake_root = tmp_path / "repo"
    shutil.copytree(ROOT / "data", fake_root / "data")
    res_path = fake_root / "data" / "curated" / "resources_curated.json"
    res_data = json.loads(res_path.read_text(encoding="utf-8"))
    res_data["resources"][-1]["skill"] = "typo_skill_name"
    res_path.write_text(json.dumps(res_data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown skill"):
        load_silver_bundle(fake_root, scope="slice3")

    # 2. Gate 4 detects >2 skills URL reuse across trailing-slash variants.
    db_path = tmp_path / "knowledge_url_norm.duckdb"
    build_knowledge_db(output_path=db_path, scope="slice3")
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            """
            UPDATE resources SET url = 'https://shared-docs.example.org/guide'
            WHERE resource_id = 'res_java_l0_l1_devjava_basics'
            """
        )
        conn.execute(
            """
            UPDATE resources SET url = 'https://shared-docs.example.org/guide/'
            WHERE resource_id = 'res_sql_l0_l1_mslearn_tsql'
            """
        )
        conn.execute(
            """
            UPDATE resources SET url = 'HTTPS://SHARED-DOCS.EXAMPLE.ORG/guide/'
            WHERE resource_id = 'res_git_l0_l1_mslearn_intro'
            """
        )
        report = run_quality_gates(conn, manifest_hash="test_hash", git_sha="deadbeef")
        assert report["gate_4_resource_coverage_attestation"]["passed"] is False
        assert any("reused across 3 skills" in v for v in report["gate_4_resource_coverage_attestation"]["violations"])
    finally:
        conn.close()

    # 3. Subset CLI builds require explicit --output to protect default storage/knowledge.duckdb.
    with pytest.raises(SystemExit):
        build_cli_main(["--scope", "slice3"])
    with pytest.raises(SystemExit):
        build_cli_main(["--cluster", "data_ai"])
