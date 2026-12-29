# Changelog

All notable changes to `bluei` are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Added

- `bluei report <project> --funnel` (and `--funnel --format json`; with `--funnel`, `--format` accepts `text` or `json` and `--watch` is rejected) exposes a read-only outcome funnel over existing per-repository state. Stage counts are cumulative "ever reached" per key and nested by construction: membership in a later stage implies every earlier one (`resolved ⊆ applied ⊆ verified ⊆ attempted ⊆ admitted ⊆ discovered`, plus `published ⊆ verified` and `discarded ⊆ verified`), and keys known only from ledger events or `state.json` `created[]` PR entries are closed into every preceding stage. Primary path: discovered (unique non-empty `finding_id`s from `findings.jsonl`; repeated rows count once, rows without a usable id are reported as `rows_without_id` and excluded from the stage, and `records` stays the raw row count); admitted unique non-suppressed issues (`issues.json`, suppressed detection case-insensitive); attempted (`fix_attempted` history, or verified because a verified patch implies an attempt); verified (retained patch pointer, `candidate patch verified` history detail, `applied_fix_patch`/`discarded_fix_patches`, `resolved_verified` history event, or current `resolved_verified`/`resolved_merged` status); applied (`applied_fix_patch`, `retained_patch_events.jsonl` `applied` events including every member of a batch patch, `pr_opened` history, or `github.pr_number`, so the live-PR repair path counts); resolved (any `resolved_*` history event or current status, including an issue later reopened). `published` (issue `github.pr_number`/`pr_url`, `pr_opened` history/status, and `state.json` top-level `created[]` PR entries; it means "reached a PR", not a step after resolved — an in-flight `pr_opened` PR is published but not resolved, while a local `bluei patches apply` resolves without ever publishing), `discarded` (`discarded_fix_patches` or `discarded` events), and `needs_human` (`needs-human-*` history event or current status; `fix_failed_verification` is excluded) are side stages with counts but no conversion ratios. Suppressed finding keys never re-enter the funnel through closure even when a ledger event or `created[]` PR entry names them: a suppressed finding was discovered, but contradictory later evidence for it is ignored. Malformed input never aborts: non-dict rows in `findings.jsonl`, an `issues.json` whose `issues` is not a list, and non-dict issue records are skipped and counted in `sources[...]["skipped"]` while the funnel still renders; an unreadable source (including invalid UTF-8 in any of the four files) degrades to empty with `present` still true and is skip-and-counted in `sources[...]["skipped"]` rather than aborting. Conversion ratios run only along the primary path `discovered → admitted → attempted → verified → applied → resolved` and are `None` where the preceding count is zero; per-rule counts cover attempted/verified/applied/discarded/resolved. Missing files contribute zero and are reported as missing in `sources` (where `state.json` counts top-level `created[]` entries). `--output` to an unwritable path exits 1 with `could not write report to` instead of crashing. No writes, no model calls, and the default report output is unchanged.
- `bluei patches <project> {list,apply,discard}` gives retained patches the lifecycle they lacked. `list` shows every pending issue and its patch (`--json` for the records); `apply` and `discard` take one selector (issue id, finding id or patch name) and default to a dry run — nothing changes and nothing is written without `--no-dry-run`, and there is no `--force`. `apply` verifies before touching anything (retention record present, bytes match the recorded digest, configured checks unchanged, checkout clean at the recorded base, `git apply --check --index` accepts them), then — holding the repository's run locks for the whole operation and behind a full checkout checkpoint — proves the baseline under the validation policy recorded at retention, applies the exact retained bytes to tree and index (never a regenerated diff; a new or renamed file is staged, anything left outside the index refuses), runs the same acceptance gate as a repair (qualified checks, detector closure for every member, unchanged candidate), commits exactly the applied files locally (never pushes), marks the issues `resolved_verified` with the commit, and comments and closes the source GitHub issue when live actions are on. Any failure restores the checkout and leaves the issues untouched; a restore that fails keeps its backup and says where. `discard` drops the pending pointer, keeps the issues open with the reason, and never deletes the bytes or touches accepted evidence, so nothing dangles and the decision is reversible. A batch patch applies or discards for every issue it covers; a verified apply frees the capped-queue slot its issues held. Every decision is appended to `retained_patch_events.jsonl` (intent first, the completed decision once persisted). Exit codes follow `fix-preview`: 0 verified/completed, 1 operational failure, 2 usage or refusal. Batch patches — retained next to the batch state file, not under repository state — are accepted only when their recorded absolute path lies under the engine's default batch directory or the workspace; ambient `GIT_DIR`-style variables are dropped for the whole operation, and repository hooks are skipped for the apply commit so the committed bytes are the verified bytes.
- Retention now records what a later apply needs: alongside the patch pointer, the issue carries the patch's sha256, base commit, the digest of the checks validation actually ran, its location under repository state, the members it covers and the validation policy the run used. Patches retained before this record existed cannot be applied; discard them and run again.
- Startup crash-recovery reconciliation for campaign state (`bluei/campaigns/recovery.py`, `reconcile_campaign`). It reports a symlinked `events.jsonl` (live or dangling; never read or written through, surfaced as `events log is a symlink`), patch files under `patches/` not referenced by any `finding.fixed` event for a phase with saved `findings_fixed > 0` (including symlinks and a non-directory or dangling `patches/` path), `missing_patches` for `finding.fixed` events on saved fixed phases whose `patch` is empty/non-string, missing, non-regular, or resolves outside `patches/`, counts and warns on torn, non-dict, or invalid-UTF-8 lines in `events.jsonl` (split on `\n` only, without rewriting existing bytes), detects phases recorded fixed or completed in `campaign.json` whose `finding.fixed` or `phase.completed` events are missing, and reports `excess_finding_fixed_events` where observed `finding.fixed` events exceed `phase.findings_fixed`. Orphan patches are never deleted or moved, missing events are never invented, and `campaign.json` stays authoritative. `bluei campaign status` is read-only (`record_event=False`): it prints the real last lifecycle event (skipping trailing `recovery.identified` records; omitting `Last event:` when `events.jsonl` is a symlink; printing `(event log unreadable)` on invalid UTF-8), prints the recovery report, writes nothing, and exits `0`. `status` skips reconciliation and writes nothing with `Recovery: skipped (campaign lock held)` when `campaign.lock` exists. `resume` and `run` share the `campaign_lock` context manager (`O_CREAT | O_EXCL` on `campaign.lock`): `resume` holds the lock across reconciliation and the resume save (refusing with exit `2` and `campaign is already running (lock held); resume refused` when already held), and `bluei campaign run` (both `--dry-run` and `--allow-mutate`) reconciles inside `CampaignExecutor.run()` under the lock, raising `CampaignRecoveryError` and releasing the lock on hard inconsistencies (CLI exits `2`; missing paths other than `campaign.json` are no longer labelled recovery failures). `resume` and `run` append a deduplicated `recovery.identified` event (prefixed with a newline boundary when the event log lacks a trailing newline, and skipped with a warning when `events.jsonl` is a symlink) and refuse with exit code `2` and the report on stderr when any hard inconsistency is found; `OSError` reading a non-symlink `events.jsonl` (including a directory or permission error) exits `1` with `bluei: campaign recovery failed: ...`.

- 7705 → **7786 tests** (+81; 9 skipped).


- 7705 → **7849 tests** (+144; 9 skipped).

### Fixed

- Ruff finding identity now includes the 1-based diagnostic `column` in both the native producer (`bluei/engine/linters.py`) and the Python plugin (`plugins/python/plugin.py`), so multiple diagnostics with the same rule and message on the same line (such as two `S311` calls or multiple `E702` semicolons) remain distinct findings. `Finding.column` defaults to `None`; `stable_finding_id` excludes `column` when absent, zero, or not a positive int so non-Ruff plugin IDs stay unchanged. Cross-producer dedupe (`_ruff_dedupe_key`) includes `column` so matching positions still merge onto the native finding. Legacy columnless `findings.jsonl` records adopt only when a single position matches the `(repo, path, line, canonical_ruff_rule, snippet)` key; when multiple columns share a legacy record, adoption fails closed, both new IDs persist separately, and discovery surfaces a `Ruff alias conflict` outcome for manual resolution. Standalone `--phase pr-cycle` now applies the same ambiguous-legacy guard as discovery, skipping affected issues without mutating them and appending the conflict reason to `blocked_reasons`. Non-integer Ruff column values are now skipped instead of being coerced (preventing truncation and `OverflowError` on `Infinity`), and positive finding columns are persisted on issue records and restored by `finding_from_issue_record`.
- The validator cache directory's last-resort fallback now fails closed instead of landing inside the checked worktree when `TMPDIR` points there and the other candidates fail. If the plain temporary directory resolves inside the worktree it is removed and the checks are recorded as unavailable evidence (`unavailable_reason=validator-cache-unavailable`) rather than executing with caches redirected into the candidate, so a repair cannot qualify with caches inside the worktree. The normal temporary-directory, home-cache, worktree-parent candidate order and cache reuse are unchanged.
- Structural emergent rules now get a negative-evidence rate from `_negative_corpus_rate` using the existing structural matcher, so shadow runs record their real false-positive rate and structural rules can satisfy the activation gate. Empty negatives remain no evidence, malformed Python negatives fail closed to no evidence (the gate stays unsatisfied) instead of producing a zero rate, and an unusable structural pattern blob yields no evidence; negative examples are matched at the same statement-subtree granularity as the shadow scanner, and a negative the hasher cannot score yields no evidence instead of counting as clean, and text and regex measurement is unchanged.
---

## [0.2.0-beta.6] — Verified Repair

The first release since the review ladder completed. It carries the architectural audit's repair programme — a repair is accepted only when its configured checks actually ran, the detector confirms closure, the candidate is unchanged and a durable artifact (a retained verified patch or a created PR) exists; every enabled lane must meet that boundary, and positive learning waits for it — together with the merged first-run boundary work: a local `fix-preview`, trustworthy scan reporting, bounded and explicitly selected Python repair with honest current-run failure reporting, a lock re-entry detector, a built-in B904 repair for aliased handlers, and opt-in governed reuse of an accepted B904 repair as an exactly approved recipe. 101 commits across PRs #8–#18.

### Fixed

- Failed selected repairs refresh the current run mode, counts, backend configuration, and completion status instead of keeping the previous scan's projection. Current-run structured rejection reasons take precedence over unrelated stderr warnings; stale failure reasons are ignored and later completed runs clear old interruption metadata.
- Scope-limit, validation, and finalization aborts preserve the completed attempt's invocation, failure, and blocking counters instead of reporting zero after the model has already run. Safety limits and rejection decisions are unchanged.
- Single-finding model prompts describe the configured validation checks by ordinal and pre-fix status without exposing command arguments, check names, or output. The engine still executes the original commands. Prompts distinguish tolerated unchanged baseline failures from regressions; strict mode requires all checks to pass. Tolerated failures must retain the same exit code and nonempty failure fingerprint, so nondeterministic failing output can now block verification rather than silently pass.
- Public scans report explicit per-detector completion, missing tools, failures, and deliberate skips. Interrupted and skipped-only scans retain current-run counts without claiming clean zero findings or improving health; non-scanning repair/merge phases no longer masquerade as new scans. Incomplete verification cannot close issues or trigger fixing.
- Discovery pins validated executable paths, applies repository-tool trust checks to native and plugin adapters, and requires explicit trust for XO's configuration-loading execution. Direct engine scans publish incomplete run identity before discovery begins so interruption cannot advertise a previous success.
- Sandbox-specific query, arithmetic, notification, and test-gap assumptions no longer fire on unrelated application files. Discovery does not install tools or run tests to generate missing coverage reports.
- Local verified fixes no longer count simulated PRs as real created/open PRs. Validation filenames are passed as arguments rather than interpolated into executable Python source; Ruff verification does not write caches into the candidate tree.
- Checkpoint capture anchors source/index reads to directory descriptors, rejects post-scan symlink or inode swaps, and enforces the shared byte ceiling while reading. Raced or interrupted captures remove partial snapshots before mutation; Git pointer reads are bounded and no-follow.
- Deterministic cascade and recipe attempts restore pre-attempt source and index state after failed validation, exceptions, timeouts, or undeclared edits. Snapshot failures stop before mutation; restoration failures retain recovery evidence and stop fallback. Bounded checkpoints reject hardlinks, special files, nested Git repositories, and ambiguous log aliases rather than risking data loss.
- Ruff fix commands select only the validated finding rule and target with unsafe fixes disabled. Non-fixable findings, malformed selectors, and failing commands no longer trigger unrelated cleanup or count as successful fixes. Deterministic success evidence is written only after outer tier validation accepts the candidate.
- Python plugin discovery reads Ruff's real `filename` field and retains repository-relative targets instead of producing empty-path findings. Invalid or outside-repository paths are rejected; legacy `path` payloads remain supported.
- Fix verification no longer declares a finding resolved merely because unrelated edits shifted its line number. Closure conservatively requires the same rule to be absent from the target file.
- Runtime safety-policy enforcement fails closed at publication boundaries. A missing, empty, or invalid policy — including an absent, non-string, or unrecognized care mode — blocks mutating pushes (including pushes that would update an existing PR's head branch), PR creation (including batch PRs), and PR merges; the gates are always consulted on real mutation rather than skipped when no policy is supplied, and a repo whose policy cannot be loaded gets a restrictive observe, push-blocked default. Canonical (`observe`, `issue-only`, `pr`, `merge`), brand (`watch-only`, `note only`, `offer fixes`, `full care`), and underscore spellings of a care level resolve identically.
- Validation checks record execution availability. A check with a missing or non-executable executable, an invalid command, a missing Python script, or a timeout is recorded as unavailable evidence that never counts as an executed pass, an executed failure, or an unchanged baseline failure — unavailable evidence surfaces as a failure instead of fabricating proof. Verification reports a separate `qualified` verdict: a repair qualifies only when checks were configured, every configured check actually executed in both baseline and post-fix results, and at least one configured check passed in both — a passing control. Tolerated unchanged baseline failures are allowed only alongside a passing control, so an all-failing baseline cannot qualify; empty, unavailable, and all-failing check sets each block the repair with an explicit unqualified reason. A passing control proves the commands launched and passed, not that the intended tests ran — wrapper and test-collection ambiguity remains, and independent behavior validation is still required.
- There is no implicit baseline-check fallback. A workspace without `baseline_validation_checks` (workspace `config.yaml`) or `--baseline-checks` gets an empty check set instead of silently inheriting built-in sandbox check scripts that do not exist in an ordinary repository; explicit operator checks are honored verbatim. An invalid `--baseline-checks` value (malformed JSON or a non-list) is preserved as an invalid, unavailable check — never a silent fallback to workspace configuration after a typo — and list entries are kept verbatim so a null command is rejected rather than silently dropped.
- A zero-diff resolution (the finding no longer reproduces and nothing remains to commit) is reported as a verified no-op resolution of the finding, not an accepted repair — it feeds no success records, lessons, or pattern extraction. A selected single-attempt repair that comes back unverified is a public failure rather than a silent no-op success.
- Review remediation validates candidates through the same check availability and timeout semantics and refuses to commit or push when no qualified check is configured; the remediation lane does not feed the learning/acceptance path. The source application is untouched by an unqualified candidate.
- Candidate size accounting counts the staged and unstaged diff against the candidate base commit: a backend that moves HEAD is rejected, and a binary candidate is rejected as unsupportable by the line-diff bound. A pass over tolerated pre-existing failures reports them by name instead of claiming all checks passed.
- Opt-in multi-finding batches require a usable configured baseline before dispatch, aggregate scope and post-check validation, closure of every member, and a durable artifact. Local batches retain one shared patch with source issues open and no simulated PR count; live publication failures remain failures. Missing acceptance inputs still refuse. Deterministic selection never falls back to a hidden model; model prompts use private baseline statuses, not command arguments.
- Structural work has a durable per-repository execution queue, separate safety-allowed readiness and explicit human approval, and a public `refactor-cycle` consumer using the qualified single-finding executor. `--approve-refactor-item` approves only one current matching item; bulk auto-approval is refused. Interrupted work resumes the same approved identity, accepted artifacts reconcile without another invocation, and local source issues stay open. Tracked-only patch limits still reject new-file splits.
- XO adapter completion validates its JSON file/message records; malformed output or a nonzero exit without diagnostics is a failed producer, not clean closure evidence.
- `.jsx` and `.tsx` sources route to the JSX and TSX parser grammars and pattern languages instead of the plain JavaScript and TypeScript ones, so JSX files parse with their own grammar.
- Markdown lint output and identity are honest end to end. The native markdownlint adapter reads its JSON from stderr when stdout is empty (the installed CLI emits violations there), so Markdown findings are no longer empty; malformed payloads — a non-object diagnostic, an empty file target, a missing or non-1-based line number — are rejected instead of reading as clean. Native `MDxxx` codes canonicalize to the regex fallback's `md-MDxxx` identity so health mapping and closures agree; persisted findings adopt the earliest legacy ID for the same diagnostic identity so activity, cooldown and issue links survive, while conflicting active identities halt for manual resolution instead of rewriting history. A Markdown finding that recurs after verification reopens its GitHub issue under the issue policy and the per-run issue cap; a failed reopen records its reason instead of claiming success, recurrence candidates are bounded to the permitted IDs, and malformed GitHub metadata requires manual resolution rather than a guess.
- The exact external `no-console` rule now has declared producer provenance for public queue freshness and closure, requiring `plugin:plugin-typescript` to report both `ran` and `tool-ran`. Missing, fallback-only or failed tool evidence cannot qualify it; other bare external rule IDs remain unknown. The bounded public cascade route retains configured checks, scope and accepted-only evidence without changing language-wide eligibility or recipe precedence.
- Cascade tiers and fallback receive configured checks, source runtime and backend/template instead of invented samples. Candidate success defers replay hits, success ledgers, savings and extraction until durable final acceptance; failed calls retain actual invocation counters. Checks and detector rescans cannot change the pinned candidate and still have different bytes retained as verified.
- Campaign mutation requires registered checks, scope and detector closure, retains verified patch evidence before counting fixes, and rolls back the complete current-phase checkpoint on rejection. Ungoverned campaign pattern replay is disabled. Review remediation uses configured checks only, enforces repository diff limits and stable HEAD, preserves pending-push work and revalidates it before an explicitly authorized push.
- Retained patch generation disables external diff/text conversion, bounds output, checks candidate identity and syncs the artifact directory. Local retry worktrees receive unique attempt suffixes so a killed run's retained worktree cannot collide with an immediate explicit retry.
- Ruff diagnostics now carry a canonical lowercase `ruff-<code>` identity from both the native producer and the Python language pack; previously recorded case variants resolve to the same identity, so finding history stays valid. `E501` is no longer aliased to `trailing-whitespace`. Plugin-reported fix safety reflects each instance's fix applicability, matching the native producer.
- Duplicate diagnostics from overlapping producers merge by instance (path, line, rule, snippet): the earlier producer wins and a different message on the same line survives. A failed or incomplete native Ruff run no longer hides plugin findings.
- A `regex_substitute` recipe is selectable only when its pattern occurs in the actual file text, so a fixture-shaped recipe can no longer outrank and block applicable recipes; an inert seed recipe that does not match is skipped while the applicable safe handler remains reachable. Ruff rules canonicalize to lowercase for recipe lookup; non-Ruff rules match byte-exact.
- Ordinary repair processes a queued finding only when fresh discovery confirms it: exactly one current instance, the responsible detector ran, and no detector failed or was unavailable. Absent, ambiguous, or incomplete fresh evidence leaves the issue open as unqualified instead of repairing stale state.
- A retained patch already covering identical source skips pending re-application — no duplicate artifact or repeat attempt; the issue stays open. A changed source records a new finding; historical pending records remain until explicitly applied.
- `open_issues_cap` gates new issue admissions only: the existing queue is processed at cap without admitting new issues. Refreshing metadata on an existing issue is never blocked, admission counts are recomputed as issues are created, and a retained repair patch does not reduce the source issue count until applied.
- Config upgrades preserve operator-owned fields verbatim — repo id, limits, cooldowns, baseline checks, safety and review policy, templates, GitHub and notification settings — and merge operator meta keys over regenerated inference values. Unknown top-level config keys raise a clear `ValueError` naming the unsupported keys instead of being silently dropped.
- The aggressive care profile generates `max_prs_per_run: 2` (was 3) to stay inside the engine's enforced 1–2 hard limit; the enforced limit itself is unchanged.
- The built-in Ruff B904 repair handles `except … as alias:` handlers: it appends `from <alias>` to the first direct, single-line `raise` at the finding's AST location and preserves comments. Nested, later, multiline and assignment-expression raises stay outside this narrow edit and fall through unchanged; governed-recipe precedence and the acceptance gates are unchanged. On a local synthetic B904 corpus (nine positives, not shipped) this raised independently verified repairs from 2/9 to 9/9 in both reuse arms and removed the seven immediate repeat attempts.
- The public `bluei run` forwards `--deterministic-only` and `--baseline-checks` to the engine: an ordinary run can no longer select a model backend against the operator's request (engine-side fallback is disabled too), and the documented `--baseline-checks` override, including its malformed-input refusal, is honored by the public dispatcher. Campaign baseline construction keeps falsy entries such as an empty command as unavailable checks instead of dropping them, so a mixed check set cannot qualify without accounting for every configured check.
- Campaign checks run inside the rollback boundary: pre-checks run after the phase checkpoint is captured, pre-check drift is rejected and restored, final checks that change tracked bytes after retention restore the candidate instead of reporting completion, and accepted patches, fixed events and emergent evidence are published only after the phase checks pass, so a later failure leaves no accepted evidence. Campaign logs are written to campaign state instead of archiving the worktree's `.bluei` directory, so unrelated files there are neither moved nor unlinked. Per-fix scope caps measure the incremental diff against a pre-finding tracked tree, so earlier fixes in a phase no longer trip later findings' caps.
- Validator caches (bytecode, pytest, Ruff, mypy) stay out of checked worktrees through the validator child environment rather than by exempting ignored files from mutation and patch checks. One private cache directory per resolved worktree is created outside it — trying a temporary directory, then the home cache, then the worktree parent — and reused across checks, so a worktree nested around another's cache directory still gets its own, outside itself; a candidate whose base resolves inside the worktree is skipped, and an unset or unresolvable `HOME` moves on to the next candidate instead of aborting validation. If every candidate fails, a plain temporary directory is the last resort, which can land inside the worktree when `TMPDIR` points there.
- Review-cycle scope accounting parses `git status --porcelain -z` (renames and special paths), counts untracked files in the scope cap through bounded no-follow reads that reject non-regular and binary entries, revalidates the exact dirty set before an authorized push, and reports `blocked_by_scope` instead of raising when a configured scope limit is `None` or non-numeric.
- Review findings on the acceptance work were adjudicated and the verified ones fixed: refactor-queue transitions validate the stored work id against the caller's before building paths; written Ruff identities are registered so intra-batch case variants deduplicate; the Foundry oracle receives the environment repository and isolates per-pattern bound-artifact failures; the retained-recipe proposal token and checks digest are compared in constant time; `refactor-cycle` validates `max_queue_items` before durable mutations and honors a refused completion; and the recipe engine scores non-string file text as inapplicable instead of raising.

### Added

- `bluei duster <repo> --discovery-scope python` limits discovery to the Python producers while keeping the full source tree, labels completion as Python scope complete, and leaves repository-wide health and history untouched; a required Python producer failure still blocks routing. `bluei run <repo> --discovery-scope python --finding-id <id> --fix-engine <claude|opencode>` selects one freshly discovered Python finding for a single model-assisted attempt: every attempt starts with fresh discovery, a missing, ambiguous, suppressed or ineligible id selects nothing, and the lane disables batching, replay/learning, GitHub publication and merge and leaves unrelated issues alone.
- Python AST `lock-self-reentry` diagnostics identify a proven non-reentrant instance lock held across a direct same-class call that immediately reacquires it. Detection is limited to direct imports/initializers and straight-line no-argument calls; unresolved identities, reentrant locks, dynamic or inherited dispatch, and deferred/conditional execution are excluded. No automatic lock substitution or ordinary repair route. A fresh finding may be explicitly selected for one bounded model-only attempt; application-specific liveness and synchronization validation remains required.
- `bluei fix-preview <repo> --rule F401 --output-dir <new-dir>` creates a validated patch and JSON report from one tracked Python file in an isolated local copy. It does not enter the ordinary run, batch, recipe, model, publishing, or learning paths. The source checkout remains unchanged; artifact failures return non-zero and preserve recoverable evidence. The first boundary is deliberately limited to Ruff's safe F401 fixes and syntax validation, not arbitrary repository commands or a sandbox for untrusted tools.
- Preview acceptance coverage verifies that the patch applies to the recorded baseline, source checkout/index/refs remain unchanged, forbidden transports are never invoked, and tool/artifact failures report honestly. Unsupported filename/content encodings fail explicitly rather than reporting a false clean result; source-inspection failures produce controlled errors; output inside Git metadata is rejected, including linked-worktree common directories. Disposable owned-code qualification does not establish broad repair capability or authorize changes to the original checkout.
- Positive learning now requires a finally accepted repair. A model exit 0 alone records only attempt and failure observations; the fix-success record, success lesson, and learned-pattern extraction are written after the run ends with an accepted artifact — a retained verified patch or a created PR. Pattern-replay hits are recorded at the same acceptance boundary while misses and failures remain immediate, and deterministic cascade attempts no longer mine patterns until accepted-outcome production is wired through. `--no-learning` and paused learning mode write no learning evidence at all.
- Ordinary local and dry-run repairs retain a bounded tracked-file patch (at most 1 MiB, written as `local-fix-*.patch` under repo state) instead of finalizing a PR. The source issue stays open — a retained patch is a candidate, not a fix applied to the source — and repairs that add new files are rejected because only tracked-file changes are represented.
- Python onboarding records a known local virtualenv (`.venv`/`venv`) and infers its absolute interpreter path for baseline checks; poetry/uv or unknown interpreters infer no Python checks and nothing is installed. A known venv with a missing or broken interpreter rejects bare host commands — explicit absolute operator commands are probed and their availability distinguished. Interpreter location only: no import verification, no isolation.
- Opt-in governed reuse of an accepted repair, bounded to Ruff B904. An accepted ordinary deterministic repair records one repeatable observation (`accepted_fix_evidence.jsonl` under the repository state, deduplicated by evidence identity) bound to the pinned base, the retained patch bytes, the registered repository identity and a shared asset. `scripts/run_foundry.py --repo <name> --evidence <id>` authors a literal recipe from that evidence through the configured author callback; the oracle applies the authored recipe in a disposable checkout of the pinned base, compares the actual output, runs the detector, the configured checks and independent known-clean negatives, and refuses unsupported actions or unavailable evidence. Promotion requires fleet evidence — completed attempts backed by current registered patches across distinct registered repository IDs, where worktrees of one registration count once and an unresolved or rejected attempt for the same input is a veto — and a drifted contributing patch refuses. `bluei learn approve recipe:<id> --repo <name> --proposal <id>` stages the exact bytes; only a separate `bluei learn resume` activates them, and a later ordinary B904 repair uses the recipe only while the staged bytes, the configured checks and the evidence still match. `bluei learn bundle --evidence <id>` writes a golden bundle (`golden_bundles/gb-<evidence-id>.yaml` under the repository state) that carries the shared asset reference. Nothing activates automatically, and the measurement pilots on local synthetic corpora found no incremental benefit over the built-in recipe (an independent local benchmark on a separate corpus tied), so reuse stays opt-in and B904-only.

- 6819 → **7705 tests** (+886; 9 skipped). Zero ADRs. C1 holds — no live runs; no run against a live repository has happened.

---

## [0.2.0-beta.5] — Review-and-Fix (Sprint 4: Surfaces)

The fourth and final domain slice of the beta review ladder: campaigns/review/reports + core plumbing/CLI. With this sprint, every domain of the 0.2.0 arc has been deep-reviewed at least once.

### Review-driven fixes (two fresh-context reviews; 2 CRITICAL + 9 HIGH, all verified, 5 fixed / rest deferred with rationale)

- **Live PR creation no longer crashes on repository configs** (CRITICAL, reproduced by execution): a `RepoConfig` dataclass reached base-branch resolution where a mapping was expected — the first PR of any live run on a configured repo raised and discarded the verified fix. Resolution is now shape-tolerant.
- **The runtime safety gates are live** (HIGH): the cycle context never carried a safety config, so every gate read an always-absent value and defaulted permissive — and the split-chain "forwarding" added earlier passed a structurally-None value through in production while tests fed it dicts. Both PR and merge-only cycles load the repository policy; normal batch and partial-recovery pushes forward it. Invalid stored configuration fails closed rather than silently clearing the policy.
- **Dry runs no longer push real branches** (HIGH): batch partial-commit forced `dry_run=False` — a dry run could commit and push a remote branch; the outcome was also silently discarded. The flag is threaded, the misleading docstring claim removed, the result logged.
- **Average cost per run is per-cycle** (HIGH): the figure divided an all-history cumulative total by one cycle's invocation count, inflating without bound. Both terms are now per-cycle; the cumulative total lives under its own explicit key.
- **Merge-cycle finalizes preserve a populated flywheel ledger** (HIGH): a zero-counter finalize overwrote a populated ledger block with zeros; the producer also gains its first direct tests.

### Deferred with rationale (roadmap)

Campaign learning-objective routing is production-unreachable (the CLI never passes one; the consumer is dead wiring; the learning report is never persisted) — a product-surface decision recommended for the dogfooding gate. Also deferred: the dependency-ordered planner silently yielding arbitrary order; the review-feedback confidence loop being driven only by a test stub; campaign evidence failures swallowed; the promotion min-repos gate satisfiable by five worktrees of one repository; the gate-closed pattern→recipe promotion dead end; and the recorded minors.

- 6755 → **6819 tests** (+64, 0 regressions). Zero ADRs. C1 holds — no live runs.

---

## [0.2.0-beta.4] — Review-and-Fix (Sprint 3: Seed Factory)

The third hardening sprint: the seeds/foundry/hatchery/benchmark domain's first deep review, plus the discovery and governance items deferred from sprint 2.

### Deferred fixes landed

- **The `demote` decision maps to paused.** The operator vocabulary documented it; the projection silently ignored it. Soft demotion stays re-promotable, per the SPRT design.
- **Torn governance trail lines surface.** A crash mid-append could silently erase the newest decision; the canonical trail reader now counts and warns on unreadable lines (including valid-JSON non-dict payloads, which previously crashed the projection) while still applying the valid records.
- **Model discovery fails soft and speaks once.** A malformed catalog entry no longer crashes the cycle through the governor call path; the backend listing is probed once per cycle instead of once per finding; and an unavailable listing produces a single loud "tier routing is inert" line instead of per-tier whispers.

### Review-driven fixes (one fresh-context review; 6 HIGH, all verified, 3 fixed / 3 deferred with rationale)

- **Recipe ids are validated before touching the filesystem** — LLM-authored ids containing path separators could escape the staging directory; the schema gate now accepts only conservative identifier characters, with a second guard at the write site.
- **The foundry's authoring gate reads its command from configuration** and is cleanly disabled when unconfigured — the documented inert-posture guard previously existed only in the design record while the script hardcoded an invocation.
- **Seed regeneration validates everything before deleting anything** — the script wiped the shipped seeded patterns before validating the bundles it would rebuild from, and the validator fails closed without linters on PATH, so a linter-less machine silently deleted the shipped corpus and reported success. Two-pass now; failures and zero-write runs exit non-zero.

### Deferred with rationale (roadmap)

SPRT calibration data-side wiring (empty variation generators, no production caller for the calibration harness, shipped keys matching no real family); the foundry oracle validating the pattern rather than the recipe it authors; benchmark `is_gap` semantics (every corpus entry self-counts into coverage — the flag cannot fire on the real corpus; real gap analysis needs a rulespace scan); and the recorded minors.

- 6710 → **6749 tests** (+39, 0 regressions). Zero ADRs. C1 holds — no live runs.

---

## [0.2.0-beta.3] — Review-and-Fix (Sprint 2: B1 Neighborhood)

The second beta hardening sprint, per the recorded slicing: the governor/discovery/cost and governance/learn domains — where the one historical silent-failure lived — plus the fix slices deferred from sprint 1.

### Deferred fixes landed (verified findings from the sprint-1 review)

- **SPRT per-family calibration is wired.** `run_sprt_check` never received a rule family and its API could express only one family per batch, so `calibration.yaml` was never consulted. Families now resolve per pattern from the pattern store, and a calibration entry is honored only when `0 < p_broken < p_healthy < 1` — equal probabilities make every outcome's likelihood ratio 1, so each evidence contribution to the LLR is zero (the boundaries can never be crossed), and extremes raise domain errors; both fall back to defaults.
- **Dry replay applies candidates through the same ladder as live replay** (literal, then AST-structural). It previously applied literal-only while live replay had a structural fallback, so every structurally matched candidate could only record a miss — the SPRT evidence stream was structurally empty for exactly the seeded pattern population it was calibrated for.
- **The mainline replay honors the governance overlay and records honest outcomes.** A PAUSED pattern no longer auto-replays on the standalone path (it consulted nothing; only the cascade stage did), and mainline MISS/FAILURE now accrue via the replay path's own three-way recording instead of a HIT-only manual record.
- **The vacuous binding-completeness gate is removed** (the matcher binds every pattern Name on a successful match by construction, so the gate could not fail); ADR-0019 amended to record it. Safety is unchanged: the fuzzy-score gate, compile check, and caller validation carry it.

### Review-driven fixes (two fresh-context reviews; every claim verified before action)

The sprint's reviews found **2 CRITICAL + 6 HIGH**; all were independently verified against the code (each empirically reproduced), and all are fixed in this release or deferred with recorded rationale:

- **Double store-outcome recording (HIGH).** A finding whose standalone replay failed and then went through the cascade had its outcome recorded twice — the cascade's pattern stage re-attempted the same pattern and recorded the same miss again, inflating the evidence that drives confidence decay. The attempted pattern is now excluded from the cascade's pattern stage; the gate-resolved candidate is the id source because the replay returns the id only on some outcome shapes. *Note: completing this fix required relaxing the file-level freeze on `lifecycle.py` to the true invariant — the `apply_claude_fix` function body, which remains byte-identical.*
- **Discovered pricing leaked past the injection no-op (HIGH).** When the model flag cannot be injected (unrecognized backend), the invocation runs the default model — the previous sprint fixed the ledger's model name but discovered cheap-tier pricing still flowed into the cost row (a 12× undercount with wrong provenance). The no-op branch now returns no resolved model at all.
- **Paused did not freeze mainline evidence (HIGH).** The replay still ran with outcome recording on, mutating pattern-store counts under the kill switch. Recording now freezes while paused; the replay itself still delivers value.
- **Batch Claude spend was invisible to the cost ledger (HIGH).** Batch invocations never reached `cost_log.jsonl` or the hard-limit check. The cycle's tracker now threads through the batch chain and records each invocation with the resolved model and discovered pricing.
- **Write-producing promotions defaulted gate-open at runtime (CRITICAL).** The runtime auto-promoter wrote staged recipe YAML and an approval record with no operator gate, where the design says nothing writes without explicit approval; a test pinned the open default while citing the wrong authority. Defaults are now per transition (write-producing closed, in-place open-audit).
- **The paused kill switch failed open at both promotion gates (CRITICAL).** Both sites branched only on the gate-closed case, so a paused workspace fell through to the write path — the panic button was weaker than audit-only. Paused is now a hard hold at the runtime promoter and the foundry, visible in the log.

### Deferred with rationale (roadmap)

Per-repo approval trails governing workspace-global assets; the event-sourced store failing open on a torn trail line (plus the unmapped `demote` decision); the ungoverned/uncosted cascade-fallback LLM invocation (fix locus is the frozen `apply_claude_fix` file region); the unverified `--list-models` CLI contract; learn-verb validation and actor/reason recording; and the minors recorded in the sprint's triage.

- 6649 → **6676 tests** (+27, 0 regressions). One ADR amendment (0019). C1 holds — no live runs.

---

## [0.2.0-beta.2] — Review-and-Fix (Sprint 1: Pattern Heart)

The first code-review-and-fix sprint of the beta lifecycle. Two pillars: every tracked code-quality deferral small enough to land now, and the first deep fresh-context review of the pattern-learning core — the Flywheel Ledger/cascade/pattern-court domain and the detection/structural domain — which surfaced and fixed three more defects the test suite could not see.

### Cost ledger honors discovered pricing

- **`record_invocation` rates override.** The cost ledger previously looked up only the hardcoded `MODEL_RATES` table, so once the Governor routes to a discovered model the ledger would charge the default rate — silently erasing the savings signal the whole 0.2.0 arc built toward. An optional rates override now flows from the resolved model at the pr-cycle call site. Explicit precedence: the override applies only when both rates are present, finite, and strictly positive — partial metadata, zeros (no pricing metadata), or malformed values (negative/NaN/inf) fall back to `MODEL_RATES`, which is safer than an undercounted or non-finite ledger entry. Rows gain an additive `rates_source` key; rows written before beta.2 read as `model_rates`. With no operator tier-config the ledger is unchanged.

### Guard and injection hardening

- **Batch path guard symmetry.** `_apply_single_fix` called the shared Governor-resolution helper behind a local `governor_ledger_path` wrapper that checked only one of the two conditions the helper guards internally. The helper now owns the no-op path unconditionally.
- **Model ids survive template formatting.** `inject_model_flag` splices the discovered id into a command template that `apply_claude_fix` later runs through `str.format()` — a brace in an id raised an uncaught `ValueError` or mis-substituted a format field. Ids are brace-escaped for the format stage before `shlex.quote` protects the shell stage; `apply_claude_fix` itself is unchanged.
- **Structural scan recursion safety.** `ast.parse` itself raises `RecursionError` on adversarial input (e.g. a long flat operator chain) — previously uncaught at every structural-scan parse site, so the error propagated through the scan path. `RecursionError` is now caught alongside `SyntaxError`/`ValueError` at all eight parse sites (runtime scan, snippet helpers, graduated plugin, generator template, structural replay), skipping the source as before. Defense-in-depth: the subtree walker is depth-capped at 128 levels — above the tokenizer's ~100-level indentation maximum, a provable no-op on all parseable input — with behavioral parity pinned across its three copies.
- **Campaign evidence** loads the emergent-rule store once per pass (was twice).

### Review-driven fixes (pattern heart)

The sprint's two fresh-context reviews produced 9 HIGH-severity claims; every claim was independently verified against the code before disposition — 8 confirmed (one split into the in-release fix above plus a deferred design half), 1 rejected (the `patterns exclude` CLI writer the reviewer's search missed). Confirmed and fixed in-release:

- **`retire_stale_rules` crashed on timezone-naive timestamps** — the aware-minus-naive age subtraction sat outside the parse guard; `emergent gc` and every emergent-observe run would crash on a hand-edited state file. Naive timestamps now normalize to UTC.
- **The emergent-rule promotion gate was structurally open.** No producer populates `negative_examples`, and promotion required only `shadow_runs >= 3` with `false_positive_rate <= max` — a rule that had never matched anything (zero findings, zero false positives, rate exactly 0.0) auto-promoted to ACTIVE and began emitting real findings. Promotion now requires at least one shadow finding; the manual promote path is unchanged.
- **A tautological safety test** asserted the dry-replay safe-mode guard against its own local copy of the predicate — no production code exercised, no regression protection. Replaced with a source-and-behavior pin.

### Deferred with rationale (roadmap)

Verified but deferred to the beta.3 "B1 Neighborhood" sprint (governor/discovery/cost + governance/learn domains) or a scoped design slice: SPRT per-family calibration is dead wiring (`rule_family` never threaded); dry replay applies candidates literal-only while live replay has a structural fallback (the SPRT evidence stream is empty for the seeded population); Structural Replay's binding-completeness gate is tautological by construction; populating negative-example evidence at proposal time; the standalone mainline replay path ignores the governance overlay and records only HIT outcomes. All are latent under the no-live-runs constraint (empty evidence streams, no operators) and each needs design work rather than an in-release patch.

### Beta sprint slicing (recorded)

Each beta release reviews a slice of the complete arc deeply: **beta.3 = governor/discovery/cost + governance/learn** (where the one historical B1-class failure lived), **beta.4 = seeds/foundry/hatchery/benchmark**, **beta.5 = campaigns/review/reports + core plumbing/CLI**.

- 6617 → **6638 tests** (+21, 0 regressions). `apply_claude_fix` byte-identical throughout.
- Zero ADRs (fixes and hardening; nothing architecture-level). C1 holds — no live runs.

---

## [0.2.0-beta.1] — Stabilization (Act-on-Recommendation)

The first stabilization gate on the ladder to 0.2.0 stable. The Model Governor flips from record-only to **act-on-recommendation**, and model discovery becomes real. C1 ("no live runs before stable") still holds — the flip is live in code, proven via synthetic + mocked-subprocess tests; real-repo measurement is future beta work (lands when beta's experimentation reaches live-repo dispatch).

### Act-on-recommendation flip (ADR-0022 amendment 1)

- **`selection_fn` default flipped** `identity_selection` → `select_tier`. The Governor now records **real** tier recommendations per Finding (not the vacuous tier-2 from identity).
- **Resolution at the call site.** The recommended tier is resolved to a concrete model via discovery and a `--model <id>` flag is injected into the `claude_cmd_template` at the pr-cycle call site (beside `apply_claude_fix`), via a new shared `resolve_governed_model` helper. `apply_claude_fix` is **byte-identical** to alpha.6 — its signature, body, and 12+ callers are untouched (AC-P1-3 regression-guarded).
- **Behavior gated on operator tier-config.** The actual model downgrade only occurs when an operator supplies `model_tiers.yaml`. Under C2 (no operators) every recommendation resolves to the default model → **invocation byte-identical to alpha.6**. The gate shifted from the coarse `selection_fn=identity` to the finer operator-config presence.
- **`policy_version`** bumped `alpha.6` → `beta.1` (flows into the recommendation ledger; old rows keep theirs).
- The hardcoded `model_name = "claude-sonnet-4"` cost-ledger literal is replaced by `DEFAULT_ESTIMATE_LABEL` (kept verbatim as the rate anchor — estimate-only, never an invocation id).

### Real model discovery (ADR-0022 amendment 2; CONTEXT "Model Discovery")

- **`bluei/engine/model_discovery.py`** (new) — promotes `ResolvedModel`/`resolve_model` out of `tools/benchmark/` into the runtime engine layer (engine must not depend on tools). Adds the `ModelDiscovery` Protocol, `BackendModelDiscovery` (operator-config-validated against the backend CLI; **no shipped defaults** — nothing rots), `inject_model_flag` (auto-detects the backend from the template's first token), and `load_model_tiers`.
- **Operator-config-validated.** Discovery queries the `claude`/`opencode` CLI for available models and validates the operator's tier mapping (rejects unavailable models; falls back on mismatch). Empty config → `discover` returns `[]` → identity behavior. The discovery object owns its backend (`BackendModelDiscovery.backend`); `discover()` takes no backend argument.
- Zero vendor model-id literals ship in the discovery module or any default config (AC-P2-3 source-level test). The CLI listing command (`claude --list-models --output-format json`; opencode unsupported today) is best-effort with a `{}` fallback — the contract is robust to its absence.
- `MockModelDiscovery` stays in `tools/benchmark/` for Benchmark reproducibility; the benchmark re-imports the promoted types from engine.

### Batch-path wiring + cycle-start (T1.2 deferral)

- **Batch path symmetric with pr-cycle.** `_apply_single_fix` now records + resolves via the same `resolve_governed_model` helper. The full batch chain (`process_batch → apply_batch_fixes → _apply_single_fix`) carries 4 optional keyword-only Governor kwargs (defaults preserve all existing callers).
- **Cycle-start discovery construction.** `cli.py` loads `model_tiers.yaml` and constructs `BackendModelDiscovery` (or `None` if absent), setting `ctx.discovery` — so the flip becomes operative when an operator configures tiers.

### Test-quality hardening (CR-3/4/5)

- **CR-3** — F3 two-pattern mutual-coverage: a family with two Patterns → both `cascade_matched=True` → `deterministic_resolved == 2` (the load-bearing claim of the `- 1` self-exclusion).
- **CR-4** — `governor_ledger_path=None` no-op guard for the pr-cycle path (the inert-posture contract).
- **CR-5** — cascade-resolved Finding → 0 governor ledger rows; LLM-routed → 1 (the ADR-0022 scoped-locus guarantee, now test-pinned for both paths).

### Summary

- **ADR-0022 amended** (2 amendments: flip mechanics; discovery contract). **1 new CONTEXT term** (Model Discovery).
- 6552 → **6617 tests** (+65 new across 4 execution slices + Phase 8 B1 regression, 0 regressions). All mechanisms proven synthetically only (C1 holds; real-repo measurement is future beta work).
- **Inert-until-configured posture:** the Governor is live and recording real recommendations; live model downgrades wait for an operator's `model_tiers.yaml`. `apply_claude_fix` unchanged across all slices.
- Live-data-dependent features (validation-stability measurement, validation-failure-history routing signal, file-criticality routing signal) are **future beta work** — they land when beta's experimentation reaches live-repo dispatch. (rc has no defined scope; everything fixing/scoping/feature is beta.)

---

## [0.2.0-alpha.6] — Economics

### Model Governor (ADR-0022)

- **Tier-selection function.** New `bluei/engine/model_governor.py` recommends which Routing Ladder tier (`tier-0` / `tier-1` / `tier-2` / `escalate`) should handle a Finding the deterministic cascade could not resolve. The sole primary signal is **rule-family deterministic coverage** (seeded Pattern/Recipe/Bundle count for the family + whether the cascade matched). High coverage → `tier-0` (cheap); low/none → `tier-2` (frontier, the coverage gap); zero with `escalate_on_zero_coverage` → `escalate` (consumed by the existing Escalation path).
- **Inert default (alpha.6).** The live call site ships with an **identity default** (`identity_selection` returns `tier-2`, today's behavior). The Governor computes and records a recommendation per Finding but changes no live fix behavior — mirrors the alpha.1 "observability first" pattern. beta.1 swaps identity → `select_tier` via config (policy flip, not code edit).
- **No hardcoded model ids (ADR-0022).** The Governor emits only a tier ordinal — it never resolves a tier to a concrete model id. Tier→model resolution is the backend's job at invocation via model discovery. The module contains zero vendor model-id literals (verified by a source-level test, AC-P1-3). `MODEL_RATES` in `cost_tracker.py` stays as the legacy estimator; the Governor does not touch it.
- **Selection function injected via `RunContext.selection_fn`** (default `identity_selection`), so beta.1's swap is a config change, not a source edit. Threaded through the cycle context alongside `governor_ledger_path` (mirrors `cost_log_path`).
- **Live-path recording.** `pr_cycle._process_one_issue` records a recommendation to `governor_recommendations.jsonl` before each `apply_claude_fix` call, guarded by `governor_ledger_path is not None`. The `apply_claude_fix` invocation, `model_name`, and `cost_tracker.record_invocation` are byte-identical to alpha.5 (identity default records `tier-2`, matching today's `model_name = "claude-sonnet-4"`).
- **`select_tier` is total** over all non-negative asset counts for any `tier_0_min >= tier_1_min >= 1` (Phase 8 hardening — the "defensive else" was reachable with custom thresholds).

### Benchmark Harness (internal dev tool)

- **`bluei/tools/benchmark/`** — a build-time dev tool (mirrors `foundry/`/`graduator/`; NOT imported at runtime) that replays the synthetic Seed Library corpus through the cascade-simulation proxy + the Model Governor, producing a per-rule-family **coverage gap analysis** + **Flywheel Score**. Drives the Deterministic Flywheel improvement loop: gaps identify where to add Patterns, Bundles, or Recipes.
- **Corpus manifest** (`bluei/engine/corpus_manifest.py`) — unifies the three committed seed sources into a deterministic `List[CorpusEntry]`: 38 Golden Bundles (`engine/golden_bundles/`) + 38 seeded Patterns (`engine/seeded_patterns/`) + 54 Recipes (`engine/recipes/built-in/`) = 130 entries across 28 rule families.
- **F3 cascade-simulation proxy** — `cascade_matched` is derived from family-level set-membership (a Pattern or Recipe covering the family exists), NOT the vacuous self-match (a corpus entry's own asset matching its own rule). Pattern/Recipe entries exclude self from the count. Temp-file cascade lookup deferred to beta.1.
- **FlywheelScore** uses the explicit two-rate formula: `(tier2.in - tierN.in)*3000/1000 + (tier2.out - tierN.out)*300/1000` per routed finding (pinned estimate constants; mocked rates). `$ avoided per Finding` under new-vs-old routing (100% tier-2 baseline).
- **`bluei benchmark` CLI** — runs over the committed corpus with default `CoveragePolicy`; emits a markdown dev report. Static analysis only — no model invocation (C1/C2/C3). Reproducible (pinned `MockModelDiscovery`, sorted manifest, `sort_keys=True`).

### User-facing "$ avoided" statistic

- **`routing_savings_usd`** (default `0.0`) added to the `flywheel_ledger` block (`_build_flywheel_ledger`). The report/dashboard surfaces the aggregate "$ avoided = `savings_usd + routing_savings_usd`" in both HTML + markdown sections, with an honest routing-footnote ("active in beta.1"). Under alpha.6's identity default the routing contribution is `$0.00` (no live downgrades); the figure equals existing savings until beta.1. Additive key — old `status.json` loads identically.

### Summary

- **1 new ADR** (0022 — Model Governor locus + inert default + discovery-based model identity, amended post-spec-review to correct the locus from `runner.py:_template_for_backend` to the `apply_claude_fix` call sites).
- **4 new CONTEXT terms** (Model Governor, Routing Ladder, Benchmark Harness, Flywheel Score).
- 6463 → **6552 tests** (+89 new, 0 regressions). All mechanisms proven synthetically only (no live runs before 0.2.0 stable).
- Ships **inert**: the Governor records recommendations but the live fix path is byte-identical to alpha.5. beta.1 flips the default when operators + live runs exist.
- Phase 8 code review: ship-ready (no CRITICAL/HIGH/MEDIUM); R1 (select_tier totalness) fixed; CR-3/4/5 (test-quality hardening) deferred to `docs/plans/REMAINING-WORK.md`.

---

## [0.2.0-alpha.5] — Repo Native

### Taste Atlas (Repo Taste Profile)

- **Framework-matched prompt-context.** New `bluei/engine/repo_taste_loader.py` (`load_repo_taste(framework, language, rule_family=None)`) mirrors the Authoritative Guidelines pattern (ADR-0017) — reads YAML from `bluei/engine/repo_taste/`, matches by `frameworks` + `language` (+ optional `rule_families` for exception entries), returns a formatted `### {topic}\n- {directive}` string injected as a new prompt §6f into `render_claude_fix_prompt`'s generic path. **NOT a governed asset** — prompt-context only, like guidelines.
- **Repo framework at fix site.** New `RunContext.repo_config` (populated once at cycle start via `ConfigManager`) surfaces `RepoConfig.framework` to the per-finding taste loader. Reuses the existing `repo_config` local at `pr_cycle.py:679`.
- **Report surface.** `extract_report_data` gains a `"repo_taste"` key listing applied taste topics.
- **3 seed fixtures** ship: `django.yaml`, `pytest.yaml`, `react.yaml`. The 4 specialized prompt renderers (`xo-max-lines`, `xo-complexity`, `test-coverage-*`, `type-missing-*`) are unchanged — threading taste into them deferred (patch-level).

### Campaign Lab (Learning Objective + Evidence Routing)

- **Learning Objective.** `Campaign` gains an optional `LearningObjective` (target: emergent-rule / pattern-family / recipe). `Campaign.from_dict` reconstructs the nested dataclass (the verified `cls(**payload)` gap). A None-objective campaign behaves exactly as before.
- **Evidence routing via injected consumer** (campaigns→app decoupled). For emergent-rule targets, `CampaignExecutor` invokes an injected `emergent_evidence_consumer` callable (defined in `bluei/app/campaign_evidence.py`, wired at `bin/cmd_campaign.py`). The consumer advances the target rule via `scan_shadow_rules` + `record_shadow_run` AND proposes new rules from successful fix patterns via `propose_rules_from_fix_patterns`. For pattern-family targets, the executor runs Dry Replay (`run_dry_replay`, writes `dry_replay.jsonl`). Mirrors the `fix_runner` injection pattern — `bluei/campaigns/` has zero `bluei.app` imports.
- **Zero governance ApprovalRecord writes** (AC-P2-4). Campaigns write evidence stores only; SPRT evaluates the gathered dry-replay evidence in the normal pr-cycle path. The Governance overlay (ADR-0008) stays operator-controlled.
- **Completion report.** `CampaignExecutor.run` return gains a `learning_report` key (when objective set): method breakdown, assets proven, proposed rules, candidates.
- **fix_runner return widened** additively (`deterministic`/`matched_asset`/`cascade_stage`). `apply_autofix` NOT widened (method granularity used).

### Plugin-Skeleton Generation

- **Build-time generator** (`bluei/tools/graduator/`). `generate_plugin_pack(rule, output_dir)` emits a complete self-contained `DiscoveryPlugin` pack (`plugin.py` + `plugin.yaml` + test scaffold) for a graduated ACTIVE emergent rule. The generated `discover()` embeds the rule's `DetectionPattern` (TEXT/REGEX/STRUCTURAL dispatch); the STRUCTURAL path is self-contained (re-implements the statement-boundary subtree walk + exact hash + fuzzy fallback inline, importing only the public `bluei.engine.structural_hash` API). ACTIVE-only gate (stricter than `promote_rule`). COMPOSITE + non-Python STRUCTURAL refused.
- **Curated worked example:** a synthetic fixture `EmergentRule` (eslint-no-console, REGEX) → `plugins/graduated-eslint/`, committed and loadable by `PluginLoader` unchanged (verified to load without `PYTHONPATH` via the self-contained sys.path hack). The first real self-contained `DiscoveryPlugin` (the existing `plugins/test/` was a canned-finding fixture).

### AST STRUCTURAL Detection (ADR-0021 Fulfillment)

- **`extract_detection_ast(snippet, language)`** — computes a JSON structural fingerprint (`hash`/`nodes`/`operators`/`canonical_snippet`/`language`) from a Python violation snippet; None for non-Python/unparseable. Mirrors `extract_detection_regex` (ADR-0021).
- **`scan_shadow_rules` STRUCTURAL branch** (Python only) — parses the `ast_pattern` JSON blob, walks statement-boundary subtrees (container-skipping, capped at 200/file), matches via exact `compute_structural_hash` then `fuzzy_structural_match ≥ FUZZY_THRESHOLDS` fallback. Mirrors the Pattern-replay lookup + Structural Replay gate (ADR-0019).
- **`measure_false_positives` STRUCTURAL branch** — runs the structural match against `rule.negative_examples`.
- **Both proposers AST-first** for Python (`propose_rules_from_findings`/`propose_rules_from_fix_patterns` now prefer STRUCTURAL with a populated `ast_pattern`, falling back to regex/text). Regex detection stays additive — TEXT/REGEX branches + `extract_detection_regex` unchanged.
- **Python-only** per Phase 1 C2. TS/JS STRUCTURAL + a TS structural hasher deferred to future-cross-cutting (regex detection covers TS meanwhile). Note: `compute_structural_hash` is node-shape-invariant (normalizes identifier names + literal values, distinguishes Name vs Constant).

### Summary

- Zero new ADRs (integration release — every decision wires existing machinery: the prompt-context pattern (ADR-0017), native evidence layers (ADR-0008/0011/0012), build-time generation (ADR-0020), structural primitives (ADR-0019/0021)).
- 6463 tests (+62 from alpha.4 baseline 6401), 0 regressions. All mechanisms proven synthetically only (no live runs before 0.2.0 stable).
- Layering: `bluei/campaigns/executor.py` has zero `bluei.app` imports (decoupled via injected consumer). Pre-existing `planner.py:437` campaigns→app violation (alpha.1) recorded in ROADMAP Future Cross-Cutting Seeds for future cleanup.
- 2 code-review suggestions filed as patch-level follow-ups in `docs/plans/REMAINING-WORK.md` (CR-1 STRUCTURAL recursion guard, CR-2 campaign_evidence double-load).

---

## [0.2.0-alpha.4] — Deterministic Assets

### Structural Replay (ADR-0019)

- **AST-aware Pattern application.** When a Pattern's canonical `before_snippet` doesn't literally match the target file (different variable names, imports, layout), Structural Replay parses both into ASTs, structurally matches with a variable-binding map, derives the AST edit from the before→after delta, and applies the same edit to the matched target subtree. Activates as a fallback inside `PatternReplayCascadeStage` on literal miss — same HIT/MISS/FAILURE evidence path, same SPRT/Dry Replay consumers.
- **Two-stage confidence gate:** Pattern confidence ≥ AUTO_REPLAY (0.9) AND `fuzzy_structural_match` ≥ rule-category threshold AND binding-map completeness = 1.0 (every pattern variable resolved to a target counterpart).
- Python-only in alpha.4; TypeScript Structural Replay deferred.

### Recipe Foundry (ADR-0020)

- **Build-time LLM-authoring pipeline** (`bluei/tools/foundry/`). Consumes seeded Patterns, invokes an LLM via injectable callback to author full Recipe YAML, validates each proposal (strict `parse_recipe` schema + detector oracle), and writes to `recipes/staged/` under policy routing.
- **Policy-driven approval:** Default `gate_open_audit` (build-time) = auto-write + `auto_promote` record. Explicit `gate_closed` = cache YAML in ApprovalRecord's `evidence_snapshot` + `pending_approval` → surfaces in `bluei learn inbox` → `learn approve` → `resume_pending_promotion` writes the YAML.
- **`parse_recipe` refactor:** Split from `load_recipe(path)` so the Foundry can parse LLM-emitted YAML strings without tempfile IO.
- **`resume_pending_promotion`:** Reads cached YAML from `evidence_snapshot`, writes to staged dir on approval.
- Foundry first-run produced **37 canonical seeded-Recipes** covering all detection-only seeded Pattern rules (ruff B/E/F/S/C4/SIM/UP/RUF/N/T/W groups + eslint). Each Recipe was LLM-authored via claude CLI, validated via detector oracle, and committed to `recipes/built-in/`. AC-P2-6 coverage test asserts every seeded Pattern rule has a matching Recipe.

### Rule Hatchery: Detection Extraction + Evidence Hardening (ADR-0021)

- **Regex-based detection extraction.** Replaced the stub mechanism (`search_pattern = linter rule name`) with `extract_detection_regex(snippet, language)`: tokenizes identifiers via AST walk, replaces each with `\w+` capture groups. `propose_rules_from_findings`/`propose_rules_from_fix_patterns` now produce REGEX_PATTERN rules from actual code snippets.
- **`scan_shadow_rules` regex branch.** `DetectionType.REGEX_PATTERN` dispatches to `re.search` with compiled-regex caching alongside the existing TEXT_PATTERN substring path.
- **Rule-owned FP measurement.** New `EmergentRule.negative_examples: List[str]` field. `measure_false_positives(rule)` runs the rule's regex against its own negatives. The existing FP-rate gate (`record_shadow_run` auto-promote at ≤ 0.2) is now fed real data instead of the caller passing zero.
- **Bundle gate dropped.** No bundle links to emergent rules (`asset_ref: null` on all shipped bundles); the two-tier gate was vacuous. FP-rate gate via rule-owned negatives is the sole ACTIVE gate.

### Seeded Patterns Substrate (Slice 0)

- **38 seeded Patterns** populated across 12 rule families (30 Python/ruff + 7 JS/eslint + 1 other) — alpha.3 shipped Bundles but not the parallel Patterns. Deterministic regenerator reads existing bundles, re-validates via linter, produces Patterns without LLM.
- **Broadened packaging gate:** `if parsed.after:` (was `if not has_autofix and after:`). All rules with a fix shape produce BOTH a Bundle and a seeded Pattern — defense-in-depth (Recipe cascade fires first; Pattern is fallback).

### Governance Decision Verbs (ADR-0015 revised)

- **`bluei learn {approve, reject, pause, resume, retire}`** — five cross-asset governance decision verbs that append ApprovalRecords. `learn approve` additionally calls `resume_pending_promotion` for `recipe:` asset_refs. The `learn` namespace now hosts both reads (inbox/status/audit/bundle) and cross-asset governance decisions, per ADR-0015's three-category write split.

### eslint Autofix Wildcard

- **`recipes/built-in/eslint-autofix.yaml`** — command-handler wildcard parallel to `ruff-autofix.yaml`, covering autofixable `eslint-*` rules. RecipeEngine precedence (exact +50 > prefix +30) ensures specific detection-only Recipes win over wildcards.

### ADRs

- **ADR-0019:** Structural Replay lives in the Pattern replay stage with a two-stage confidence gate.
- **ADR-0020:** Recipe Foundry is a build-time LLM-author pipeline; governance approval is policy-driven (refines ADR-0007 runtime/build-time axis).
- **ADR-0021:** Emergent Rule detection uses regex abstraction now, AST STRUCTURAL in alpha.5.
- **ADR-0007 refined:** Distinguishes runtime silent promoters (gate-closed) from build-time curated pipelines (gate-open; human commit IS the approval).
- **ADR-0015 revised:** Three write categories — governance decisions (cross-asset, under `learn`), native lifecycle transitions (stay native), asset-content edits (stay native).

### Testing

- 6,360 tests across 170+ test files. 9 skipped. +65 new tests from alpha.3 baseline (6,295).
- Run via `PYTHONPATH=. .venv/bin/python -m pytest tests/ -q`.

---

## [0.2.0-alpha.3] — Evidence Foundation

Populates the empty alpha.2 substrate with provenance-aware infrastructure, authoritative guidelines, envelope field completion, and a synthesize-then-validate Seed Library pipeline (ADR-0018) shipping 38 validated canonical bundles across Python (ruff) and JavaScript (eslint).

Still pre-release software. Do not use in production.

### Provenance-Aware Mining Infrastructure

- **`open_pattern_store()` factory** — canonical production construction path. Loads product-fixture seeded patterns into the store's in-memory index after construction. Migrated 4 runtime construction sites (cli, emergent, feedback, cascade lookup).
- **`register_asset()` producer interface** — centralized runtime insertion path (dedup + source stamp). Pattern extraction routes through it; establishes the interface for alpha.4's Recipe Foundry and Rule Hatchery.
- **Provenance by storage locus** — product dirs = `authoritative-seed` (ACTIVE bypass); repo-local = `mined` (governance gate). Open vocabulary, additive.

### Envelope Field Completion

- **`imports_touched`** — new import-name visitor (`extract_imports_touched`) preserves real module names (Python + TS/JS). Wired into `pattern_extractor.extract()` and the packaging layer.
- **`validation_commands_passed`** — `_run_baseline_validation` returns `Tuple[bool, List[str]]`; Dry Replay records now carry which checks passed instead of hardcoded `[]`.
- **`rule_family` taxonomy** — `derive_rule_family` helper (ruff-b904 → `ruff-b`; eslint-no-unused-vars → `eslint-no-unused`). Preserves ruff's B/E/F/S/C4 groups as distinct families for per-family calibration.
- **GoldenBundle enrichment** — `imports_touched` + `negative_examples` additive fields.

### Authoritative Guidelines (ADR-0017)

- **Prompt-context guidelines** — PEP 8 naming, OWASP input validation, TypeScript conventions shipped as YAML files under `bluei/engine/authoritative_guidelines/`. Loaded by rule family + language into LLM fix prompts via Directive Seeding. NOT governed assets.
- **`guideline_loader.py`** — runtime loader wired into `render_claude_fix_prompt` via `ClaudeFixRequest.authoritative_guidelines`. Appears in both pr-cycle and refactor-queue LLM prompts.

### SPRT Per-Family Calibration

- **Synthetic calibration harness** — `variations.py` generates structurally-diverse code variations per rule family; `calibrate.py` measures structural-match rates and derives per-family `p_healthy`/`p_broken`. Degenerate distributions fall back to ADR-0012's hand-picked defaults.
- **`_sprt_params` per-family override** — reads `calibration.yaml` inline (no engine→tools import) and overrides `p_healthy`/`p_broken` for non-degenerate families.

### Seed Library — Synthesize-then-Validate (ADR-0018)

- **`ParsedRule` + `package.py`** — source-agnostic packaging layer. Converts structured rule tuples into Golden Bundles + seeded Patterns with provenance `authoritative-seed`. Language-agnostic; accepts tuples from any source.
- **`seeded_pattern_loader.py`** — runtime loader for product-fixture seeded patterns. Called by `open_pattern_store()` factory.
- **`synthesizer.py`** — LLM synthesizer. Takes a Topic (rule code, description, language), generates a canonical before/after/negative candidate via an injectable `llm_callback`. Output is original bluei-owned content.
- **`validator.py`** — linter oracle. Runs ruff/eslint on the candidate's before (must trigger the rule) and after (must be clean). The linter is the oracle, not the source. Auto-captures diagnostic messages and auto-detects `has_autofix` from the linter's fix field.
- **`pipeline.py`** — driver with topic lists for Python (20 ruff topics) and JavaScript (10 eslint topics). Orchestrates synthesize → validate → package.
- **38 validated canonical bundles shipped** — 30 Python (ruff-validated) + 7 JavaScript (eslint-validated) + 1 hand-authored original. All synthesized as original content, verified by the linter oracle (before triggers, after is clean). 5/43 candidates rejected by the oracle — the quality gate working as designed.

2 new ADRs (0017, 0018). Test suite: 6245 → 6295 (+50 tests, all additive).

---

## [0.2.0-alpha.2] — Safe Learning

The safety substrate for learned automation. Governance, evidence collection, fix validation, and statistical demotion — all shipping inert (proven by synthetic tests, unexercised on real data until alpha.3 self-seeding populates the evidence base).

Still pre-release software. Do not use in production.

### Operator Control Plane

- **Event-sourced governance substrate** — `ApprovalRecord` trail (`approval_records.jsonl`) is the single source of truth; Governance State (ACTIVE/PAUSED/RETIRED) is a read-time projection (most-recent-decision-wins). No separate state file. Crash-safe, auditable, no synchronization issues. (ADR-0006, ADR-0008)
- **Per-class policy-driven promotion gate** — `promote_pattern_to_recipe` re-routed through approval gate. Write-producing promotions are gate-closed by default (queue ApprovalRecord, no YAML written); in-place mutations are gate-open-with-audit. Policy file schema with per-asset-class per-transition mode field. (ADR-0007)
- **Cascade-stage consultation layer** — all 4 cascade stages (Pattern, Recipe, AST Transform, Emergent Rule) consult Governance State via per-candidate `is_governance_active` checks. PAUSED/RETIRED assets are skipped. Per-candidate fallthrough for Pattern stage (PAUSED exact match falls through to structural/fuzzy lookup). (ADR-0008)
- **Safe-mode tri-state flag** — `learning.mode` config key (`active` / `audit_only` / `paused`). Ceilings over per-class policy. Paused freezes everything; audit_only forces gate-closed and disables SPRT firing. (ADR-0013)
- **`bluei learn` CLI namespace** — unified read/inbox surface: `learn inbox` (pending approvals), `learn status` (governance + native + SPRT evidence), `learn audit` (full decision history), `learn bundle` (create Golden Validation Bundle from known-good fix). Write-verbs stay native. (ADR-0015)

### Golden Validation Bundles

- **Bundle container + storage** — hybrid filesystem-boundaried: product fixtures (`bluei/engine/golden_bundles/`) ship curated and public; repo state (`repos/<name>/state/golden_bundles/`) is operator-private. Privacy enforced by filesystem layout (bundle validation requires original code, can't be privacy-normalized). (ADR-0009)
- **Minimal forward-compatible schema** — `before`, `after`, `detector_before`, `detector_after`, `validation_command`, metadata. Additive fields (`negative_examples`, `imports_touched`, `validation_commands_passed`, `rule_family` populated) land in alpha.3 without breaking alpha.2 bundles. (ADR-0016)
- **ruff-b904 proof fixture** — first product fixture shipped, validating the substrate end-to-end.
- **Bundle-gated promotion** — Patterns with zero bundle references cannot be promoted to Recipes under gate-closed policy.

### Dry Replay

- **Non-mutating evidence collection** — for matched-but-not-selected Patterns (lookup matched but cascade winner was a different stage), Dry Replay records what the Pattern *would have* done without affecting the live worktree. File-level checkpoint before fix flow → restore original → apply Pattern → validate → record outcome → restore winner. (ADR-0011)
- **Per-cycle cap** — 20 Dry Replay attempts per cycle, oldest-first prioritization. Cap limits attempts (outcome unknown until after expensive validation).
- **`dry_replay.jsonl` sink** — append-only, carries `run_id`, `pattern_id`, `finding_id`, `would_have_outcome` (HIT/MISS/FAILURE). MISS outcomes don't contribute to SPRT.

### SPRT Demotion

- **Two-sided Sequential Probability Ratio Test** — Wald's SPRT replaces hardcoded demotion thresholds. Operator-facing inputs are risk tolerances (α, β, p₀, p₁), not magic counts/rates. Demote when LLR ≥ A; auto-re-promote when LLR ≤ B. Hysteresis is structural (band between boundaries). (ADR-0012)
- **LLR recomputed from durable stores** — `dry_replay.jsonl` outcomes since most recent reset boundary (from `approval_records.jsonl`). No stored accumulator; crash-safe.
- **FAIL is 2.7× more impactful than HIT** — `ln((1-p₁)/(1-p₀))` / `ln(p₁/p₀)` at defaults. No "negative-priority bypass" needed — SPRT weighting handles it.

### Plumbing

- **`run_id` correlation key** — UUID4 per CLI invocation, stamped on `cascade_resolutions.jsonl`, `cost_log.jsonl`, and `dry_replay.jsonl` rows. Enables cross-cycle joins for cumulative features. Additive — old rows lack `run_id`, no backfill. (ADR-0010)
- **Cascade-internal savings** — Pattern/composite replay wins inside the cascade now contribute real $ savings via `cost_tracker` threaded into `CascadeContext`. Previously counts-only ($ = "—").

### ADRs

- 0006: All 4 asset classes (Pattern, Recipe, AST transform, Emergent Rule) governed through unified substrate
- 0007: Policy-driven promotion, split default (write-producing gate-closed, in-place gate-open-audit)
- 0008: Governance State = projection of ApprovalRecord trail (event-sourcing)
- 0009: Hybrid bundle storage, filesystem-boundaried privacy
- 0010: run_id correlation key on ledger sinks
- 0011: Dry Replay scope (matched-but-not-selected, capped) + scratch mechanism (file-level checkpoint)
- 0012: Two-sided SPRT for demotion/re-promotion; PAUSED-only effect; LLR recomputed
- 0013: Safe-mode tri-state flag (active/audit_only/paused)
- 0014: SUPERSEDED (release scoping decision, not architectural)
- 0015: bluei learn namespace (read unified, write native)
- 0016: Bundle schema minimal and forward-compatible

### Testing

- 6,245 tests across 210+ files (+128 from alpha.1). All synthetic — no live cycles run during alpha.2 by design.
- New test files: `test_run_id_plumbing.py`, `test_bundle_loader.py`, `test_governance.py`, `test_cascade_governance.py`, `test_promotion_gate.py`, `test_safe_mode.py`, `test_dry_replay.py`, `test_sprt.py`, `test_learn_cli.py`.

---

## [0.2.0-alpha.1] — Evidence

Flywheel Ledger (deterministic-vs-LLM resolution metrics, cascade-stage counts, honest three-way HIT/MISS/FAILURE replay outcomes, standalone-Pattern-replay $ savings) + Pattern Court Lite (`last_failed_at`/`excluded_paths` envelopes with lookup-layer enforcement, enriched `patterns show`/`list`, `exclude`/`unexclude` producer). Rendered across the `clean` summary, `report` (markdown + HTML), and dashboard. Observability only — no fix-behavior changes.

---

## [0.1.0-beta.1] — Post-alpha hardening

Alpha to beta transition for the 0.1.0 line. Architecture consolidation,
god-module decompositions, and merge-cycle audit closure on top of the
initial pre-release. No new user-facing features; this release is internal
quality work that makes the deterministic fix and review pipelines
maintainable. The deterministic flywheel direction begins in 0.2.0-alpha.1.

Still pre-release software. Do not use in production.

### Architecture

- **Tier 1 architecture cleanup** — ALL items complete: `cycle.py` decomposition (C3), `cli.py` decomposition (C4), `lifecycle` singletons (H4), `orchestrator` 4-module split (S3), `structural_hash` package (S4), `pipeline` phase extraction (S5), `batch_recovery` extraction (S2), observation + autonomous cycle decomposition (rec-16, rec-18).
- **God-module decompositions** — ALL complete: `engine/batch_pr.py` split into `batch_execution` / `batch_grouping` / `batch_pr_creation` / `batch_recovery`; `engine/gh.py` (1222L) converted to the `engine/gh/` package (8 submodules); `review/observation.py` (1150L) split into 5 focused mixins; `review/autonomous.py` mixin-aligned.
- **H5 review→app decoupling** — COMPLETE. `bluei/common/` layer extracted for shared types (`Repo`, `RepoConfig`, `ReviewMode`, `ReviewRun`, `FeedbackEvent`). `review/` no longer imports from `app/`. Zero review→app violations.
- **Engine→app layering** — 4 of 5 violation classes closed. Zero `engine → app` imports in `bluei/engine/` (1 accepted: `mnemo_client.py`, an external dependency). `enforce_architecture.py` runs as a CI gate.

### Behavior fixes

- **Merge-cycle audit closure** — all 21 items from `MERGE_CYCLE_AUDIT.md` fixed: DISMISSED review gate, observation state recovery, review-state race locking, merge-queue detection, HAS_HOOKS handling, worktree reuse validation, loop-count semantic guard, `retry_pending_push` escalation, configurable PR limits, language-aware candidate scanning, inter-PR rate throttling, atomic-write fsync, JSONL rotation, datetime cooldown comparison, `generate_id` entropy, runner finally-block protection.
- **F1 rule_pack wiring** — `select_rule_pack()` wired into onboarding: interactive `_prompt_rule_pack_confirmation` + `--rule-pack` CLI override.
- **Pattern learning fixes** — confidence preservation on insert, `_check_staleness` fallback to `created_at`, `_matches_file_pattern` globstar support.
- **Notifications hardening** — digest severity filter, token masking, dashboard test split.

### Internal

- **State schema reconciliation (Rec 07)** — `StateManager` delegates all shared schemas to canonical engine owners. Engine owns schema; `StateManager` is a path resolver.
- **JSONL primitive consolidation** — `engine/jsonl.py` (`read_jsonl` + `append_jsonl`) replaces 50+ inline reimplementations. All inline JSONL sites migrated.
- **E2E test suite** — 83 tests across 9 domains. Suite now 6,017 tests across 200+ files, all offline and deterministic.

---

## [0.1.0-alpha.1] — Initial Pre-Release

First public pre-release of bluei — an autonomous QA agent for GitHub repositories.

### Core Engine

- **Discovery engine** — scans repos for specks (lint errors, type issues, test gaps, performance smells, doc drift) across 8 plugin languages (Python, TypeScript, Go, Rust, Shell, Markdown, Dockerfile, plus a test fixture plugin).
- **Deterministic fix cascade** — 10-stage pipeline: ruff-fix, ruff-format, pyupgrade, autoflake, isort, recipe engine, pattern replay (structural hashing + fuzzy matching), composite patterns, AST transforms, then LLM fallback.
- **Recipe engine** — staged.yaml and builtin.yaml recipe catalogs classify findings by rule, provide fix strategies with `SAFE`/`CAUTION`/`EXPERIMENTAL` safety labels, and apply deterministic fixes.
- **Tiered validation** — T0 (guaranteed) through T4 (structural) fix confidence tiers drive validation strictness. Auto-rollback on validation failure. Tier escalation for repeatedly-failing rules.
- **Pattern learning** — successful fixes are extracted as reusable `FixPattern` entries (structural hashing, fuzzy matching, cross-language patterns). `SharedPatternLibrary` and `CompositePattern` enable multi-step fix orchestration.
- **Batch PR system** — groups related findings into batched pull requests. Conflict detection prevents overlapping file edits. Failure-aware splitting with recursive retry and crash recovery.
- **PR automation** — `issue-cycle` creates GitHub issues from findings. `pr-cycle` applies fixes and opens PRs. `merge-cycle` handles PR merge/rebase. `rebase-sweep` rebases sibling PRs after merge.
- **Orchestration** — `pipeline.py` ties discovery → issues → fixes → PRs → merge into full sweep. Supports per-phase execution with locking.
- **GitHub integration** — `gh.py` wraps `gh` CLI with retry on transient failures (3 attempts, exponential backoff 1s/2s/4s). Handles issue creation, PR lifecycle, GraphQL live counts, self-merge repo list.

### Autonomous Review

- **Review cycle engine** — GitHub-native review lifecycle with observation, autonomous-review, and remediation modes. 51-method `ReviewCycleEngine` class in `review/cycle.py`.
- **Backend dispatch** — configurable review backend (local, Claude, custom template). Prompt rendering with context assembly, mnemo-augmented context, and candidate signal injection.
- **Publication pipeline** — candidate findings flow through normalization, identity assignment, deduplication, eligibility checks, chunking, and publishing with `PublishStatus` tracking.
- **Feedback learning** — provider-style feedback capture, normalization to `FeedbackEvent` dataclasses, pattern confidence adjustment from review feedback.
- **Safety monitoring** — `MonitoredSafetyState` tracks circuit-breaker status, failure counts, auto-rollback state. Guarded live-review with shadow mode, limited mode, and local-only fallback.
- **Chunking** — `ChunkManifest` supports `FULL_DIFF`, `COMPRESSED`, and `MULTI_PASS` compression modes for LLM context management.

### Application Layer

- **Onboarding** — `bluei init` (interactive wizard) and `bluei onboard` (headless batch). Detects language, framework, build tool, package manager. Generates per-project `config.yaml` from templates.
- **Health engine** — calculates 0-100 vitality score from findings across components. `HealthScore`, `Baseline`, emergent rule inference, category weighting.
- **State management** — `StateManager` persists findings, issues, review runs, feedback events to JSONL state files. Typed wrappers for `ReviewRun` and `FeedbackEvent` dataclasses. Per-repo state isolation.
- **Configuration** — `ConfigManager` handles repo configs, templates, and rule packs. `load_global_config()` bridges workspace-level settings (mnemo, github, report) to the engine without circular imports. Per-repo validation config via `config.yaml`.
- **Registry** — `RepoRegistry` tracks onboarded repos. `RepoConfig` with validation, safety modes, review settings.
- **Dashboard** — read-only observability dashboard generation.
- **Reporting** — `bluei report` generates JSON/HTML reports from state files (`engine/report.py`). PDF reports via `app/report.py`.

### CLI — 20+ Commands

```
bluei init              Register a project (interactive or --path)
bluei onboard           Headless onboarding
bluei scan <name>       Run discovery/issue-cycle scan
bluei clean <name>      Fix specks and open PRs
bluei duster <name>     Dry-run scan — preview without changes
bluei run <name>        Full orchestrated sweep
bluei status <name>     Show agent or project status
bluei health <name>     Show vitality score (0-100)
bluei report <name>     Generate vitality report (JSON/HTML/PDF)
bluei dashboard         Generate observability dashboard
bluei doctor <name>     Run operational diagnostics
bluei secrets <path>    Scan for hardcoded secrets
bluei languages         List installed language packs
bluei preflight <name>  Assess a project before registering
bluei heal <name>       Heal dirty worktrees
bluei ci <name>         Generate GitHub Actions CI workflow
bluei install-hook      Install pre-commit hook
bluei install-cron      Install host cron schedule
bluei patterns          Inspect learned fix patterns
bluei campaign          Plan multi-finding refactor campaigns
bluei emergent          Inspect proposed emergent rules
```

### Plugins & Language Support

- 8 language plugins: `plugins/go/`, `plugins/python/`, `plugins/rust/`, `plugins/typescript/`, `plugins/test/` (fixture), `plugins/shell/`, `plugins/markdown/`, `plugins/dockerfile/`.
- Plugin manifest system (`plugin.yaml`) — declares supported languages, detector rules, detection files, and tool configuration.
- Dual loading architecture: `app/plugins.py` (registry/manifests/health mappings) and `engine/plugin_loader.py` (runtime detection/loading/execution).

### Notifications

- Multi-channel notification framework: Slack (Block Kit), email (SMTP with TLS), webhook, and log file.
- `@register_notifier` decorator pattern for extensibility.
- Rate limiting per-finding (cooldown) and per-channel-URL (hourly cap).
- Env var resolution (`${VAR}`) in notification config with missing-var detection.

### Campaigns

- `CampaignPlanner` groups findings by rule for batch refactoring.
- `CampaignExecutor` manages phased execution (`planning` → `active` → `completed`/`aborted`).
- `CampaignStateManager` persists campaign state and events.

### Refactoring & AST

- **AST engine** — `ast_engine/` with `matcher.py`, `transformer.py`, `context.py`, `cascade.py`. Supports Python AST transforms (visit, replace, insert). TypeScript parser via `ts_parser.py`.
- **Refactor queue** — `refactor_queue.py` manages queued refactor work items with status tracking.
- **Reforge** — `reforge.py` classifies findings (`SIMPLE_FIX`, `REFACTOR_CLASS`, `CLAUDE_FIX`, `LARGE_FILE`). Size safety gates prevent auto-fix on files beyond limits.

### Mnemo Integration

- Cross-finding context recall via `mnemo_client.py` — pattern search, file relevance, call-graph analysis, dependency tracking.
- Recall-augmented fix prompts and review context assembly.
- Configurable limits via `config.yaml` (`mnemo.max_patterns`, `mnemo.max_chars`, etc.).

### Data Models

- **Unified `Finding` model** — single dataclass with 17 fields (`finding_id`, `repo`, `path`, `line`, `rule`, `snippet`, `confidence`, `safe_to_autofix`, `quick_win`, `category`, `language`, `refactor_class`, `refactor_phase`, `fix_attempts`, `last_fix_error`, `last_fix_at`, `fix_success`).
- **Enums** — `FixStatus`, `FixMethod`, `FixEngine`, `FixTier`, `BatchSeverity`, `BatchGroupBy`, `BatchStatus`, `ReviewMode`, `LiveRolloutMode`, `PublishStatus`, `FindingSource`, `FindingActionability`, `FindingSeverity`, `FeedbackSentiment`, `FeedbackSource`, `LearnedRuleStatus`, `ReviewRunStatus`.
- **Dataclasses** — `FixResult`, `BatchRule`, `BatchGroup`, `TieredValidationResult`, `ReviewCycleResult`, `PRSnapshot` (TypedDict), `ReviewComment` (TypedDict), `ReviewRecord` (TypedDict), `RemediationPlan` (TypedDict), `ReviewFinding`, `ReviewSummary`, `ReviewRun`, `FeedbackEvent`, `MonitoredSafetyState`, `Repo`, `RepoConfig`, `Run`.
- **Exception hierarchy** — `BlueiError` base + `GitHubAPIError`, `FixEngineError`, `WorktreeError`, `StateCorruptionError`, `ConfigurationError`.

### Testing

- 5,281 tests across 170+ test files. 9 skipped. Shared fixtures in `conftest.py` (`make_finding`, `git_repo`, `git_commit_all`).
- Run via `PYTHONPATH=. python -m pytest tests/ -q`. Bootstrap with `./scripts/bootstrap.sh`.

### Distribution

- **PyPI** — `pyproject.toml` with setuptools build, Python 3.11+, entry point `bluei = bluei.__main__:run`. Optional `[dev]` (pytest) and `[ast]` (tree-sitter) extras.
- **npm** — `package.json` for npm distribution (`npx bluei`). Wraps Python binary.
- **Install script** — `curl -fsSL https://bluei.dev/install.sh | bash`.

### License

- AGPL-3.0-or-later. Contributor CLA in `CLA.md`. See `OPEN_SOURCE_POLICY.md`, `TRADEMARK.md`, and `CONTRIBUTING.md` for full terms.
