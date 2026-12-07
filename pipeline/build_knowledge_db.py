# SPDX-License-Identifier: MIT
"""Bronze -> Silver -> Gold pipeline building storage/knowledge.duckdb with 7 Quality Gates."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import duckdb
import numpy as np
from pydantic import BaseModel, Field, model_validator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.text_norm import normalize_skill_name, normalize_url, slugify_skill_id

DEFAULT_OUTPUT = ROOT / "storage" / "knowledge.duckdb"
EMBEDDING_DIM = 384
EMBEDDING_MODEL = "char-ngram-hash-384-v1"
GLOBAL_SCOPE_KEY = "__global__"


class QualityGateError(RuntimeError):
    """Raised when one or more Gold Quality Gates fail."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        failed = [name for name, res in report.items() if not res["passed"]]
        super().__init__(f"Quality gates failed ({len(failed)}): {', '.join(failed)}")


# --- Pydantic v2 Silver input contracts ---


class ClusterSpec(BaseModel):
    cluster_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    name_vi: str = Field(min_length=1)
    description_vi: str = Field(min_length=1)
    riasec_vector: list[float] = Field(min_length=6, max_length=6)


class SupplementalSkillSpec(BaseModel):
    name: str = Field(min_length=1)
    required_level: int = Field(ge=1, le=3)
    weight: int = Field(ge=1, le=3)
    is_core: bool = False


class RoleManifestSpec(BaseModel):
    role_id: str = Field(min_length=1)
    cluster_id: str = Field(min_length=1)
    sub_track: str = Field(min_length=1)
    slice: Literal["slice3", "phase1b"]
    riasec_vector: list[float] = Field(min_length=6, max_length=6)
    summary_vi: str = Field(min_length=1)
    supplemental_skills: list[SupplementalSkillSpec] = Field(default_factory=list)
    provenance: dict[str, Any]


class ClusterManifest(BaseModel):
    schema_version: str
    clusters: list[ClusterSpec]
    roles: list[RoleManifestSpec]


class EffortTierSpec(BaseModel):
    from_level: int = Field(ge=0, le=2)
    to_level: int = Field(ge=1, le=3)
    min_hours: float = Field(gt=0)
    max_hours: float = Field(gt=0)
    default_hours: float = Field(gt=0)
    mini_project_template_vi: str = Field(min_length=1)
    checkpoint_criteria: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_bounds(self) -> EffortTierSpec:
        if self.to_level != self.from_level + 1:
            raise ValueError("Effort tier must satisfy to_level == from_level + 1")
        if not (self.min_hours <= self.default_hours <= self.max_hours):
            raise ValueError("Effort tier hours must satisfy min_hours <= default_hours <= max_hours")
        return self


class SkillSpec(BaseModel):
    canonical_name: str = Field(min_length=1)
    display_name_vi: str = Field(min_length=1)
    skill_type: Literal["hard_core", "framework_tool", "concept_architecture", "soft_meta"]
    domain_tag: str = Field(min_length=1)
    is_schedulable_in_tech_dag: bool = True
    description_vi: str = Field(min_length=1)
    effort_tiers: list[EffortTierSpec] = Field(default_factory=list)


class AliasSpec(BaseModel):
    alias_raw: str = Field(min_length=1)
    canonical_name: str = Field(min_length=1)
    source: Literal["legacy_alias", "curated_v1"]
    is_ambiguous: bool = False


class PrerequisiteSpec(BaseModel):
    skill: str = Field(min_length=1)
    target_step_level: int = Field(ge=1, le=3)
    prereq_skill: str = Field(min_length=1)
    min_prereq_level: int = Field(ge=1, le=3)
    relation_type: Literal["hard", "recommended"]
    scope_role_id: str | None = None
    rationale_vi: str = Field(min_length=1)


class SkillTaxonomyDag(BaseModel):
    schema_version: str
    skills: list[SkillSpec]
    skill_aliases: list[AliasSpec]
    skill_prerequisites: list[PrerequisiteSpec]


class CuratedResourceSpec(BaseModel):
    resource_id: str = Field(min_length=1)
    skill: str = Field(min_length=1)
    title: str = Field(min_length=1)
    type: Literal["course", "book", "doc", "article", "module", "project"]
    provider: str = Field(min_length=1)
    url: str = Field(min_length=1)
    language: Literal["vi", "en"]
    cost: Literal["free", "freemium", "paid"]
    level_from: int = Field(ge=0, le=2)
    level_to: int = Field(ge=1, le=3)
    duration_hours: float = Field(gt=0)
    duration_basis: Literal["official_syllabus", "curated_estimate"]
    content_review_status: Literal["reviewed", "partial"]
    quality_score: float = Field(ge=0.0, le=1.0)
    provenance: dict[str, Any]

    @model_validator(mode="after")
    def _check_levels(self) -> CuratedResourceSpec:
        if self.level_to <= self.level_from:
            raise ValueError("Resource must satisfy level_to > level_from")
        return self


class CuratedResourcesFile(BaseModel):
    schema_version: str
    resources: list[CuratedResourceSpec]


class RubricSpec(BaseModel):
    level_1_criteria: str = Field(min_length=1)
    level_2_criteria: str = Field(min_length=1)
    level_3_criteria: str = Field(min_length=1)


class CuratedQuestionSpec(BaseModel):
    question_id: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    skill: str = Field(min_length=1)
    q_type: Literal["technical", "scenario"]
    level: int = Field(ge=1, le=3)
    weight: int = Field(ge=1, le=3)
    time_minutes: int = Field(ge=1, le=15)
    question_text: str = Field(min_length=1)
    context_scenario: str = Field(min_length=1)
    good_answer_points: list[str] = Field(min_length=1)
    red_flags: list[str] = Field(min_length=1)
    evaluation_rubric: RubricSpec
    reference_answer: str = Field(min_length=1)
    follow_ups: list[str] = Field(min_length=1)
    quality_status: Literal["curated", "reviewed"]
    provenance: dict[str, Any]


class CuratedQuestionsFile(BaseModel):
    schema_version: str
    questions: list[CuratedQuestionSpec]


# --- Deterministic offline 384-dim embeddings ---


def embed_text_384(text: str) -> list[float]:
    """Deterministic unit-norm 384-d CountSketch char/word embedding.

    shortcut: deterministic char-ngram hash-384 in Phase 1; swap to Xenova/multilingual-e5-small INT8 ONNX in Phase 2.
    """
    norm = normalize_skill_name(text) or "empty"
    vec = np.zeros(EMBEDDING_DIM, dtype=np.float64)
    tokens = re.findall(r"[^\s,;:/()]+", norm)
    features: list[str] = []
    for tok in tokens:
        features.append(f"w:{tok}")
        padded = f"<{tok}>"
        for n in (3, 4, 5):
            if len(padded) >= n:
                for idx in range(len(padded) - n + 1):
                    features.append(f"c{n}:{padded[idx : idx + n]}")
    if not features:
        features.append(f"raw:{norm}")
    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "little")
        bucket = val % EMBEDDING_DIM
        sign = 1.0 if ((val >> 16) & 1) == 0 else -1.0
        weight = 1.5 if feat.startswith("w:") else 1.0
        vec[bucket] += sign * weight
    l2 = float(np.linalg.norm(vec))
    if l2 == 0.0:
        vec[0] = 1.0
    else:
        vec /= l2
    return [float(x) for x in vec.astype(np.float32)]


# --- Bronze -> Silver loader ---


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _compute_manifest_hash(paths: list[Path]) -> str:
    hasher = hashlib.sha256()
    for path in sorted(paths, key=lambda p: p.as_posix()):
        hasher.update(path.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def _detect_git_sha(root: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(root),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out or None
    except (OSError, subprocess.SubprocessError):
        return None


def _resolve_multi_hop(alias_map: dict[str, str], name: str) -> str:
    current = normalize_skill_name(name)
    seen: set[str] = set()
    while current in alias_map and current not in seen:
        seen.add(current)
        current = alias_map[current]
    return current


def load_silver_bundle(
    root: Path,
    scope: Literal["slice3", "all"] = "slice3",
    cluster: str | None = None,
) -> dict[str, Any]:
    """Load Bronze + Curated sources and normalize them into a validated Silver bundle."""
    curated_dir = root / "data" / "curated"
    input_files = [
        root / "data" / "roles.json",
        root / "data" / "skill_aliases.json",
        curated_dir / "cluster_manifest.json",
        curated_dir / "skill_taxonomy_dag.json",
        curated_dir / "resources_curated.json",
        curated_dir / "link_attestation.json",
        curated_dir / "questions_curated.json",
    ]
    manifest_hash = _compute_manifest_hash(input_files)

    legacy_roles = {r["id"]: r for r in _read_json(root / "data" / "roles.json")}
    legacy_aliases_raw: dict[str, str] = _read_json(root / "data" / "skill_aliases.json")
    manifest = ClusterManifest.model_validate(_read_json(curated_dir / "cluster_manifest.json"))
    taxonomy = SkillTaxonomyDag.model_validate(_read_json(curated_dir / "skill_taxonomy_dag.json"))
    resources_file = CuratedResourcesFile.model_validate(_read_json(curated_dir / "resources_curated.json"))
    attestation_raw = _read_json(curated_dir / "link_attestation.json")
    questions_file = CuratedQuestionsFile.model_validate(_read_json(curated_dir / "questions_curated.json"))

    all_manifest_role_ids = [r.role_id for r in manifest.roles]
    if len(all_manifest_role_ids) != len(set(all_manifest_role_ids)):
        raise ValueError("Duplicate role_id entries found in cluster_manifest.json")
    all_manifest_role_set = set(all_manifest_role_ids)
    unknown_manifest_roles = sorted(all_manifest_role_set - set(legacy_roles))
    if unknown_manifest_roles:
        raise ValueError(f"Manifest roles missing from data/roles.json: {unknown_manifest_roles}")

    valid_cluster_ids = {c.cluster_id for c in manifest.clusters}
    if cluster is not None and cluster not in valid_cluster_ids:
        raise ValueError(f"Unknown cluster={cluster!r}; expected one of {sorted(valid_cluster_ids)}")
    if cluster is not None:
        selected_roles = [r for r in manifest.roles if r.cluster_id == cluster]
    else:
        selected_roles = [r for r in manifest.roles if scope == "all" or r.slice == scope]
    if not selected_roles:
        raise ValueError(f"No roles matched scope={scope!r}, cluster={cluster!r}")
    if cluster is None and scope == "all" and not (15 <= len(selected_roles) <= 25):
        raise ValueError(f"Full scope expects 15-25 roles per AGENTS.md, got {len(selected_roles)}")
    selected_role_ids = {r.role_id for r in selected_roles}
    active_cluster_ids = {r.cluster_id for r in selected_roles}
    clusters = [c for c in manifest.clusters if c.cluster_id in active_cluster_ids]

    # Build role records & active skill names required by selected roles.
    roles_rows: list[dict[str, Any]] = []
    role_skills_raw: list[tuple[str, str, int, int, bool]] = []
    active_canonical_names: set[str] = set()

    for rm in selected_roles:
        if rm.role_id not in legacy_roles:
            raise ValueError(f"Role {rm.role_id!r} in cluster_manifest.json missing from data/roles.json")
        base = legacy_roles[rm.role_id]
        roles_rows.append(
            {
                "role_id": rm.role_id,
                "cluster_id": rm.cluster_id,
                "name": base["name"],
                "name_vi": base["name_vi"],
                "difficulty": base["difficulty"],
                "learning_time_months": int(base["learning_time_months"]),
                "riasec_vector": rm.riasec_vector,
                "summary_vi": rm.summary_vi,
                "provenance_json": json.dumps(rm.provenance, ensure_ascii=False),
            }
        )
        seen_role_skills: set[str] = set()
        for sk in base["skills"]:
            cname = normalize_skill_name(sk["name"])
            seen_role_skills.add(cname)
            active_canonical_names.add(cname)
            role_skills_raw.append((rm.role_id, cname, int(sk["level"]), int(sk["weight"]), True))
        for sup in rm.supplemental_skills:
            cname = normalize_skill_name(sup.name)
            if cname not in seen_role_skills:
                seen_role_skills.add(cname)
                active_canonical_names.add(cname)
                role_skills_raw.append((rm.role_id, cname, sup.required_level, sup.weight, sup.is_core))

    # Index curated skills by canonical_name and check slug uniqueness.
    taxonomy_by_name: dict[str, SkillSpec] = {}
    name_to_skill_id: dict[str, str] = {}
    slug_owner: dict[str, str] = {}
    for sk in taxonomy.skills:
        cname = normalize_skill_name(sk.canonical_name)
        sid = slugify_skill_id(cname)
        if sid in slug_owner and slug_owner[sid] != cname:
            raise ValueError(f"Skill slug collision: {cname!r} and {slug_owner[sid]!r} -> {sid!r}")
        slug_owner[sid] = cname
        taxonomy_by_name[cname] = sk
        name_to_skill_id[cname] = sid

    # Validate every prerequisite scope/endpoint against full manifest & taxonomy before scope filtering.
    for edge in taxonomy.skill_prerequisites:
        if edge.scope_role_id is not None and edge.scope_role_id not in all_manifest_role_set:
            raise ValueError(
                f"Prerequisite edge for {edge.skill!r} references unknown scope_role_id={edge.scope_role_id!r}"
            )
        sk_name = normalize_skill_name(edge.skill)
        pr_name = normalize_skill_name(edge.prereq_skill)
        if sk_name not in taxonomy_by_name:
            raise ValueError(f"Prerequisite edge references unknown skill={edge.skill!r}")
        if pr_name not in taxonomy_by_name:
            raise ValueError(f"Prerequisite edge references unknown prereq_skill={edge.prereq_skill!r}")

    for q in questions_file.questions:
        if q.role_id not in all_manifest_role_set:
            raise ValueError(f"Question {q.question_id!r} references unknown role_id={q.role_id!r}")
        if normalize_skill_name(q.skill) not in taxonomy_by_name:
            raise ValueError(f"Question {q.question_id!r} references unknown skill={q.skill!r}")

    for res in resources_file.resources:
        if normalize_skill_name(res.skill) not in taxonomy_by_name:
            raise ValueError(f"Resource {res.resource_id!r} references unknown skill={res.skill!r}")

    # Pull in any prerequisite skills referenced by active skills so closure stays inside active catalog.
    changed = True
    while changed:
        changed = False
        for edge in taxonomy.skill_prerequisites:
            sk_name = normalize_skill_name(edge.skill)
            pr_name = normalize_skill_name(edge.prereq_skill)
            if edge.scope_role_id is not None and edge.scope_role_id not in selected_role_ids:
                continue
            if sk_name in active_canonical_names and pr_name not in active_canonical_names:
                active_canonical_names.add(pr_name)
                changed = True

    missing_taxonomy = sorted(active_canonical_names - set(taxonomy_by_name))
    if missing_taxonomy:
        raise ValueError(f"Missing skill taxonomy entries for scope={scope}: {missing_taxonomy}")

    skills_rows: list[dict[str, Any]] = []
    effort_rows: list[dict[str, Any]] = []
    for cname in sorted(active_canonical_names):
        spec = taxonomy_by_name[cname]
        sid = name_to_skill_id[cname]
        embed_input = f"{spec.canonical_name} | {spec.display_name_vi} | {spec.domain_tag} | {spec.description_vi}"
        skills_rows.append(
            {
                "skill_id": sid,
                "canonical_name": cname,
                "display_name_vi": spec.display_name_vi,
                "skill_type": spec.skill_type,
                "domain_tag": spec.domain_tag,
                "is_schedulable_in_tech_dag": spec.is_schedulable_in_tech_dag,
                "description_vi": spec.description_vi,
                "embedding": embed_text_384(embed_input),
                "embedding_model": EMBEDDING_MODEL,
            }
        )
        for tier in spec.effort_tiers:
            effort_rows.append(
                {
                    "skill_id": sid,
                    "from_level": tier.from_level,
                    "to_level": tier.to_level,
                    "min_hours": float(tier.min_hours),
                    "max_hours": float(tier.max_hours),
                    "default_hours": float(tier.default_hours),
                    "mini_project_template_vi": tier.mini_project_template_vi,
                    "checkpoint_criteria_json": json.dumps(tier.checkpoint_criteria, ensure_ascii=False),
                }
            )

    # Role embeddings built from role metadata + required skill names.
    role_skill_labels: dict[str, list[str]] = defaultdict(list)
    role_skills_rows: list[dict[str, Any]] = []
    for role_id, cname, req_level, weight, is_core in role_skills_raw:
        sid = name_to_skill_id[cname]
        role_skill_labels[role_id].append(f"{cname} ({taxonomy_by_name[cname].display_name_vi})")
        role_skills_rows.append(
            {
                "role_id": role_id,
                "skill_id": sid,
                "required_level": req_level,
                "weight": weight,
                "is_core": is_core,
            }
        )
    for role_row in roles_rows:
        role_text = (
            f"{role_row['name']} | {role_row['name_vi']} | {role_row['summary_vi']} | "
            + ", ".join(role_skill_labels[role_row["role_id"]])
        )
        role_row["role_embedding"] = embed_text_384(role_text)

    # Multi-hop alias merge (curated overrides legacy; only targets in active_canonical_names).
    raw_hop_map = {
        normalize_skill_name(k): normalize_skill_name(v)
        for k, v in legacy_aliases_raw.items()
        if normalize_skill_name(k) and normalize_skill_name(v)
    }
    for alias in taxonomy.skill_aliases:
        raw_hop_map[normalize_skill_name(alias.alias_raw)] = normalize_skill_name(alias.canonical_name)

    alias_rows_by_norm: dict[str, dict[str, Any]] = {}
    for raw_k, raw_v in legacy_aliases_raw.items():
        anorm = normalize_skill_name(raw_k)
        target = _resolve_multi_hop(raw_hop_map, raw_v)
        if anorm and target in active_canonical_names and anorm != target:
            alias_rows_by_norm[anorm] = {
                "alias_norm": anorm,
                "skill_id": name_to_skill_id[target],
                "alias_raw": raw_k.strip(),
                "source": "legacy_alias",
                "is_ambiguous": False,
            }
    for alias in taxonomy.skill_aliases:
        anorm = normalize_skill_name(alias.alias_raw)
        target = _resolve_multi_hop(raw_hop_map, alias.canonical_name)
        if anorm and target in active_canonical_names and anorm != target:
            alias_rows_by_norm[anorm] = {
                "alias_norm": anorm,
                "skill_id": name_to_skill_id[target],
                "alias_raw": alias.alias_raw.strip(),
                "source": alias.source,
                "is_ambiguous": alias.is_ambiguous,
            }

    # Prerequisites scoped to active skills & roles.
    prereq_rows: list[dict[str, Any]] = []
    for edge in taxonomy.skill_prerequisites:
        sk_name = normalize_skill_name(edge.skill)
        pr_name = normalize_skill_name(edge.prereq_skill)
        if edge.scope_role_id is not None and edge.scope_role_id not in selected_role_ids:
            continue
        if sk_name not in active_canonical_names or pr_name not in active_canonical_names:
            continue
        scope_key = edge.scope_role_id if edge.scope_role_id is not None else GLOBAL_SCOPE_KEY
        prereq_rows.append(
            {
                "skill_id": name_to_skill_id[sk_name],
                "target_step_level": edge.target_step_level,
                "prereq_skill_id": name_to_skill_id[pr_name],
                "min_prereq_level": edge.min_prereq_level,
                "relation_type": edge.relation_type,
                "scope_role_id": edge.scope_role_id,
                "scope_key": scope_key,
                "rationale_vi": edge.rationale_vi,
            }
        )

    # Link attestation lookup keyed by normalized URL.
    attestation_by_url: dict[str, dict[str, Any]] = {}
    for item in attestation_raw.get("results", []):
        try:
            key = normalize_url(item["url"])
        except ValueError:
            key = item["url"]
        attestation_by_url[key] = item

    resources_rows: list[dict[str, Any]] = []
    for res in resources_file.resources:
        cname = normalize_skill_name(res.skill)
        if cname not in active_canonical_names:
            continue
        norm_url = normalize_url(res.url)
        att = attestation_by_url.get(norm_url)
        http_status = int(att["status_code"]) if att and att.get("status_code") is not None else None
        last_checked = att.get("checked_at") if att else None
        final_norm = None
        if att and att.get("final_url"):
            try:
                final_norm = normalize_url(att["final_url"])
            except ValueError:
                final_norm = att["final_url"]
        verified = bool(
            att
            and att.get("verification") == "transport_only"
            and att.get("status") in {"reachable", "redirect"}
            and http_status is not None
            and 200 <= http_status < 300
            and final_norm == norm_url
        )
        resources_rows.append(
            {
                "resource_id": res.resource_id,
                "skill_id": name_to_skill_id[cname],
                "title": res.title,
                "type": res.type,
                "provider": res.provider,
                "url": res.url,
                "language": res.language,
                "cost": res.cost,
                "level_from": res.level_from,
                "level_to": res.level_to,
                "duration_hours": float(res.duration_hours),
                "duration_basis": res.duration_basis,
                "content_review_status": res.content_review_status,
                "verified": verified,
                "http_status": http_status,
                "last_checked": last_checked,
                "quality_score": float(res.quality_score),
                "provenance_json": json.dumps(res.provenance, ensure_ascii=False),
            }
        )

    questions_rows: list[dict[str, Any]] = []
    for q in questions_file.questions:
        if q.role_id not in selected_role_ids:
            continue
        cname = normalize_skill_name(q.skill)
        if cname not in active_canonical_names:
            raise ValueError(f"Question {q.question_id!r} references unknown skill {q.skill!r}")
        q_embed_text = (
            f"{q.role_id} | {cname} | {q.question_text} | {q.context_scenario} | "
            + " ".join(q.good_answer_points)
        )
        questions_rows.append(
            {
                "question_id": q.question_id,
                "role_id": q.role_id,
                "skill_id": name_to_skill_id[cname],
                "q_type": q.q_type,
                "level": q.level,
                "weight": q.weight,
                "time_minutes": q.time_minutes,
                "question_text": q.question_text,
                "context_scenario": q.context_scenario,
                "good_answer_points": json.dumps(q.good_answer_points, ensure_ascii=False),
                "red_flags": json.dumps(q.red_flags, ensure_ascii=False),
                "evaluation_rubric": json.dumps(q.evaluation_rubric.model_dump(), ensure_ascii=False),
                "reference_answer": q.reference_answer,
                "follow_ups": json.dumps(q.follow_ups, ensure_ascii=False),
                "quality_status": q.quality_status,
                "embedding": embed_text_384(q_embed_text),
                "provenance_json": json.dumps(q.provenance, ensure_ascii=False),
            }
        )

    return {
        "scope": scope,
        "cluster": cluster,
        "manifest_hash": manifest_hash,
        "git_sha": _detect_git_sha(root),
        "clusters": [c.model_dump() for c in clusters],
        "roles": roles_rows,
        "skills": skills_rows,
        "skill_aliases": list(alias_rows_by_norm.values()),
        "skill_prerequisites": prereq_rows,
        "role_skills": role_skills_rows,
        "skill_effort_tiers": effort_rows,
        "resources": resources_rows,
        "interview_questions": questions_rows,
    }


# --- DuckDB Gold DDL ---

DUCKDB_DDL = """
CREATE TABLE clusters (
    cluster_id        VARCHAR PRIMARY KEY,
    name              VARCHAR NOT NULL,
    name_vi           VARCHAR NOT NULL,
    description_vi    VARCHAR NOT NULL,
    riasec_vector     FLOAT[6] NOT NULL
);

CREATE TABLE roles (
    role_id               VARCHAR PRIMARY KEY,
    cluster_id            VARCHAR NOT NULL REFERENCES clusters(cluster_id),
    name                  VARCHAR NOT NULL,
    name_vi               VARCHAR NOT NULL,
    difficulty            VARCHAR NOT NULL CHECK (difficulty IN ('dễ', 'trung bình', 'khó', 'rất khó')),
    learning_time_months  INTEGER NOT NULL CHECK (learning_time_months > 0),
    riasec_vector         FLOAT[6] NOT NULL,
    role_embedding        FLOAT[384] NOT NULL,
    summary_vi            VARCHAR NOT NULL,
    provenance_json       JSON NOT NULL
);

CREATE TABLE skills (
    skill_id                    VARCHAR PRIMARY KEY,
    canonical_name              VARCHAR NOT NULL UNIQUE,
    display_name_vi             VARCHAR NOT NULL,
    skill_type                  VARCHAR NOT NULL CHECK (skill_type IN ('hard_core', 'framework_tool', 'concept_architecture', 'soft_meta')),
    domain_tag                  VARCHAR NOT NULL,
    is_schedulable_in_tech_dag  BOOLEAN NOT NULL DEFAULT TRUE,
    description_vi              VARCHAR NOT NULL,
    embedding                   FLOAT[384] NOT NULL,
    embedding_model             VARCHAR NOT NULL
);

CREATE TABLE skill_aliases (
    alias_norm    VARCHAR PRIMARY KEY,
    skill_id      VARCHAR NOT NULL REFERENCES skills(skill_id),
    alias_raw     VARCHAR NOT NULL,
    source        VARCHAR NOT NULL,
    is_ambiguous  BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE skill_prerequisites (
    skill_id           VARCHAR NOT NULL REFERENCES skills(skill_id),
    target_step_level  TINYINT NOT NULL CHECK (target_step_level BETWEEN 1 AND 3),
    prereq_skill_id    VARCHAR NOT NULL REFERENCES skills(skill_id),
    min_prereq_level   TINYINT NOT NULL CHECK (min_prereq_level BETWEEN 1 AND 3),
    relation_type      VARCHAR NOT NULL CHECK (relation_type IN ('hard', 'recommended')),
    scope_role_id      VARCHAR REFERENCES roles(role_id),
    scope_key          VARCHAR NOT NULL DEFAULT '__global__',
    rationale_vi       VARCHAR NOT NULL,
    PRIMARY KEY (skill_id, target_step_level, prereq_skill_id, scope_key),
    CHECK (skill_id <> prereq_skill_id),
    CHECK ((scope_role_id IS NULL AND scope_key = '__global__') OR (scope_role_id = scope_key))
);

CREATE TABLE role_skills (
    role_id         VARCHAR NOT NULL REFERENCES roles(role_id),
    skill_id        VARCHAR NOT NULL REFERENCES skills(skill_id),
    required_level  TINYINT NOT NULL CHECK (required_level BETWEEN 1 AND 3),
    weight          TINYINT NOT NULL CHECK (weight BETWEEN 1 AND 3),
    is_core         BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (role_id, skill_id)
);

CREATE TABLE skill_effort_tiers (
    skill_id                   VARCHAR NOT NULL REFERENCES skills(skill_id),
    from_level                 TINYINT NOT NULL CHECK (from_level BETWEEN 0 AND 2),
    to_level                   TINYINT NOT NULL CHECK (to_level BETWEEN 1 AND 3),
    min_hours                  DOUBLE NOT NULL CHECK (min_hours > 0),
    max_hours                  DOUBLE NOT NULL CHECK (max_hours >= min_hours),
    default_hours              DOUBLE NOT NULL CHECK (default_hours BETWEEN min_hours AND max_hours),
    mini_project_template_vi   VARCHAR NOT NULL,
    checkpoint_criteria_json   JSON NOT NULL,
    PRIMARY KEY (skill_id, from_level, to_level),
    CHECK (to_level = from_level + 1)
);

CREATE TABLE resources (
    resource_id            VARCHAR PRIMARY KEY,
    skill_id               VARCHAR NOT NULL REFERENCES skills(skill_id),
    title                  VARCHAR NOT NULL,
    type                   VARCHAR NOT NULL CHECK (type IN ('course', 'book', 'doc', 'article', 'module', 'project')),
    provider               VARCHAR NOT NULL,
    url                    VARCHAR NOT NULL,
    language               VARCHAR NOT NULL CHECK (language IN ('vi', 'en')),
    cost                   VARCHAR NOT NULL CHECK (cost IN ('free', 'freemium', 'paid')),
    level_from             TINYINT NOT NULL CHECK (level_from BETWEEN 0 AND 2),
    level_to               TINYINT NOT NULL CHECK (level_to BETWEEN 1 AND 3),
    duration_hours         DOUBLE NOT NULL CHECK (duration_hours > 0),
    duration_basis         VARCHAR NOT NULL,
    content_review_status  VARCHAR NOT NULL CHECK (content_review_status IN ('reviewed', 'partial')),
    verified               BOOLEAN NOT NULL,
    http_status            INTEGER,
    last_checked           TIMESTAMP,
    quality_score          DOUBLE NOT NULL,
    provenance_json        JSON NOT NULL
);

CREATE TABLE interview_questions (
    question_id        VARCHAR PRIMARY KEY,
    role_id            VARCHAR NOT NULL REFERENCES roles(role_id),
    skill_id           VARCHAR NOT NULL REFERENCES skills(skill_id),
    q_type             VARCHAR NOT NULL CHECK (q_type IN ('technical', 'scenario')),
    level              TINYINT NOT NULL CHECK (level BETWEEN 1 AND 3),
    weight             TINYINT NOT NULL CHECK (weight BETWEEN 1 AND 3),
    time_minutes       TINYINT NOT NULL CHECK (time_minutes BETWEEN 1 AND 15),
    question_text      VARCHAR NOT NULL,
    context_scenario   VARCHAR NOT NULL,
    good_answer_points JSON NOT NULL,
    red_flags          JSON NOT NULL,
    evaluation_rubric  JSON NOT NULL,
    reference_answer   VARCHAR NOT NULL,
    follow_ups         JSON NOT NULL,
    quality_status     VARCHAR NOT NULL CHECK (quality_status IN ('curated', 'reviewed')),
    embedding          FLOAT[384] NOT NULL,
    provenance_json    JSON NOT NULL
);

CREATE TABLE pipeline_metadata (
    build_id             VARCHAR PRIMARY KEY,
    git_sha              VARCHAR,
    source_manifest_hash VARCHAR NOT NULL,
    embedding_model      VARCHAR NOT NULL,
    built_at             TIMESTAMP NOT NULL,
    role_count           INTEGER NOT NULL,
    skill_count          INTEGER NOT NULL,
    resource_count       INTEGER NOT NULL,
    question_count       INTEGER NOT NULL,
    gate_status          VARCHAR NOT NULL CHECK (gate_status = 'PASSED')
);
"""


# --- 7 Quality Gates ---


def _kahn_cycle_nodes(
    nodes: set[tuple[str, int]],
    edges: set[tuple[tuple[str, int], tuple[str, int]]],
) -> list[tuple[str, int]]:
    adj: dict[tuple[str, int], list[tuple[str, int]]] = defaultdict(list)
    indegree: dict[tuple[str, int], int] = {node: 0 for node in nodes}
    for src, dst in edges:
        adj[src].append(dst)
        indegree[dst] = indegree.get(dst, 0) + 1
    queue = deque(node for node, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in adj[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited == len(nodes):
        return []
    return sorted(node for node, deg in indegree.items() if deg > 0)


def _check_embeddings(conn: duckdb.DuckDBPyConnection) -> list[str]:
    violations: list[str] = []
    specs = [
        ("roles", "role_id", "role_embedding"),
        ("skills", "skill_id", "embedding"),
        ("interview_questions", "question_id", "embedding"),
    ]
    for table, id_col, vec_col in specs:
        rows = conn.execute(f"SELECT {id_col}, {vec_col} FROM {table}").fetchall()
        for row_id, vec in rows:
            if vec is None or len(vec) != EMBEDDING_DIM:
                violations.append(f"{table}.{row_id}: invalid dim {None if vec is None else len(vec)}")
                continue
            arr = np.asarray(vec, dtype=np.float64)
            if not np.all(np.isfinite(arr)):
                violations.append(f"{table}.{row_id}: non-finite values in embedding")
                continue
            norm = float(np.linalg.norm(arr))
            if not (0.99 <= norm <= 1.01):
                violations.append(f"{table}.{row_id}: L2 norm {norm:.4f} outside [0.99, 1.01]")
    return violations


def run_quality_gates(
    conn: duckdb.DuckDBPyConnection,
    *,
    manifest_hash: str,
    git_sha: str | None,
    embedding_model: str = EMBEDDING_MODEL,
) -> dict[str, dict[str, Any]]:
    """Run all 7 Gold Quality Gates; insert pipeline_metadata only when Gates 1-6 pass."""
    report: dict[str, dict[str, Any]] = {}

    # Gate 1: Schema & FK Integrity
    g1_errors: list[str] = []
    required_tables = [
        "clusters",
        "roles",
        "skills",
        "skill_aliases",
        "skill_prerequisites",
        "role_skills",
        "skill_effort_tiers",
        "resources",
        "interview_questions",
        "pipeline_metadata",
    ]
    existing_tables = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
    missing_tables = [t for t in required_tables if t not in existing_tables]
    if missing_tables:
        g1_errors.append(f"Missing tables: {missing_tables}")
    for non_empty in required_tables[:-1]:
        cnt = conn.execute(f"SELECT COUNT(*) FROM {non_empty}").fetchone()[0]
        if cnt == 0:
            g1_errors.append(f"Table {non_empty} is empty")
    fk_queries = [
        ("roles.cluster_id", "SELECT COUNT(*) FROM roles r LEFT JOIN clusters c ON r.cluster_id = c.cluster_id WHERE c.cluster_id IS NULL"),
        ("role_skills.role_id", "SELECT COUNT(*) FROM role_skills rs LEFT JOIN roles r ON rs.role_id = r.role_id WHERE r.role_id IS NULL"),
        ("role_skills.skill_id", "SELECT COUNT(*) FROM role_skills rs LEFT JOIN skills s ON rs.skill_id = s.skill_id WHERE s.skill_id IS NULL"),
        ("skill_aliases.skill_id", "SELECT COUNT(*) FROM skill_aliases a LEFT JOIN skills s ON a.skill_id = s.skill_id WHERE s.skill_id IS NULL"),
        ("skill_prerequisites.skill_id", "SELECT COUNT(*) FROM skill_prerequisites p LEFT JOIN skills s ON p.skill_id = s.skill_id WHERE s.skill_id IS NULL"),
        ("skill_prerequisites.prereq_skill_id", "SELECT COUNT(*) FROM skill_prerequisites p LEFT JOIN skills s ON p.prereq_skill_id = s.skill_id WHERE s.skill_id IS NULL"),
        ("skill_effort_tiers.skill_id", "SELECT COUNT(*) FROM skill_effort_tiers e LEFT JOIN skills s ON e.skill_id = s.skill_id WHERE s.skill_id IS NULL"),
        ("resources.skill_id", "SELECT COUNT(*) FROM resources r LEFT JOIN skills s ON r.skill_id = s.skill_id WHERE s.skill_id IS NULL"),
        ("interview_questions.role_id", "SELECT COUNT(*) FROM interview_questions q LEFT JOIN roles r ON q.role_id = r.role_id WHERE r.role_id IS NULL"),
        ("interview_questions.skill_id", "SELECT COUNT(*) FROM interview_questions q LEFT JOIN skills s ON q.skill_id = s.skill_id WHERE s.skill_id IS NULL"),
    ]
    for label, sql in fk_queries:
        orphans = conn.execute(sql).fetchone()[0]
        if orphans:
            g1_errors.append(f"Orphan FK in {label}: {orphans}")
    report["gate_1_schema_fk"] = {"passed": not g1_errors, "violations": g1_errors}

    # Gate 2: Expanded Step-DAG Acyclicity
    g2_errors: list[str] = []
    schedulable_skills = {
        r[0] for r in conn.execute("SELECT skill_id FROM skills WHERE is_schedulable_in_tech_dag = TRUE").fetchall()
    }
    role_ids = [r[0] for r in conn.execute("SELECT role_id FROM roles ORDER BY role_id").fetchall()]
    all_edges = conn.execute(
        "SELECT skill_id, target_step_level, prereq_skill_id, min_prereq_level, scope_key FROM skill_prerequisites"
    ).fetchall()
    for sk_id, _, pr_id, _, scope_key in all_edges:
        if sk_id not in schedulable_skills:
            g2_errors.append(f"Non-schedulable target skill in prerequisite edge: {sk_id} (scope={scope_key})")
        if pr_id not in schedulable_skills:
            g2_errors.append(f"Non-schedulable prereq skill in prerequisite edge: {pr_id} (scope={scope_key})")

    step_nodes: set[tuple[str, int]] = {(sid, lvl) for sid in schedulable_skills for lvl in (1, 2, 3)}
    intrinsic_edges: set[tuple[tuple[str, int], tuple[str, int]]] = {
        ((sid, lvl), (sid, lvl + 1)) for sid in schedulable_skills for lvl in (1, 2)
    }
    for check_scope in [GLOBAL_SCOPE_KEY, *role_ids]:
        scoped_edges = set(intrinsic_edges)
        for sk_id, tgt_lvl, pr_id, min_lvl, scope_key in all_edges:
            if scope_key == GLOBAL_SCOPE_KEY or scope_key == check_scope:
                scoped_edges.add(((pr_id, int(min_lvl)), (sk_id, int(tgt_lvl))))
        cycle_nodes = _kahn_cycle_nodes(step_nodes, scoped_edges)
        if cycle_nodes:
            g2_errors.append(f"Step-DAG cycle detected in scope={check_scope}: {cycle_nodes[:10]}")
    report["gate_2_step_dag_acyclic"] = {"passed": not g2_errors, "violations": g2_errors}

    # Gate 3: Effort Completeness
    g3_errors: list[str] = []
    tier_rows = conn.execute(
        """
        SELECT skill_id, from_level, to_level, min_hours, default_hours, max_hours,
               mini_project_template_vi, checkpoint_criteria_json
        FROM skill_effort_tiers
        """
    ).fetchall()
    tiers_by_skill: dict[str, dict[tuple[int, int], tuple[float, float, float]]] = defaultdict(dict)
    for sid, f_lvl, t_lvl, min_h, def_h, max_h, proj, crit_json in tier_rows:
        tiers_by_skill[sid][(int(f_lvl), int(t_lvl))] = (float(min_h), float(def_h), float(max_h))
        if (
            not all(math.isfinite(float(h)) for h in (min_h, def_h, max_h))
            or not (0 < min_h <= def_h <= max_h)
        ):
            g3_errors.append(f"Invalid or non-finite hour bounds for {sid} ({f_lvl}->{t_lvl})")
        if not (proj and str(proj).strip()):
            g3_errors.append(f"Empty mini_project_template_vi for {sid} ({f_lvl}->{t_lvl})")
        crit = json.loads(crit_json) if isinstance(crit_json, str) else crit_json
        if not isinstance(crit, list) or not crit or any(not str(c).strip() for c in crit):
            g3_errors.append(f"Invalid checkpoint_criteria_json for {sid} ({f_lvl}->{t_lvl})")
    for sid in sorted(schedulable_skills):
        missing_steps = [step for step in ((0, 1), (1, 2), (2, 3)) if step not in tiers_by_skill[sid]]
        if missing_steps:
            g3_errors.append(f"Skill {sid} missing effort tiers: {missing_steps}")
    report["gate_3_effort_completeness"] = {"passed": not g3_errors, "violations": g3_errors}

    # Gate 4: Resource Coverage, Step-Fit & Attestation
    g4_errors: list[str] = []
    unverified_cnt = conn.execute(
        """
        SELECT COUNT(*) FROM resources
        WHERE verified = FALSE
           OR http_status IS NULL
           OR http_status NOT BETWEEN 200 AND 299
           OR last_checked IS NULL
           OR duration_hours <= 0
           OR isnan(duration_hours)
           OR isinf(duration_hours)
        """
    ).fetchone()[0]
    if unverified_cnt:
        g4_errors.append(f"Found {unverified_cnt} unverified or invalid resources")

    url_skill_map: dict[str, set[str]] = defaultdict(set)
    for sid, raw_url in conn.execute("SELECT skill_id, url FROM resources").fetchall():
        try:
            url_key = normalize_url(raw_url)
        except ValueError:
            url_key = raw_url
        url_skill_map[url_key].add(sid)
    for url_key, sids in sorted(url_skill_map.items()):
        if len(sids) > 2:
            g4_errors.append(f"Generic/catalog URL reused across {len(sids)} skills: {url_key}")

    # Every schedulable step reachable in active roles (or prerequisite targets) must have >=1 verified step-fitting resource.
    required_steps: set[tuple[str, int]] = set()
    for sid, req_lvl in conn.execute(
        """
        SELECT rs.skill_id, MAX(rs.required_level)
        FROM role_skills rs
        JOIN skills s ON s.skill_id = rs.skill_id
        WHERE s.is_schedulable_in_tech_dag = TRUE
        GROUP BY rs.skill_id
        """
    ).fetchall():
        for lvl in range(int(req_lvl)):
            required_steps.add((sid, lvl))
    for pr_id, min_lvl in conn.execute(
        "SELECT prereq_skill_id, MAX(min_prereq_level) FROM skill_prerequisites GROUP BY prereq_skill_id"
    ).fetchall():
        if pr_id in schedulable_skills:
            for lvl in range(int(min_lvl)):
                required_steps.add((pr_id, lvl))

    for sid, lvl in sorted(required_steps):
        tier_bounds = tiers_by_skill.get(sid, {}).get((lvl, lvl + 1))
        max_h = tier_bounds[2] if tier_bounds else math.inf
        matches = conn.execute(
            """
            SELECT resource_id, duration_hours
            FROM resources
            WHERE skill_id = ?
              AND verified = TRUE
              AND content_review_status IN ('reviewed', 'partial')
              AND level_from <= ?
              AND ? < level_to
              AND duration_hours > 0
              AND duration_hours <= ?
            """,
            [sid, lvl, lvl, max_h],
        ).fetchall()
        if not matches:
            g4_errors.append(f"No verified effort-compatible resource for step ({sid}, {lvl}->{lvl + 1}, max_hours={max_h})")
    report["gate_4_resource_coverage_attestation"] = {"passed": not g4_errors, "violations": g4_errors}

    # Gate 5: Anti-Boilerplate Interview Gate (Deep JSON Inspection)
    g5_errors: list[str] = []
    bad_deep_json = conn.execute(
        """
        SELECT question_id
        FROM interview_questions
        WHERE length(trim(question_text)) = 0
           OR length(trim(context_scenario)) = 0
           OR length(trim(reference_answer)) = 0
           OR coalesce(length(trim(json_extract_string(evaluation_rubric, '$.level_1_criteria'))), 0) = 0
           OR coalesce(length(trim(json_extract_string(evaluation_rubric, '$.level_2_criteria'))), 0) = 0
           OR coalesce(length(trim(json_extract_string(evaluation_rubric, '$.level_3_criteria'))), 0) = 0
           OR coalesce(json_array_length(good_answer_points), 0) < 1
           OR coalesce(json_array_length(red_flags), 0) < 1
           OR coalesce(json_array_length(follow_ups), 0) < 1
        """
    ).fetchall()
    if bad_deep_json:
        g5_errors.append(f"Questions failing deep rubric/scenario/follow_up inspection: {[r[0] for r in bad_deep_json]}")

    mismatched_role_skills = conn.execute(
        """
        SELECT q.question_id, q.role_id, q.skill_id
        FROM interview_questions q
        LEFT JOIN role_skills rs ON q.role_id = rs.role_id AND q.skill_id = rs.skill_id
        WHERE rs.skill_id IS NULL
        """
    ).fetchall()
    if mismatched_role_skills:
        g5_errors.append(f"Questions whose skill_id does not belong to role_id: {mismatched_role_skills}")

    rf_skills: dict[str, set[str]] = defaultdict(set)
    ref_counts: Counter[str] = Counter()
    for qid, sid, gap_json, rf_json, fu_json, ref_ans in conn.execute(
        """
        SELECT question_id, skill_id, good_answer_points, red_flags, follow_ups, reference_answer
        FROM interview_questions
        """
    ).fetchall():
        gaps = json.loads(gap_json) if isinstance(gap_json, str) else gap_json
        if not isinstance(gaps, list) or not gaps or any(not str(x).strip() for x in gaps):
            g5_errors.append(f"Empty item in good_answer_points for {qid}")
        follow_ups = json.loads(fu_json) if isinstance(fu_json, str) else fu_json
        if not isinstance(follow_ups, list) or not follow_ups or any(not str(x).strip() for x in follow_ups):
            g5_errors.append(f"Empty item in follow_ups for {qid}")
        rfs = json.loads(rf_json) if isinstance(rf_json, str) else rf_json
        if not isinstance(rfs, list) or not rfs:
            g5_errors.append(f"Empty red_flags list in {qid}")
            rfs = []
        for flag in rfs:
            norm_flag = normalize_skill_name(str(flag))
            if not norm_flag:
                g5_errors.append(f"Empty red_flag entry in {qid}")
            else:
                rf_skills[norm_flag].add(sid)
        ref_counts[normalize_skill_name(ref_ans)] += 1
    for norm_flag, skills_hit in rf_skills.items():
        if len(skills_hit) > 2:
            g5_errors.append(f"Boilerplate red_flag repeated across {len(skills_hit)} skills: {norm_flag!r}")
    for ref_text, cnt in ref_counts.items():
        if cnt > 1:
            g5_errors.append(f"Duplicated reference_answer ({cnt}x): {ref_text[:60]!r}")
    for role_id, q_cnt in conn.execute(
        "SELECT r.role_id, COUNT(q.question_id) FROM roles r LEFT JOIN interview_questions q ON r.role_id = q.role_id GROUP BY r.role_id"
    ).fetchall():
        if q_cnt < 8:
            g5_errors.append(f"Role {role_id} has only {q_cnt} interview questions (expected >= 8)")
    report["gate_5_interview_anti_boilerplate"] = {"passed": not g5_errors, "violations": g5_errors}

    # Gate 6: Embedding Integrity & Model Consistency
    g6_errors = _check_embeddings(conn)
    bad_models = conn.execute(
        "SELECT skill_id, embedding_model FROM skills WHERE embedding_model <> ?",
        [embedding_model],
    ).fetchall()
    if bad_models:
        g6_errors.append(f"Skills with mismatched embedding_model (expected {embedding_model}): {bad_models}")
    report["gate_6_embedding_integrity"] = {"passed": not g6_errors, "violations": g6_errors}

    # Gate 7: Lineage Gate (only mark PASSED if Gates 1-6 are clean)
    g7_errors: list[str] = []
    prior_ok = all(res["passed"] for res in report.values())
    if not prior_ok:
        g7_errors.append("Skipped PASSED metadata write because prior quality gates failed")
    else:
        role_count = conn.execute("SELECT COUNT(*) FROM roles").fetchone()[0]
        skill_count = conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0]
        resource_count = conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
        question_count = conn.execute("SELECT COUNT(*) FROM interview_questions").fetchone()[0]
        built_at = datetime.now(UTC).replace(tzinfo=None)
        build_id = f"kb_{built_at:%Y%m%dT%H%M%SZ}_{manifest_hash[:8]}"
        conn.execute(
            """
            INSERT INTO pipeline_metadata (
                build_id, git_sha, source_manifest_hash, embedding_model,
                built_at, role_count, skill_count, resource_count, question_count, gate_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PASSED')
            """,
            [
                build_id,
                git_sha,
                manifest_hash,
                embedding_model,
                built_at,
                role_count,
                skill_count,
                resource_count,
                question_count,
            ],
        )
        meta = conn.execute(
            "SELECT role_count, skill_count, resource_count, question_count, gate_status FROM pipeline_metadata WHERE build_id = ?",
            [build_id],
        ).fetchone()
        if meta != (role_count, skill_count, resource_count, question_count, "PASSED"):
            g7_errors.append(f"Lineage metadata mismatch: {meta}")
    report["gate_7_lineage"] = {"passed": not g7_errors, "violations": g7_errors}

    return report


def _insert_bundle(conn: duckdb.DuckDBPyConnection, bundle: dict[str, Any]) -> None:
    conn.executemany(
        "INSERT INTO clusters VALUES (?, ?, ?, ?, ?)",
        [
            (c["cluster_id"], c["name"], c["name_vi"], c["description_vi"], c["riasec_vector"])
            for c in bundle["clusters"]
        ],
    )
    conn.executemany(
        "INSERT INTO roles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                r["role_id"],
                r["cluster_id"],
                r["name"],
                r["name_vi"],
                r["difficulty"],
                r["learning_time_months"],
                r["riasec_vector"],
                r["role_embedding"],
                r["summary_vi"],
                r["provenance_json"],
            )
            for r in bundle["roles"]
        ],
    )
    conn.executemany(
        "INSERT INTO skills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                s["skill_id"],
                s["canonical_name"],
                s["display_name_vi"],
                s["skill_type"],
                s["domain_tag"],
                s["is_schedulable_in_tech_dag"],
                s["description_vi"],
                s["embedding"],
                s["embedding_model"],
            )
            for s in bundle["skills"]
        ],
    )
    conn.executemany(
        "INSERT INTO skill_aliases VALUES (?, ?, ?, ?, ?)",
        [
            (a["alias_norm"], a["skill_id"], a["alias_raw"], a["source"], a["is_ambiguous"])
            for a in bundle["skill_aliases"]
        ],
    )
    conn.executemany(
        "INSERT INTO skill_prerequisites VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                p["skill_id"],
                p["target_step_level"],
                p["prereq_skill_id"],
                p["min_prereq_level"],
                p["relation_type"],
                p["scope_role_id"],
                p["scope_key"],
                p["rationale_vi"],
            )
            for p in bundle["skill_prerequisites"]
        ],
    )
    conn.executemany(
        "INSERT INTO role_skills VALUES (?, ?, ?, ?, ?)",
        [
            (rs["role_id"], rs["skill_id"], rs["required_level"], rs["weight"], rs["is_core"])
            for rs in bundle["role_skills"]
        ],
    )
    conn.executemany(
        "INSERT INTO skill_effort_tiers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                e["skill_id"],
                e["from_level"],
                e["to_level"],
                e["min_hours"],
                e["max_hours"],
                e["default_hours"],
                e["mini_project_template_vi"],
                e["checkpoint_criteria_json"],
            )
            for e in bundle["skill_effort_tiers"]
        ],
    )
    conn.executemany(
        "INSERT INTO resources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                r["resource_id"],
                r["skill_id"],
                r["title"],
                r["type"],
                r["provider"],
                r["url"],
                r["language"],
                r["cost"],
                r["level_from"],
                r["level_to"],
                r["duration_hours"],
                r["duration_basis"],
                r["content_review_status"],
                r["verified"],
                r["http_status"],
                r["last_checked"],
                r["quality_score"],
                r["provenance_json"],
            )
            for r in bundle["resources"]
        ],
    )
    conn.executemany(
        "INSERT INTO interview_questions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                q["question_id"],
                q["role_id"],
                q["skill_id"],
                q["q_type"],
                q["level"],
                q["weight"],
                q["time_minutes"],
                q["question_text"],
                q["context_scenario"],
                q["good_answer_points"],
                q["red_flags"],
                q["evaluation_rubric"],
                q["reference_answer"],
                q["follow_ups"],
                q["quality_status"],
                q["embedding"],
                q["provenance_json"],
            )
            for q in bundle["interview_questions"]
        ],
    )


def _cleanup_tmp(tmp_path: Path) -> None:
    for candidate in (tmp_path, Path(f"{tmp_path}.wal")):
        if candidate.exists():
            candidate.unlink()


def build_knowledge_db(
    *,
    root: Path = ROOT,
    output_path: Path = DEFAULT_OUTPUT,
    scope: Literal["slice3", "all"] = "slice3",
    cluster: str | None = None,
) -> dict[str, Any]:
    """Build knowledge.duckdb atomically via a temporary file after passing all 7 Quality Gates."""
    bundle = load_silver_bundle(root, scope=scope, cluster=cluster)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f"{output_path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    _cleanup_tmp(tmp_path)

    conn = duckdb.connect(str(tmp_path))
    try:
        conn.execute(DUCKDB_DDL)
        _insert_bundle(conn, bundle)
        gate_report = run_quality_gates(
            conn,
            manifest_hash=bundle["manifest_hash"],
            git_sha=bundle["git_sha"],
            embedding_model=EMBEDDING_MODEL,
        )
        if not all(g["passed"] for g in gate_report.values()):
            raise QualityGateError(gate_report)
        meta = conn.execute(
            "SELECT build_id, role_count, skill_count, resource_count, question_count FROM pipeline_metadata"
        ).fetchone()
    except Exception:
        conn.close()
        _cleanup_tmp(tmp_path)
        raise
    else:
        conn.close()

    os.replace(tmp_path, output_path)
    return {
        "output_path": str(output_path),
        "scope": scope,
        "cluster": cluster,
        "build_id": meta[0],
        "counts": {
            "clusters": len(bundle["clusters"]),
            "roles": meta[1],
            "skills": meta[2],
            "aliases": len(bundle["skill_aliases"]),
            "prerequisites": len(bundle["skill_prerequisites"]),
            "effort_tiers": len(bundle["skill_effort_tiers"]),
            "resources": meta[3],
            "questions": meta[4],
        },
        "gates": gate_report,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build storage/knowledge.duckdb and verify 7 Quality Gates.")
    parser.add_argument("--scope", choices=("slice3", "all"), default="all")
    parser.add_argument("--cluster", default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if (args.cluster is not None or args.scope != "all") and args.output is None:
        parser.error("Pass an explicit --output path when building a subset (--scope slice3 or --cluster).")
    output_path = args.output or DEFAULT_OUTPUT
    try:
        summary = build_knowledge_db(root=args.root, output_path=output_path, scope=args.scope, cluster=args.cluster)
    except QualityGateError as exc:
        print(json.dumps({"status": "FAILED", "gates": exc.report}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"status": "PASSED", **summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
