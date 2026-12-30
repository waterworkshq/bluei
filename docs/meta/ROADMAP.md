<!-- CATEGORY: meta -->

# Roadmap — bluei

What's been built, and what's next.

---

## Delivered

| Ship | Story |
|------|-------|
| v0.1.0-alpha.1 | Initial pre-release: deterministic fix cascade, pattern learning, review lifecycle, onboarding, 8 language plugins |
| v0.1.0-beta.1 | Post-alpha hardening: Tier 1 architecture cleanup, god-module decompositions, H5 review→app decoupling, merge-cycle audit closure, JSONL/state reconciliation, E2E test suite |
| v0.2.0-alpha.1 | "Evidence": Flywheel Ledger (deterministic-vs-LLM resolution metrics, cascade-stage counts, honest three-way HIT/MISS/FAILURE replay outcomes, standalone-Pattern-replay $ savings) + Pattern Court Lite (`last_failed_at`/`excluded_paths` envelopes with lookup-layer enforcement, enriched `patterns show`/`list`, `exclude`/`unexclude` producer). Rendered across the `clean` summary, `report` (markdown + HTML), and dashboard. Observability only — no fix-behavior changes. |
| v0.2.0-alpha.2 | "Safe Learning": Governance substrate (Operator Control Plane with event-sourced ApprovalRecord trail, per-class policy-driven promotion gate, tri-state safe-mode), Golden Validation Bundles (container + storage + ruff-b904 fixture), Dry Replay (non-mutating evidence collection for matched-but-not-selected Patterns), SPRT demotion (two-sided Wald's Sequential Probability Ratio Test), `bluei learn` CLI namespace. 10 ADRs (0006–0016), 6245 tests. Ships inert — evidence population deferred to alpha.3 self-seeding. |
| v0.2.0-alpha.3 | "Evidence Foundation": Provenance-aware mining infrastructure (`open_pattern_store` factory, `register_asset` producer interface, provenance-by-storage-locus), envelope field completion (`imports_touched`/`validation_commands_passed`/`rule_family`), authoritative guidelines as prompt-context (ADR-0017), SPRT per-family calibration harness with hand-picked fallback. Synthesize-then-validate Seed Library pipeline (ADR-0018): LLM generates canonical rules, linter validates as oracle. 38 validated bundles shipped (30 Python + 7 JS + 1 original). 6295 tests. |
| v0.2.0-alpha.4 | "Deterministic Assets": Structural Replay (ADR-0019 — AST-aware Pattern application on literal miss with two-stage confidence gate), Recipe Foundry (ADR-0020 — build-time LLM-authoring pipeline with 37 canonical seeded-Recipes produced via first Foundry run), Rule Hatchery detection extraction (ADR-0021 — regex-based detection replacing the rule-name stub + rule-owned FP measurement). 38 seeded Patterns populated across 12 rule families. `bluei learn` governance decision verbs (ADR-0015 revised). eslint autofix wildcard. 4 ADRs (0019-0021 + 0007/0015 refined). 6401 tests. |
| v0.2.0-alpha.5 | "Repo Native": Taste Atlas (Repo Taste Profile — framework-matched prompt-context seed library mirroring Authoritative Guidelines, ADR-0017; injected as prompt §6f + surfaced in reports; NOT governed), Campaign Lab (Learning Objective + evidence routing via injected consumer — campaigns advance native lifecycle + write evidence stores only, ZERO governance ApprovalRecord writes; decoupled from app via callback injection), Plugin-skeleton generator (build-time `bluei/tools/graduator/` → self-contained `DiscoveryPlugin` packs; 1 curated worked example `plugins/graduated-eslint/`), AST STRUCTURAL detection (ADR-0021 fulfillment — `extract_detection_ast` + `scan_shadow_rules` STRUCTURAL branch, Python-only, exact hash + fuzzy fallback). Zero new ADRs (integration release). 6463 tests. |
| v0.2.0-alpha.6 | "Economics": Model Governor (ADR-0022 — tier-selection function at the LLM call site; emits tier-0/1/2/escalate based on rule-family deterministic coverage; ships inert with identity default returning tier-2; selection_fn injected via RunContext so beta.1's swap is a config flip; no hardcoded model ids — discovery-based resolution), Benchmark Harness (internal dev tool `bluei/tools/benchmark/` + `bluei/engine/corpus_manifest.py` — replays the 130-entry synthetic corpus through the cascade-simulation proxy + Governor; per-family coverage gap analysis + Flywheel Score via mocked rates; `bluei benchmark` CLI; static analysis only), user-facing "$ avoided" statistic (`routing_savings_usd` additive key in flywheel_ledger + aggregate render). 1 new ADR (0022). 4 new CONTEXT terms. 6552 tests. Ships inert — no live downgrades until beta.1. |
| v0.2.0-beta.1 | "Stabilization (Act-on-Recommendation)": Governor flips from record-only to act-on-recommendation — `selection_fn` default `identity_selection` → `select_tier` (real tier recommendations); recommended tier resolved to a concrete model via a new `engine/model_discovery.py` (`BackendModelDiscovery`, operator-config-validated against the claude/opencode CLI; no shipped defaults) and injected into the command template at the call site via shared `resolve_governed_model` helper. Behavior change gated on operator `model_tiers.yaml` presence — under C2 (no operators) invocation is byte-identical to alpha.6. Batch path (`_apply_single_fix`) wired symmetrically (T1.2 deferral); cycle-start constructs discovery. `apply_claude_fix` unchanged. CR-3/4/5 test-quality hardening. ADR-0022 amended (2 amendments); 1 new CONTEXT term (Model Discovery). 6617 tests. C1 holds — real-repo measurement at rc.1. |
| v0.2.0-beta.2 | "Review-and-Fix (Sprint 1: Pattern Heart)": first code-review-and-fix sprint of the beta lifecycle. Pre-committed fixes — cost ledger honors discovered model pricing (`rates_source` key, explicit precedence with MODEL_RATES fallback); batch Governor guard delegated to the shared helper; model ids brace-escaped at injection; structural scan recursion safety (RecursionError caught at all eight parse sites, walker depth-capped at 128 with 3-site parity pinned); campaign evidence single-load. Sprint review: two fresh-context deep reviews of the pattern heart (ledger/cascade/pattern court + detection/structural); 9 HIGH claims, 8 verified (one split into an in-release fix plus a deferred design half; 1 rejected), 3 fixed in-release — retire_stale_rules timezone-naive crash, structurally-open emergent promotion gate (now requires shadow findings), tautological dry-replay safe-mode test replaced. Deferred-with-rationale: SPRT family threading, dry-replay structural application, binding-gate tautology, negatives population, standalone-path governance+outcomes (→ beta.3). Beta sprint slicing recorded (beta.3 = D5+D2 "B1 Neighborhood", beta.4 = D3, beta.5 = D6+D7). 6638 tests. Zero ADRs. C1 holds. |
| v0.2.0-beta.3 | "Review-and-Fix (Sprint 2: B1 Neighborhood)": governor/discovery/cost + governance/learn hardening. Sprint-1 deferred fixes landed — SPRT per-family calibration wired with an invalid-entry guard; dry replay mirrors the live application ladder (evidence stream was structurally empty for the seeded population); mainline replay honors governance + records honest three-way outcomes exactly once across mainline and cascade; paused freezes evidence; batch fixes record model spend; write-producing promotions gate-closed by default; the paused kill switch holds both promotion gates (previously failed open); vacuous binding gate removed (ADR-0019 amended). Sprint reviews: 2 CRITICAL + 6 HIGH, all verified, all fixed or deferred with rationale. 6676 tests. |
| v0.2.0-beta.4 | "Review-and-Fix (Sprint 3: Seed Factory)": seeds/foundry/hatchery/benchmark hardening. Deferred fixes — demote maps to paused; torn governance trail lines counted and warned (valid records still applied); model discovery fails soft on malformed catalog entries, probes the backend once per cycle, and says "tier routing inert" loudly once. Review fixes (6 HIGH verified: 3 fixed, 3 deferred) — recipe ids validated at the schema gate before any filesystem use (LLM path-escape closed); the foundry's authoring-template gate implemented (disabled-when-unconfigured, hardcoded invocation removed); seed regeneration two-pass (validate all before wiping anything; non-zero exit on failure or zero writes). 6749 tests. Zero ADRs. C1 holds. |
| v0.2.0-beta.5 | "Review-and-Fix (Sprint 4: Surfaces)": campaigns/review/reports + core plumbing/CLI hardening — the FINAL domain slice; every domain of the 0.2.0 arc now deep-reviewed. Review fixes (2 CRITICAL + 9 HIGH verified; 5 fixed): live PR creation no longer crashes on repository configs (reproduced by execution); runtime safety gates live (context never carried a safety config — every gate defaulted permissive); dry runs no longer push real batch branches; average cost per run is per-cycle (was cumulative ÷ per-cycle, unbounded); merge-finalizes preserve populated flywheel ledgers (+ first direct producer tests). Deferred: campaign learning-objective routing production-unreachable (product decision for the dogfooding gate), dependency-ordered planner silent arbitrary order, review-feedback loop driven only by a test stub, promotion min-repos gate per-worktree identity, gate-closed pattern→recipe dead end. 6819 tests. Zero ADRs. C1 holds. |
| v0.2.0-beta.6 | "Verified Repair": the architectural audit's repair programme plus the first-run boundary work merged since beta.5 — 101 commits, PRs #8–#18. A repair is accepted only when its configured checks actually ran (availability recorded; empty, unavailable or all-failing checks block), the detector confirms closure, the candidate bytes are unchanged and a durable artifact exists (a retained verified patch or a created PR); every enabled lane — solo, batch, cascade, structural, campaign, review — must meet that boundary and the weaker ones refuse explicitly; positive learning waits for final acceptance; care aliases enforce identically and publication gates fail closed. The ordinary public loop finishes useful work: canonical Ruff identity across producers, fresh-discovery confirmation, admission-only issue caps, retained patches with the source issue open, and honest current-run failure reporting. Ships `fix-preview` (one safe F401 patch/report, source unchanged), trustworthy scan reporting (incomplete scans cannot claim clean health), bounded and explicitly selected Python repair, a Python lock re-entry detector, a built-in B904 repair for `except … as alias:` handlers (2/9 → 9/9 verified on a local synthetic corpus, not shipped), and opt-in governed reuse of an accepted B904 repair as an exactly approved recipe (Foundry qualifies the authored artifact; fleet evidence across distinct registered repositories gates promotion; `learn approve` stages, only `learn resume` activates; an independent local benchmark tied, so reuse stays opt-in and B904-only). Public `run` honors `--deterministic-only` and `--baseline-checks`; campaign checks sit inside the rollback boundary and publish only after phase acceptance. 7705 tests. Zero ADRs. C1 holds — no live runs. |

> Full release notes live in [`CHANGELOG.md`](../../CHANGELOG.md).

---

## Upcoming

### Controlled first-run readiness

The user selected **patch and report** as the next boundary after completing the domain-review ladder. `fix-preview` merged (PR #8) and ships in v0.2.0-beta.6: one safe Ruff F401 fix in an isolated local copy, retained patch/report, unchanged source checkout, no model/publishing/learning machinery. Proof is limited to temporary fixtures and disposable copies of owned code; it does not authorize an owned-repository run or establish overall beta readiness. The audit repair programme that followed (also beta.6) made repair acceptance, the ordinary repair loop and the other execution lanes satisfy one acceptance contract. **After beta.6:** `bluei patches <project> {list,apply,discard}` closes the retained-patch loop (unreleased) — apply re-verifies the exact bytes against the registered checkout and reruns the acceptance gate before a local commit; discard keeps bytes and evidence; a verified apply frees a capped-queue slot. Recipe execution through the Foundry, automatic learning, campaigns, and live model routing remain bounded or opt-in.

Each minor release should tell one coherent story. The `0.2.0` line is the deterministic flywheel era: each release increments the alpha counter through the flywheel build-out, aiming for `0.2.0-beta` → `0.2.0-rc` → `0.2.0` stable once the arc is feature-complete and proven on real repos. Release boundaries are risk-management decisions: substrate, evidence population, structural replay, repo taste, and model routing should not all ship in one batch.

> **Arc restructured 2026-06-27** (alpha.2 grilling). Original plan had alpha.3="Deterministic Assets" absorbing alpha.2 deferrals directly. Two corrections: (1) inserting alpha.3 "Evidence Foundation" between substrate and exploitation prevents scope snowball; (2) the system will not run on any live or simulated repo before 0.2.0 stable, so evidence must be self-seeded from open-source vetted data, not grown from production fixes. Original alpha.3→alpha.4, alpha.4→alpha.5, alpha.5→alpha.6.

### Carried forward from v0.2.0-alpha.1

v0.2.0-alpha.1 "Evidence" has shipped (see Delivered above). These items were scoped out of that release and are inherited by later releases (mostly alpha.2):

| Deferred item | Target | Why deferred |
|---------------|--------|--------------|
| Shadow (Dry) Replay | alpha.2 "Safe Learning" | The safe-learning instrument itself; needs non-mutating replay path + would-have-applied store + duplicate-validation handling. alpha.1 only observes; alpha.2 acts. |
| Demotion / promotion triggers | alpha.2 "Safe Learning" | Acts on FAILURE evidence alpha.1 begins collecting. Auto-confidence changes are a behavior change, excluded from the "observability first" release. |
| Envelope fields: `imports_touched`, `validation_commands_passed`, negative-example/blocked-contexts store, `rule_family` taxonomy | alpha.2 | Each needs new capture infra (imports visitors currently *discard* module names; `_tier_validate` returns only bool+message; no rule taxonomy exists). alpha.1 ships only the cheaply-derivable fields. |
| `bluei savings <repo>` standalone CLI | post-alpha.1 (patch or later) | Redundant with the enriched `clean` summary + `report` section + dashboard card, which fully satisfy seed-01 acceptance. Cumulative ledger JSONL makes a read-only CLI trivial to add once operators ask for it. |
| Cascade-internal Pattern/composite savings instrumentation (thread `cost_tracker` into `CascadeContext`) | alpha.2 | Broader plumbing change excluded from additive-only alpha.1; revives deferred `bluei savings` completeness and makes cascade-internal Pattern/composite wins contribute real $ instead of counts-only. Captured in ADR-0003 (option C). |
| `run_id` correlation key on ledger/cost sinks | when cumulative/cross-cycle Ledger features begin (alpha.2 / `bluei savings`) | alpha.1's per-cycle block reads an in-memory accumulator (ADR-0005), so no `run_id` is needed; `cascade_resolutions.jsonl` + `cost_log.jsonl` rows omit it. The first cumulative/cross-cycle view (per-cycle savings CLI, cross-cycle trends, shadow-replay history) requires `run_id` generated in the engine CLI and stamped on both sinks, then read-time join. Add before starting any such feature. |

---

### Deferred from v0.2.0-alpha.5 (DELIVERED)

alpha.5 shipped (see Delivered above). Items scoped out during grilling (Phase 4 arc review). Each has a target release/patch and is recorded in the cited seed doc so the next release's Phase 0 picks it up.

| Deferred item | Target | Why deferred | Recorded in |
|---------------|--------|--------------|-------------|
| Taste injection into the 4 specialized prompts (`prompts.py:304-341` take zero context channels today) | **patch** (whenever prompts touched) | Focused refactor; no consuming feature. Also benefits Authoritative Guidelines / patterns / history. Must not be orphaned. | seed 07 |
| TS/JS AST STRUCTURAL detection + TS structural hasher | **future-cross-cutting** (post-alpha.6) | alpha.5 STRUCTURAL is Python-only (mature AST hasher); TS has none. TS hasher is standalone work; not a fit for alpha.6 "Economics." Regex (ADR-0021) covers TS meanwhile. | seed 05; ROADMAP Future Cross-Cutting Seeds |
| Governed Repo Taste Profile (5th governed asset class) | **post-stable** | Trigger: repo-observed taste exists (live runs). alpha.5 taste is prompt-context (influences, doesn't auto-apply). | seed 07; seed 14 |
| Campaign Lab as a governance ApprovalRecord producer | **post-stable** (conditional) | Only if a campaign must *decide* governance. alpha.5 campaigns are evidence sources (native lifecycle only), never governance decision-makers. | seed 09; seed 14 |
| Campaign auto-feed *real* Pattern Court promotion under live runs | **post-stable** | Routing wiring lands alpha.5 (synthetic-proven); real firing needs live campaigns. | seed 09 |
| Shadow-evidence-driven cluster→candidate automation | **post-stable** | Originally targeted alpha.5 (seed 05) but outside the 4-feature scope; needs live shadow evidence. | seed 05; seed 09 |
| "Rank Findings by deterministic potential" + batch-size auto-tuning | **post-stable** | Need live run telemetry. alpha.5 routes by declared objective but does not rank or auto-tune. | seed 09 |
| Live-graduated plugin rule governance | **post-stable** | alpha.5 ships only pre-vetted build-time plugins (seed-library pattern); live graduation governance is post-stable. | seed 05; seed 14 |
| CR-1 — STRUCTURAL subtree-walk recursion guard | **✅ landed in beta.2** (cap = 128, ≥ the tokenizer's ~100-level indentation max, so a no-op on all parseable input; RecursionError additionally caught at all scan parse sites) | Was: bounded only by a 200-subtree count cap, not depth. Landed as part of beta.2's scan recursion safety; the three walker copies are pinned behaviorally by test. | `bluei/app/emergent_rules.py` + `plugins/graduated-eslint/plugin.py` + `bluei/tools/graduator/templates.py` |
| CR-2 — campaign_evidence double load | **✅ landed in beta.2** | Was: `store.load()` called twice back-to-back per pass; now loads once. (Concurrent-writer safety noted as needing store-level locking — no concurrent writers under the current lifecycle.) | `bluei/app/campaign_evidence.py` |

---

### Deferred from v0.2.0-alpha.6 (DELIVERED)

alpha.6 shipped (see Delivered above). Items scoped out during grilling (Phase 2) + execution. The beta.1 constraint interrogation (Phase 1, 2026-07-05) confirmed C1 ("no live runs before stable") still holds for beta.1 — so items needing live data re-defer to rc.1 (the first live-runs release), while the flip, real discovery, and batch-path wiring land in beta.1 (proven via synthetic/mocked-subprocess tests, not live invocation).

| Deferred item | Target | Why deferred | Recorded in |
|---------------|--------|--------------|-------------|
| Act-on-recommendation (live default flip identity → select_tier) | **beta.1** | C3 operator-blind; a behavior change on a system with no operators. alpha.6 parameterizes the call site so the flip is a config change. | ADR-0022; PRD AC-P1-5 |
| Real model discovery (non-mocked tier→model resolution) | **beta.1** | Needs invocation; alpha.6 ships `MockModelDiscovery` only. | ADR-0022 |
| Validation-stability measurement in Benchmark | **rc.1** (re-deferred from beta.1) | Needs real model invocation to compare tier-0 vs tier-2 validation outcomes; C1 excludes live invocation until rc.1. | PRD AC-P2 risks; ADR-0022 |
| Validation-failure-history routing signal | **rc.1** (re-deferred from beta.1) | C1 — no committed per-family aggregation; needs live data, which rc.1's real-repo runs produce. | PRD Q4; ADR-0022 |
| File-criticality routing signal | **rc.1** (re-deferred from beta.1) | C1 — needs live repo context, which rc.1's real-repo runs provide. | PRD Q4; ADR-0022 |
| Real API token metering | **post-stable** | C2 — estimates kept; benchmark is relative. | ADR-0022 |
| T1.2 batch-path Governor wiring | **patch** | `batch_execution._apply_single_fix` calls `apply_claude_fix` but receives no cycle context (`ctx`) — so `selection_fn` + `governor_ledger_path` aren't accessible. Rather than force-fit a ctx parameter through the batch call chain, the pr-cycle path was wired alone. Fix when batch mode is prioritized: thread an optional `selection_fn` + ledger path through `apply_batch_fixes` → `_apply_single_fix`. | `bluei/engine/batch_execution.py:_apply_single_fix` |
| CR-3 — F3 proxy two-peer mutual-coverage test | **patch** | `tests/test_benchmark.py:test_f3_proxy_excludes_self_for_patterns` docstring claims it covers "a family with TWO patterns: both cascade_matched=True" but the body only asserts the single-pattern self-exclusion half (`deterministic_resolved == 0`). The mutual-coverage case (two patterns → both `cascade_matched` → `det == 2`) is the load-bearing correctness claim of the `- 1` self-exclusion and has no direct assertion. Fix: add a two-pattern manifest variant asserting `gap.deterministic_resolved == 2`. | `tests/test_benchmark.py` (~line 250) |
| CR-4 — governor_ledger_path=None no-op guard test | **patch** | The pr_cycle recording guard (`if ctx.governor_ledger_path is not None and ctx.selection_fn is not None:`) is the mechanism keeping the Governor inert when unconfigured. Every wiring test passes a real `ledger_path`, so no test exercises the guard's skip branch. Fix: add a test constructing `RunContext(governor_ledger_path=None)`, running the recording flow, asserting no file is created + no exception. | `bluei/engine/commands/pr_cycle.py:880-883`; `tests/test_governor_wiring.py` |
| CR-5 — cascade-resolved→no-Governor-row test | **patch** | The Governor recording block lives inside the `else` (LLM-fallback) branch of `_process_one_issue`, so cascade-resolved findings correctly get no recommendation row. No test pins this — wiring tests call recording directly, bypassing the branch structure. A regression moving recording above the `if/else` (recording for every finding including cascade wins) would go undetected. Fix: add an integration-style test asserting cascade-resolved → 0 ledger rows, LLM-routed → 1 row. | `bluei/engine/commands/pr_cycle.py:831` (the `else:` branch) |

---

### Deferred from v0.2.0-beta.1 (DELIVERED)

beta.1 shipped (see Delivered above). The beta phase is a long experimentation lifecycle; these items are tracked for future beta releases or rc. **Live-data-dependent items wait for rc** (gated on accepted live-repo dispatch — a long way off); **synthetic-provable + code-quality items are candidates for future betas** (beta.2+).

| Deferred item | Target | Why deferred | Recorded in |
|---------------|--------|--------------|-------------|
| **Cost-ledger ignores discovered pricing (M1)** | **✅ landed in beta.2** | Fixed: `rates` override with explicit precedence + `rates_source` key | Phase 8 review; beta.2 CHANGELOG |
| **`model_id` format-string sensitivity (m2)** | **✅ landed in beta.2** | Fixed via brace-escaping at injection (the "must touch apply_claude_fix" premise was disproved) | Phase 8 review; beta.2 CHANGELOG |
| **Batch-path guard asymmetry (m3)** | **✅ landed in beta.2** | Local guard dropped; helper owns the no-op | Phase 8 review; beta.2 CHANGELOG |
| **Developer-doc audit beyond ARCHITECTURE.md** | **✅ landed in beta.2** | HEALTH_METHODOLOGY cost-log shape + CONFIG_REFERENCE calibration wiring note updated; CLI_REFERENCE verified current | beta.2 doc sweep |
| opencode discovery stub | **beta.N** (when prioritized) | `_list_backend_models("opencode")` returns `{}` (no standard listing command today); `cli.py` loads only the `claude` tier_config. opencode downgrades are identity even with operator config. | Phase 5 research thread; `model_discovery.py` docstring |
| Validation-stability measurement in Benchmark | **beta** (live-repo experimentation) | Needs real model invocation to compare tier-0 vs tier-2 outcomes; lands when beta's experimentation reaches live-repo dispatch. | PRD AC-P2 risks; ADR-0022 |
| Validation-failure-history routing signal | **beta** (live-repo experimentation) | Needs live per-family aggregation data; lands when beta experimentation runs on a live repo. | PRD Q4; ADR-0022 |
| File-criticality routing signal | **beta** (live-repo experimentation) | Needs live repo context; lands when beta experimentation runs on a live repo. | PRD Q4; ADR-0022 |
| Real API token metering | **beta** (when prioritized) | Estimates kept; benchmark is relative. | PRD C2 |
| Standalone `bluei savings` CLI | **beta** (whenever) | alpha.1 deferral; redundant with report/dashboard surface. | alpha.1 deferral |

> **Scoping rule (2026-07-05):** everything fixing, scoping, and feature-related lands in **beta**. rc has **no defined scope** — it is not a planned release with contents; it is a future maturity gate that will be scoped only when beta is mature enough to consider. Do not assign items to rc.

### Deferred from v0.2.0-beta.6 (DELIVERED)

Acceptance, the ordinary loop and governed B904 reuse are qualified on synthetic fixtures with real detectors and inert transports — not on a live repository, and not as broad autonomous efficacy. The items below are the verified open limits recorded at the release cut.

| Deferred item | Target | Why deferred |
|---------------|--------|--------------|
| Retained local patches have no apply/discard workflow; a capped queue processes existing work but stays at cap until patches are applied by hand | **implemented after beta.6 (unreleased)** | `bluei patches <project> {list,apply,discard}`: apply re-verifies the exact bytes (digest, base, configured checks, `git apply --check`) against the registered checkout under the run locks and a checkpoint, reruns the acceptance gate, commits the applied files locally, marks the issues resolved (commenting and closing the source issue when live actions are on); discard drops the pointer and keeps bytes and evidence; dry-run by default, no `--force`; legacy patches without provenance fail closed. Campaign patches and the structural queue keep their own lifecycles |
| The validator cache directory's last-resort fallback (`_validator_cache_dir`, `for … else` → plain `mkdtemp`) is unchecked and lands inside the worktree when `TMPDIR` points there and the other candidates fail | **implemented after beta.6 (unreleased)** | Guarded: the last-resort directory is checked against the worktree and removed if inside; checks fail closed as unavailable (`validator-cache-unavailable`), so a repair cannot qualify with caches redirected into the worktree (found by review on the beta.6 release notes) |
| Governed reuse is Ruff B904 only and opt-in; the independent benchmark tied against the built-in recipe (2/9 vs 2/9) after a targeted challenge had shown a narrow benefit | **owner decision** | Broaden or shelve: fix shared baseline gaps first; a targeted win establishes a useful case, not how often it occurs |
| Benefit measurement is a pilot only — misses, rework, false successes, and usage vs. estimates vs. billing are unmeasured | **beta.7+** | First funnel implemented (unreleased): cumulative primary-path counts (discovered → admitted → attempted → verified → applied → resolved), side stages (published = reached a PR, discarded, needs_human), primary-path ratios, per-rule counts and source presence; live-PR repairs counted as verified/applied. Estimates-vs-actual, misses, rework and false successes remain unmeasured. Needs a broader, independently selected corpus and the full outcome funnel joined to cost/benefit estimates (discovery → eligible → attempted → qualified → accepted → independently verified) |
| Crash recovery across campaign state, retained patches and evidence is unqualified (a failed authoritative write is covered; multi-artifact recovery is not) | **startup reconciliation implemented (unreleased); multi-artifact atomic writes still not transactional** | `reconcile_campaign` (`bluei/campaigns/recovery.py`) runs on `campaign status`, `resume`, and `run`: reports orphan patches under `patches/` (never deleted/moved), counts and warns on torn/invalid `events.jsonl` lines (never rewritten), and detects missing `finding.fixed`/`phase.completed` events, appending a deduplicated `recovery.identified` event. `resume`/`run` refuse with exit code `2` on hard inconsistencies. Multi-artifact writes across patches, `campaign.json`, `events.jsonl`, and external evidence stores remain non-transactional |
| The emergent-rule activation gate consumed negative evidence only through `_negative_corpus_rate` (text and regex patterns), so a structural rule — whose negatives were measured separately by `_measure_structural_fps` at statement-subtree granularity — could never satisfy the gate and auto-activate; `promote_rule` requires negative evidence only on the plugin-writing path. Text and regex negatives are measured, and absent negatives no longer count as a zero false-positive rate | **implemented (unreleased)** | `_negative_corpus_rate` now measures STRUCTURAL negatives through `_measure_structural_fps`; empty negatives stay `None` and malformed Python negatives fail closed to `None`, so the gate stays unsatisfied. Text/regex measurement is unchanged; plugin-less promotion still does not require negatives |
| The legacy `promote_pattern_to_recipe` / `resume_pending_promotion` writers are no longer reachable from the run or the CLI, but remain in the shared library with gate-open write capability, and the developer/reference docs still describe them as live | **patch** | Remove them or mark them inert; update `FIX_PIPELINE.md`, `CONFIG_REFERENCE.md` and the config template |
| `PROMOTION_RECENT_WINDOW` is declared but never consulted | **patch** | Either wire the recent window into the promotion gate or remove the constant |
| Failed-retry spacing and per-run attempt budgets were never repaired | **beta.7+** | Pre-existing ceilings, outside the acceptance boundary |
| Live-repository dispatch (the rc gate) | **owner decision** | Nothing has run on a real repository; rc requires dispatch against a live production repo and acceptance |

### Deferred from v0.2.0-beta.5 (DELIVERED)

Review coverage is complete, not beta readiness: unresolved safety, governance, and production-wiring findings remain. Live-repository experimentation still requires an explicit product decision; no live run is authorized by completing this ladder.

| Deferred item | Target | Why deferred |
|---------------|--------|--------------|
| Campaign learning-objective routing is production-unreachable (CLI never passes an objective; injected consumer is dead wiring; learning report never persisted) | **dogfooding gate** (product decision) | Feature-surface choice (objective flag? report persistence?) — nothing can reach it before live campaigns exist |
| dependency_ordered planner silently yields arbitrary order (repo slug → empty import graph → documented fallback never fires) | **beta.6+** | Needs the campaigns→app import-graph decoupling decision (long-tracked) + honest fallback semantics |
| Review-feedback confidence loop driven only by a test-oriented stub (live GitHub feedback never reaches the adjuster) | **beta.6+** (design) | Pre-arc wiring; needs a real feedback ingestion path decision |
| Campaign evidence failures swallowed at two layers (successful completion with empty evidence) | **beta.6+** | Surface/UX design for failure signaling |
| Promotion min-repos gate satisfiable by five worktrees of one repo (repo_id = worktree stem); success-rate gate unreachable | **beta.6+** (design) | "What is a distinct repo for promotion" is an identity-semantics decision |
| Gate-closed pattern→recipe promotion dead end (pending records lack what resume needs) | **beta.6+** | Same class as the foundry trail fix; shared-library path |
| Sprint minors (composite patterns written to ephemeral worktrees; recovery cleanup from non-repo dir; conflict-split re-runs successful fixes; mnemo channel zero suppliers; patterns/learn blind to seeded patterns; CLI_REFERENCE drift) | **patch** | Recorded with evidence in the review files |

### Deferred from v0.2.0-beta.4 (DELIVERED)

Verified findings and minors deferred with rationale; full triage in the sprint's planning reviews.

| Deferred item | Target | Why deferred |
|---------------|--------|--------------|
| SPRT calibration data-side wiring (empty variation generators → every family degenerates; no production caller for the calibration harness; shipped calibration.yaml keys match no real family, so the runtime lookup beta.3 wired always misses) | **beta.5+** (design) | Needs per-family variation-generator design + re-keying the calibration file to real family names; runtime threading is correct and tested — the data side is its own slice |
| Foundry oracle validates the pattern, not the recipe it authors (schema-only check on the LLM's match/replacement) | **beta.5+** (design) | Honest oracle = apply the proposed replacement to fixtures and re-lint; genuine design work, bounded current risk (detection-only output posture) |
| Benchmark `is_gap` structurally unreachable (every corpus entry self-counts into coverage; 0 gaps possible on the real corpus) | **feature slice** | Known-theoretical since alpha.6; real gap analysis needs a rulespace scan, not a manifest self-join |
| Sprint minors (unvalidated negative examples; family-granularity proxy overcounting determinism; package.py docstring drift; graduator no-PYTHONPATH load test; `{pack_id}` placeholder residue; duplicate pattern_id collapsing two seeds; RULES_REFERENCE 16-of-54 recipes) | **patch** | Recorded with evidence; picked up when their files are next edited or with the slices above |

### Deferred from v0.2.0-beta.3 (DELIVERED)

Verified findings and tracked minors deferred with rationale; full triage with evidence in the sprint's planning reviews.

| Deferred item | Target | Why deferred |
|---------------|--------|--------------|
| Per-repo approval trails govern workspace-global assets (cross-repo pauses unenforceable; pending records land in the triggering repo's inbox) | **beta.4+** (design) | Workspace-level trail projection vs documented per-repo scoping — a storage-scoping decision, not a patch |
| Event-sourced store fails open on a torn/corrupt trail line; `demote` decision documented but unmapped in the projection | **beta.4** (fix slice) | Fail-open vs fail-closed policy + fsync decision; the `demote`→paused mapping is the quick-fix candidate |
| Cascade-fallback LLM invocation ungoverned and uncosted | **when the lifecycle invariant is next revisited** | Fix locus is inside the frozen `apply_claude_fix` file region (the function itself stays byte-identical; the file-level freeze was relaxed to function-level this sprint, but the fallback's call path still needs the lifecycle rework) |
| `claude --list-models` CLI contract is an unverified guess (closest living B1-class relative; disclosed in docs) | **beta.4** | Needs a capability probe at cycle start; latent under C2 (no operator config → discovery None) |
| Malformed discovery catalog can crash the cycle; `discover()` shells out per finding (uncached) | **beta.4** | Latent under C2; guard + caching when model_discovery is next touched |
| learn write-verb validation, actor/reason recording, repo-config learning.mode, approve-before-close, honest native state in status | **beta.4+** | Operator-plane UX decisions; unreachable without operators (C2) |
| Sprint minors (stale SPRT gate pin, mock-pinned store invariant, ADR-0022 signature drift, model_tiers.yaml undocumented, dead governance param, timestamp normalization, docstring drift) | **patch** | Recorded with evidence in the sprint triage; picked up when their files are next edited |

### Deferred from v0.2.0-beta.2 (DELIVERED)

beta.2 shipped (see Delivered above). Verified review findings and minors deferred with rationale — every deferred HIGH is latent under C1/C2 (empty evidence streams, no operators) and needs design work rather than an in-release patch. Full triage with evidence in `docs/plans/b2/reviews/` (planning space).

| Deferred item | Target | Why deferred |
|---------------|--------|--------------|
| SPRT per-family calibration is dead wiring (`rule_family` never threaded into `run_sprt_check`; batch API can't express per-pattern families) | **beta.3** (fix slice of the D5+D2 sprint) | Latent under C1 (dry-replay evidence streams empty without live cycles); fix is an API-shape change (per-pattern family resolution) |
| Dry replay applies candidates literal-only while live replay has a structural fallback → structural/fuzzy candidates systematically MISS; SPRT stream empty for the seeded population | **beta.3** (design decision) | Real design fork: reuse the live application ladder in dry replay vs document the literal-only counterfactual as intentional; needs grilling |
| Structural Replay's binding-completeness gate is tautological (successful match binds every pattern Name by construction; ADR-0019's unresolved-binding path unreachable) | **design slice** | Permissive-by-construction today (safety carried by the confidence gate + validation); fix is remove-dead-gate + ADR-0019 amendment, or matcher redesign |
| Negative-example evidence never populated (proposers emit empty `negative_examples`; bundle negatives unwired per ADR-0021) | **beta.3+** (design) | ADR-0021-adjacent: populate at proposal time vs wire bundle negatives — design work |
| Standalone mainline replay path ignores the governance overlay (PAUSED patterns still auto-replay) and records only HIT outcomes | **beta.3** (D5 sprint locus) | Latent under C2 (overlay non-default only via operator); fixes live in `pr_cycle.py`, reviewed by the beta.3 sprint |
| D1/D4 MINOR+INFO findings (ledger default-params skip unpinned; SPRT gate pinned textually; `pattern_id` null in cascade records; pathglob helper duplication; durable-sink failures at DEBUG; calibration sanity guard; fabricated `native_state_before`; docstring contradictions; parity test → source-level check; dead `<bool>` hash branch; template placeholder residue) | **patch** (whenever touched files are next edited) | Robustness/polish; recorded with evidence in the beta.2 triage |

### Future beta work — code-review-and-fix sprints (sprint slicing recorded 2026-10-23)

beta.2 onward is **code-review-and-fix over the complete deterministic-flywheel feature** (the whole `alpha.1`→`beta.1` arc: Flywheel Ledger, Pattern Court, Governance substrate, Seed Library, Structural Replay, Recipe Foundry, Rule Hatchery, Taste Atlas, Campaign Lab, Model Governor, Benchmark Harness, Model Discovery). Each beta release should: (a) run fresh-context code reviews over a slice of the complete feature, (b) fix surfaced issues, (c) hardening. The beta.1 Phase 8 review (which caught the B1 silent no-op) is the template — that class of catch is the value of the beta lifecycle. beta ends when the feature is genuinely robust; only then is rc (live-repo dispatch) on the table.

**Sprint slicing (user-ratified 2026-10-23):** the arc partitions into seven review domains (ledger/cascade/pattern court; governance/learn; seeds/tools/loaders; detection/structural; governor/discovery/cost; campaigns/review/reports; core plumbing/CLI). Each beta release reviews a slice deeply rather than the whole arc broadly; the diff basis stays the full `dcbeb7d..HEAD` so later sprints re-see earlier fixes. Plan: **beta.2 = ledger/cascade + detection/structural (Pattern Heart)** ✅ delivered; **beta.3 = governor/discovery/cost + governance/learn (B1 Neighborhood)** ✅ delivered — where the one historical B1-class failure lived, plus the beta.2-deferred fix slices above; **beta.4 = seeds/foundry/hatchery/benchmark (Seed Factory)**; **beta.5 = campaigns/review/reports + core plumbing/CLI (Surfaces)**.

---

### Toward 0.2.0 stable

After the flywheel arc lands (`alpha.1` through `alpha.6`), stabilization proceeds through the pre-release maturity ladder. **The beta phase is intentionally a long lifecycle** — beta is for experimentation and surfacing of issues against the complete deterministic-flywheel feature set, NOT a quick step to rc. Each beta release is expected to include code-review-and-fix sprints over the complete feature work. rc is gated on the beta being actively dispatched against a live production repo and accepted — that is a long way off.

| Step | Gate |
|------|------|
| `0.2.0-beta.1` ✅ | **Delivered.** Governor flipped to act-on-recommendation (`selection_fn` → `select_tier`, behavior gated on operator tier-config); real model discovery (operator-config-validated, mocked-subprocess proof). C1 held — the flywheel is "measurable" via the synthetic corpus + live routing logic in code. First stabilization gate; the feature set is complete in code, proven synthetically. |
| `0.2.0-beta.2..beta.N` | **The active lifecycle — everything fixing/scoping/feature lands here.** Each beta release: (a) code-review-and-fix sprints over the complete deterministic-flywheel feature (the whole alpha.1→beta.1 arc), (b) addressing surfaced issues + tracked deferrals, (c) feature work that becomes feasible as beta's experimentation matures (incl. live-repo experimentation on the owner's own production repo, which unblocks the live-data-dependent routing signals + measurement). Beta is the vehicle for finding and fixing what's wrong. No fixed end. |
| `0.2.0-rc.1` | **Scope not defined.** rc is a future maturity gate, not a planned release with contents. It will be scoped only when beta is mature enough to consider. **Do not assign items to rc** — everything fix/scoping/feature is beta work. |
| `0.2.0` (stable) | Docs match reality; no open schema-breaking decisions; the "do not use in production" warning can honestly come off. |

> **Re-scoped 2026-07-05 (beta.1 retrospective).** The earlier framing treated beta.1 → rc.1 as adjacent and gave rc a defined scope. Corrected: **everything fixing/scoping/feature lands in beta; rc has no defined scope.** The live-data-dependent features (validation-stability, validation-failure-history, file-criticality) are beta work — they land when beta's experimentation reaches live-repo dispatch, not in a pre-scoped rc.

---

### Future Cross-Cutting Seeds

These remain unscheduled until prerequisite foundations are in place.

| Seed | Why it waits |
|------|--------------|
| Competitor positioning (`docs/plans/v2/12-competitor-positioning.md`) | Needs primary-source validation before public claims |
| Mnemo cross-finding recall | `_get_mnemo_client` exists in `lifecycle.py` but local deterministic systems are higher priority first |
| `engine/report.py` integration roadmap | Useful after Flywheel Ledger decides which report surfaces need engine data |
| `bluei notify config` wizard | Operational polish; not part of the deterministic flywheel path |
| FixPatternStore O(n) rebuild | Becomes urgent when Pattern evidence and replay volume grow; options remain append-only compaction, sqlite, or in-memory flush |
| Multi-file composite rollback | Should be revisited before composite Patterns are promoted aggressively |
| Non-Python AST cascade | Defer until Python AST structural replay proves the design |
| TS/JS AST STRUCTURAL detection + TS structural hasher | Deferred from alpha.5 (Python-only STRUCTURAL shipped). Needs a TS AST hasher (tree-sitter/regex-AST); standalone work. Regex detection (ADR-0021) covers TS meanwhile. Pick up when TS emergent-rule detection is prioritized. |
| campaigns→app layering: `planner.py:437` `import_graph` import | Pre-existing since alpha.1 (`90d6f22`); MEMORY's "campaigns→app 0 current" was inaccurate. `enforce_architecture.py` doesn't check campaigns→app. Fix: move `build_import_graph` to engine OR decouple the `dependency_ordered` planner strategy. |
| `skip` strategy asymmetry | Needs a small design decision before routing semantics are cleaned up |

*Updated 2026-06-30*
