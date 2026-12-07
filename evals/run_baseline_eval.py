# SPDX-License-Identifier: MIT
"""Measure baseline v0.4.0 accuracy on evals/sample_inputs/benchmark_cases.json."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.catalog import DATA_DIR, load_roles, load_skill_vocabulary
from modules.curriculum import merge_academic_curriculum
from modules.matcher import compute_gap, extract_jd_skill_requirements, suggest_roles
from modules.recommender import build_timed_roadmap
from modules.skill_extractor import extract_skills, load_aliases, normalize_skill

DEFAULT_CASES = ROOT / "evals" / "sample_inputs" / "benchmark_cases.json"
DEFAULT_MANIFEST = ROOT / "data" / "curated" / "cluster_manifest.json"
DEFAULT_OUTPUT = ROOT / "evals" / "baseline_v0.4.0_report.json"
SPECIAL_TOKENS = {"c#", "c++", ".net core", "asp.net core", "ci/cd"}


def _git_info(root: Path) -> dict[str, str | None]:
    def _run(args: list[str]) -> str | None:
        try:
            out = subprocess.check_output(args, cwd=str(root), stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
            return out or None
        except (OSError, subprocess.SubprocessError):
            return None

    return {
        "git_sha": _run(["git", "rev-parse", "--short=12", "HEAD"]),
        "git_ref": _run(["git", "rev-parse", "--abbrev-ref", "HEAD"]),
    }


def _prf(pred: set[str], gold: set[str]) -> dict[str, float | int]:
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }


def _aggregate_counts(rows: list[dict[str, Any]], key: str) -> dict[str, float | int]:
    tp = sum(r[key]["tp"] for r in rows)
    fp = sum(r[key]["fp"] for r in rows)
    fn = sum(r[key]["fn"] for r in rows)
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }


def run_baseline_eval(cases_path: Path = DEFAULT_CASES) -> dict[str, Any]:
    """Run legacy v0.4.0 modules against the labeled benchmark set."""
    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = payload["cases"]
    roles = load_roles()
    roles_by_id = {r["id"]: r for r in roles}
    manifest = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
    target_22_ids = {r["role_id"] for r in manifest["roles"]}
    vocab = load_skill_vocabulary()
    aliases = load_aliases(DATA_DIR / "skill_aliases.json")
    raw_resources = json.loads((DATA_DIR / "resources.json").read_text(encoding="utf-8"))
    merged_resources = merge_academic_curriculum(raw_resources)

    per_case: list[dict[str, Any]] = []
    negated_total = 0
    negated_false_positives = 0
    special_total = 0
    special_hits = 0

    for case in cases:
        gold_cv = {normalize_skill(s) for s in case["expected_cv_skills"]}
        gold_neg = {normalize_skill(s) for s in case["expected_negated_skills"]}
        gold_jd_all = {
            normalize_skill(s) for s in (*case["expected_jd_must_have"], *case["expected_jd_nice_to_have"])
        }
        gold_jd_must = {normalize_skill(s) for s in case["expected_jd_must_have"]}

        pred_cv = set(extract_skills(case["cv_text"], vocab, aliases=aliases))
        jd_res = extract_jd_skill_requirements(case["jd_text"])
        pred_jd_all = set(jd_res.get("all_skills", []))
        pred_jd_must = set(jd_res.get("must_have", []))

        neg_fp = sorted(pred_cv & gold_neg)
        negated_total += len(gold_neg)
        negated_false_positives += len(neg_fp)

        expected_special = gold_cv & SPECIAL_TOKENS
        special_total += len(expected_special)
        special_hits += len(pred_cv & expected_special)

        expected_role = case["expected_role_id"]
        all_suggested = suggest_roles({"skills": sorted(pred_cv)}, top_k=len(roles))
        top_roles = [r["role_id"] for r in all_suggested[:3]]
        top_target22_roles = [r["role_id"] for r in all_suggested if r["role_id"] in target_22_ids][:3]
        top1_hit = bool(expected_role and top_roles and top_roles[0] == expected_role)
        top3_hit = bool(expected_role and expected_role in top_roles)
        top1_target22_hit = bool(expected_role and top_target22_roles and top_target22_roles[0] == expected_role)
        oos_misassigned_target22 = bool(
            not case["in_target_clusters"] and top_roles and top_roles[0] in target_22_ids
        )

        timed_weeks: int | None = None
        if expected_role and expected_role in roles_by_id:
            gap = compute_gap({sk: 1 for sk in pred_cv}, roles_by_id[expected_role])
            timed = build_timed_roadmap(gap, merged_resources, hours_per_week=8)
            timed_weeks = timed.get("total_weeks")

        per_case.append(
            {
                "case_id": case["case_id"],
                "in_target_clusters": case["in_target_clusters"],
                "slice": case["slice"],
                "expected_role_id": expected_role,
                "predicted_top3_roles": top_roles,
                "predicted_top3_in_target22": top_target22_roles,
                "role_top1_hit": top1_hit,
                "role_top3_hit": top3_hit,
                "role_top1_in_target22_hit": top1_target22_hit,
                "oos_misassigned_to_target_cluster": oos_misassigned_target22,
                "cv_metrics": _prf(pred_cv, gold_cv),
                "cv_missed": sorted(gold_cv - pred_cv),
                "cv_extra": sorted(pred_cv - gold_cv),
                "negation_false_positives": neg_fp,
                "jd_all_metrics": _prf(pred_jd_all, gold_jd_all),
                "jd_must_metrics": _prf(pred_jd_must, gold_jd_must),
                "timed_roadmap_total_weeks": timed_weeks,
            }
        )

    in_scope = [r for r in per_case if r["in_target_clusters"]]
    slice3 = [r for r in per_case if r["slice"] == "slice3"]
    out_of_scope = [r for r in per_case if not r["in_target_clusters"]]

    def _scope_summary(rows: list[dict[str, Any]], include_role: bool = True) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "case_count": len(rows),
            "cv_extraction": _aggregate_counts(rows, "cv_metrics"),
            "jd_all_extraction": _aggregate_counts(rows, "jd_all_metrics"),
            "jd_must_have_extraction": _aggregate_counts(rows, "jd_must_metrics"),
        }
        if include_role and rows:
            summary["role_top1_accuracy"] = round(sum(r["role_top1_hit"] for r in rows) / len(rows), 4)
            summary["role_top3_accuracy"] = round(sum(r["role_top3_hit"] for r in rows) / len(rows), 4)
            summary["role_top1_in_target22_accuracy"] = round(
                sum(r["role_top1_in_target22_hit"] for r in rows) / len(rows),
                4,
            )
            summary["timed_roadmap_non_null_rate"] = round(
                sum(r["timed_roadmap_total_weeks"] is not None for r in rows) / len(rows),
                4,
            )
        elif not include_role and rows:
            summary["misassigned_to_target_cluster_rate"] = round(
                sum(r["oos_misassigned_to_target_cluster"] for r in rows) / len(rows),
                4,
            )
        return summary

    git_meta = _git_info(ROOT)
    return {
        "baseline_label": "legacy_modules_v0.4.0_baseline",
        "evaluated_git_sha": git_meta["git_sha"],
        "evaluated_git_ref": git_meta["git_ref"],
        "evaluated_at": datetime.now(UTC).isoformat(),
        "cases_path": str(cases_path),
        "summary": {
            "in_target_clusters": _scope_summary(in_scope, include_role=True),
            "slice3": _scope_summary(slice3, include_role=True),
            "out_of_scope": _scope_summary(out_of_scope, include_role=False),
            "edge_cases": {
                "negated_skill_mentions": negated_total,
                "negation_false_positives": negated_false_positives,
                "negation_fp_rate": round(negated_false_positives / negated_total, 4) if negated_total else 0.0,
                "special_token_mentions": special_total,
                "special_token_hits": special_hits,
                "special_token_recall": round(special_hits / special_total, 4) if special_total else 1.0,
            },
        },
        "cases": per_case,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run baseline v0.4.0 evaluation benchmark.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    report = run_baseline_eval(args.cases)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
