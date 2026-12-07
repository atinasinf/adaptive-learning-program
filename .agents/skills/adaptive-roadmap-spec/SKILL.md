---
name: adaptive-roadmap-spec
description: Design and verify the closed-loop Personalized Learning Roadmap Engine (intake, prerequisite DAG scheduler, milestones, checkpoints, and dynamic re-planning).
---

# Adaptive Roadmap Engine Standards

Never ship a flat sorted skill list or empty timed schedule:

1. **Personalization Inputs:**
   - Current skill levels (`0–3`), target role or parsed JD, weekly time budget (`hours_per_week`), target deadline/weeks, and priority mode (`job_ready_fast` vs `solid_foundation`).

2. **Scheduling Algorithm:**
   - Weighted topological sort on `skill_prerequisites` combined with JD/role gap priority (`weight * gap`).
   - Fit tasks into weekly milestones using `(from_level -> to_level)` effort hours without exceeding weekly capacity constraints.

3. **Actionable Milestone Contract:**
   - Every milestone must specify: target skill & level delta, 1–2 highest-fit resources, 1 concrete hands-on mini-project/deliverable, and 1 verification checkpoint (quiz or practice check).

4. **Closed-Loop Persistence & Re-plan:**
   - Store milestone states (`pending`, `in_progress`, `completed`, `needs_review`) in `storage/learner_state.sqlite`.
   - Completing a checkpoint, updating a skill level, or failing an interview skill triggers deterministic re-planning of remaining weeks while preserving completed history.
