<!-- CATEGORY: reference -->

# CLI Reference

## Overview

`bluei` is the command-line interface for the autonomous QA agent. The entry point is
`bin/bluei` (a Python shebang wrapper), which delegates to `bin/bluei.py` — the CLI
dispatcher. The dispatcher handles venv bootstrapping, command parsing, help text
rendering, and dispatch to the canonical `bluei` app and engine modules.

**Invocation chain:**

```
bin/bluei (bash shebang)
  → bin/bluei.py (CLI dispatcher — ~27 commands)
    → bluei/app/ (runner, config, health, registry, etc.)
      → bluei/engine/ (execution engine)
        → repo worktrees / GitHub / linters / LLM fixers
```

The dispatcher auto-bootstraps the `.venv/` on first run and validates argument
shapes before handing off to the engine via `subprocess`. Commands follow one of
four invocation patterns:

| Pattern | Example commands | How they pass arguments |
|---------|-----------------|------------------------|
| Zero-arg | `init`, `install`, `update`, `dashboard`, `languages` | Handled inline or dispatched to engine |
| Named-project | `scan`, `clean`, `duster`, `run`, `health`, `report`, `ci`, `install-hook`, `install-cron`, `fix-preview`, `patches` | Positional `<name>` + flags forwarded to engine |
| Named-argument | `onboard`, `preflight`, `heal`, `patterns`, `campaign`, `emergent`, `lesson`, `upgrade-config` | Uses `--repo`, `--mode`, etc. |
| Path | `secrets` | Positional `<path>` argument |

---

## Command Index

All 31 commands sorted alphabetically:

| # | Command | Description |
|---|---------|-------------|
| 1 | `benchmark` | Run the dev Benchmark Harness over the Seed Library corpus (coverage gap analysis + Flywheel Score) |
| 2 | `campaign` | Plan and execute multi-finding refactor campaigns |
| 3 | `ci` | Generate GitHub Actions CI workflow |
| 4 | `clean` | Fix specks and open pull requests |
| 5 | `dashboard` | Generate a read-only observability dashboard |
| 6 | `doctor` | Run operational checks/diagnostics |
| 7 | `duster` | Dry-run scan — preview specks, no changes |
| 8 | `emergent` | Inspect and manage proposed emergent rules |
| 9 | `fix-preview` | Produce a local patch artifact for the F401 Ruff rule (no run, no PR) |
| 10 | `heal` | Heal dirty worktrees from transient artifacts |
| 11 | `health` | Show vitality score (0–100) |
| 12 | `help` | Show help for a command or overview |
| 13 | `init` | Register a project (interactive or `--path`) |
| 14 | `install` | Print installation/setup instructions |
| 15 | `install-cron` | Install host cron schedule for project cycles |
| 16 | `install-hook` | Install pre-commit hook |
| 17 | `languages` | List installed language packs and rules |
| 18 | `learn` | Inspect governance state, pending approvals, and create Golden Validation Bundles |
| 19 | `lesson` | Inspect and manage per-repo lesson entries |
| 20 | `onboard` | Headless onboarding for a new project |
| 21 | `patches` | List, apply or discard retained repair patches (dry-run by default) |
| 22 | `patterns` | Inspect and manage learned fix patterns |
| 23 | `preflight` | Assess a project before registering |
| 24 | `report` | Generate a vitality report (PDF by default) |
| 25 | `run` | Run full orchestrated sweep (scan → clean → verify) |
| 26 | `scan` | Run discovery/issue-cycle scan on a project |
| 27 | `secrets` | Scan for hardcoded secrets |
| 28 | `status` | Show agent or project status |
| 29 | `update` | Self-update to the latest version |
| 30 | `upgrade-config` | Upgrade repo configuration to latest schema |
| 31 | `version` | Print version info (`--version` or `-v` flag) |

> **Alias:** `setup` is an alias for `install`.

---

## Per-Command Reference

### `benchmark`

Run the dev Benchmark Harness over the committed Seed Library corpus. Replays
Golden Bundles + seeded Patterns + Recipes through the cascade-simulation
proxy and the Model Governor, producing a per-rule-family coverage gap
analysis + Flywheel Score. **Internal dev tool** — not user-facing; drives the
Deterministic Flywheel improvement loop (gaps identify where to add Patterns,
Recipes, or Bundles). Static analysis only — no model invocation.

**Syntax:**

```
bluei benchmark [options]
```

**Flags:**

| Flag | Description |
|------|-------------|
| `--output <path>` | Write the report to a file (markdown) instead of stdout |
| `--policy <yaml>` | Override the default `CoveragePolicy` thresholds |

**Output:** a per-rule-family table (deterministic-resolved / Governor-reached /
tier distribution / gap flag) + a Flywheel Score breakdown ($ avoided per
Finding under new-vs-old routing via mocked rates). Reproducible across runs.

> See ADR-0022 (Model Governor) + CONTEXT.md "Benchmark Harness" / "Flywheel Score".

---

### 1. `campaign`

Plan and execute multi-finding refactor campaigns. Campaigns group related
findings into ordered phases so larger cleanup work can be planned, reviewed,
paused, resumed, or aborted.

**Syntax:**

```
bluei campaign <subcommand> --repo <name> [options]
```

**Subcommands:**

| Subcommand | Description |
|------------|-------------|
| `plan` | Read current findings and print an ordered campaign plan |
| `list` | List saved campaign plans |
| `status <id>` | Show a saved campaign plan with progress and recovery report |
| `events <id>` | Show recent campaign event history |
| `run <id>` | Walk or guardedly execute a saved plan (refuses on recovery inconsistencies) |
| `pause <id>` | Pause a saved campaign plan |
| `resume <id>` | Resume a paused campaign plan (refuses on recovery inconsistencies) |
| `abort <id>` | Abort a saved campaign plan |

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--repo <name>` | string | *(required)* | Repository name |
| `--rules <a,b,c>` | string | — | Comma-separated rule IDs to include (plan) |
| `--paths <glob[,...]>` | string | — | Comma-separated path globs to include (plan) |
| `--strategy <name>` | string | `rule_based` | Planning strategy (plan) |
| `--save` | flag | — | Persist a generated plan to state/campaigns |
| `--dry-run` | flag | — | Required for campaign run (no mutations) |
| `--allow-mutate` | flag | — | Allow real campaign fix execution |
| `--worktree <dir>` | string | — | Worktree path required with `--allow-mutate` |
| `--reason <text>` | string | — | Operator reason for pause/abort |
| `--limit <n>` | int | `20` | Number of recent events to show |
| `--state-root <dir>` | string | — | Override repos state root for tests/tools |

**Examples:**

```bash
# Plan a campaign for specific rules
bluei campaign plan --repo my-app --rules type-explicit-any --paths "src/api/**"

# Save and later dry-run
bluei campaign plan --repo my-app --rules type-explicit-any --save
bluei campaign run camp-20260518-abc123 --repo my-app --dry-run

# Live execution with worktree
bluei campaign run camp-20260518-abc123 --repo my-app --allow-mutate --worktree /tmp/wt

# Lifecycle management
bluei campaign pause camp-20260518-abc123 --repo my-app --reason "manual review"
bluei campaign resume camp-20260518-abc123 --repo my-app
bluei campaign abort camp-20260518-abc123 --repo my-app --reason "scope changed"
```

**Startup reconciliation:** `status`, `resume`, and `run` (both `--dry-run` and
`--allow-mutate`) reconcile persisted campaign state via `reconcile_campaign`.
It checks for a symlinked `events.jsonl` (live or dangling; never read or
written through, reported as `events log is a symlink`), patch files under
`patches/` not referenced by any `finding.fixed` event for a phase with saved
`findings_fixed > 0` (including symlinks and a non-directory or dangling
`patches/` path), `missing_patches` (`finding.fixed` events for saved fixed
phases whose `patch` is empty/non-string, missing, non-regular, or resolves
outside `patches/`), torn/non-dict/invalid-UTF-8 lines in `events.jsonl` (split
on `\n` only, counted and warned, never rewritten), phases recorded fixed or
completed in `campaign.json` whose `finding.fixed` or `phase.completed` events
are missing, and `excess_finding_fixed_events` (phases where observed
`finding.fixed` events exceed `phase.findings_fixed`). Nothing is deleted,
moved, or invented. `status` is read-only (`record_event=False`): it reads and
prints the real last lifecycle event (skipping trailing `recovery.identified`
records; omitting `Last event:` when `events.jsonl` is a symlink; printing
`(event log unreadable)` on invalid UTF-8), prints the report, writes nothing,
and exits `0`. `status` skips reconciliation and writes nothing with `Recovery:
skipped (campaign lock held)` when `campaign.lock` exists. `resume` and `run`
share the `campaign_lock` context manager (`O_CREAT | O_EXCL` on
`campaign.lock`): `resume` holds the lock across reconciliation and the resume
save (refusing with exit `2` and `campaign is already running (lock held);
resume refused` when already held), and `run` reconciles inside
`CampaignExecutor.run()` under the lock, raising `CampaignRecoveryError` and
releasing the lock on hard inconsistencies. When `resume` or `run` finds
inconsistencies, a deduplicated `recovery.identified` event is appended (unless
`events.jsonl` is a symlink, in which case a warning is logged and nothing is
written) and the command refuses before mutating state with exit code `2` and
the refusal reason plus report on stderr. `OSError` reading a non-symlink
`events.jsonl` (including a directory or permission error) exits `1` with
`bluei: campaign recovery failed: ...`.

**Exit codes:** `0` (success), `1` (error/invalid args/unreadable event log), `2` (campaign aborted — no matching findings; `resume` with `campaign.lock` held; or `resume`/`run` refused due to recovery inconsistencies including a symlinked `events.jsonl`)

---

### 2. `ci`

Generate a GitHub Actions CI workflow (`.github/workflows/bluei.yml`).

**Syntax:**

```
bluei ci <project-name> [--force]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--force` | flag | — | Overwrite existing workflow file |

> Any additional flags are passed through to the engine.

**Example:**

```bash
bluei ci my-project > .github/workflows/bluei.yml
bluei ci my-project --force
```

**Exit codes:** `0` (success), `1` (error)

---

### 3. `clean`

Fix specks and open pull requests. Creates issues AND opens PRs with automated
fixes. (Contrast with `scan` which only creates issues.)

**Syntax:**

```
bluei clean <project-name> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--fix-engine <engine>` | string | `auto` | Fix engine: `auto`, `deterministic`, `claude`, `opencode` |

> Additional flags are passed through to the engine.

**Engine mapping:** `clean` dispatches to the engine as `run --repo <name> --phase pr-cycle --no-dry-run`.

> **Batch execution:** grouping is opt-in via `--batch-pr-enabled` (off by default). Batches require configured execution-qualified checks, aggregate diff limits and closure of every member before retaining a patch or creating a PR. Local runs retain one shared patch, leave source issues open, and count no PRs; missing acceptance inputs still refuse. An explicit deterministic engine never invokes a model fallback. `--no-batch-pr` keeps sequential single-finding processing.

**Examples:**

```bash
bluei clean my-app
bluei clean my-app --fix-engine claude
```

**Exit codes:** `0` (success), `1` (error or missing project name)

---

### 4. `dashboard`

Generate a read-only, self-contained observability dashboard from repo state.
Does not collect new data or run fixes.

**Syntax:**

```
bluei dashboard [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--repo <name>` | string | — | Limit dashboard data to one repo |
| `--format <fmt>` | string | `html` | Output format: `html` or `json` |
| `--output, -o <path>` | string | `bluei-dashboard.{ext}` | Output file path |
| `--state-root <dir>` | string | — | Override repos state root for tests/tools |
| `--open` | flag | — | Open the dashboard in the default browser after writing |
| `--watch` | flag | — | Regenerate on interval (with `--interval=<n>`, default 30s) |

**Examples:**

```bash
bluei dashboard
bluei dashboard --repo my-app -o dashboard.html
bluei dashboard --format json -o data.json
bluei dashboard --open --watch --interval=60
```

**Exit codes:** `0` (success), `1` (error)

---

### 5. `doctor`

Run operational diagnostics on a project or the whole agent. Checks
configuration, dependencies, tool availability, and more.

**Syntax:**

```
bluei doctor [<project-name>] [options]
```

**Examples:**

```bash
bluei doctor              # Check all projects
bluei doctor my-app       # Check a specific project
```

**Exit codes:** `0` (success), `1` (error)

---

### 6. `duster`

A duster is a gentle, non-destructive way to remove dust. Scans the project for
specks and reports what it finds without creating any issues, PRs, or making any
changes. Equivalent to `scan` with `--dry-run`.

**Syntax:**

```
bluei duster <project-name>
```

**Engine mapping:** `run --repo <name> --phase issue-cycle --dry-run`.

**Example:**

```bash
bluei duster my-app
```

Each detector reports `ran`, `skipped`, `unavailable`, or `failed` with its count and reason. Missing tools, interrupted execution, and scans where no detector ran are incomplete, not clean zero-finding results. Partial findings remain visible, but incomplete scans do not improve health or verify existing issues as resolved. Discovery does not install missing tools or generate coverage by executing project tests. Repository-local tool executables are not trusted automatically: use externally installed tools, or explicitly set `BLUEI_TRUST_REPOSITORY_TOOLS=1` only for a repository whose executable dependencies and configuration you trust. XO requires this opt-in even with an external executable because its normal invocation loads repository JavaScript configuration. Selected executable paths are pinned before the child changes directory. This opt-in runs repository-controlled code; it is not a sandbox.

**Exit codes:** `0` (completed scan), `1` (incomplete scan, error, or missing project name)

---

### 7. `emergent`

Inspect and manage emergent rules — detection rules that bluei has proposed from
observing repeated findings and fix pattern successes. Rules progress through a
lifecycle: `proposed → validated → candidate → tentative → active`.

**Syntax:**

```
bluei emergent <subcommand> --repo <name> [options]
```

**Subcommands:**

| Subcommand | Description |
|------------|-------------|
| `propose` | Create/update proposed rules from current findings or fix patterns |
| `validate` | Promote safe proposals to candidates, rejecting those covered by built-ins |
| `scan` | Run candidate/tentative/active rules in shadow mode against a worktree |
| `discover` | Write findings from active emergent rules into repo state |
| `shadow <id>` | Record manual shadow-mode evidence for a candidate |
| `approve <id>` | Manually approve a rule to active status |
| `reject <id>` | Reject a rule proposal or candidate |
| `retire <id>` | Retire a rule without deleting its evidence |
| `promote <id>` | Retire an emergent rule and write it as a hand-authored plugin |
| `gc` | Retire stale rules (old active or proposed) |
| `list` | List proposed emergent rules |
| `show <id>` | Show full rule details |

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--repo <name>` | string | *(required)* | Repository name |
| `--min-observations <n>` | int | `5` | Minimum repeated findings before proposal |
| `--from-patterns` | flag | — | Propose from successful fix patterns instead of findings |
| `--min-success-count <n>` | int | `5` | Minimum fix pattern successes before proposal |
| `--run-id <id>` | string | `manual` | Evidence run identifier |
| `--worktree <path>` | string | — | Worktree path for shadow scanning/discovery |
| `--reason <text>` | string | — | Lifecycle transition reason |
| `--matches <n>` | int | `0` | Shadow matches observed |
| `--false-positives <n>` | int | `0` | Shadow matches judged false-positive |
| `--min-shadow-runs <n>` | int | `3` | Shadow runs before active/rejected decision |
| `--plugin-dir <dir>` | string | — | Plugin directory for promote (writes plugin.yaml) |
| `--state-root <dir>` | string | — | Override repos state root for tests/tools |

**Examples:**

```bash
# Propose rules from repeated findings
bluei emergent propose --repo my-app --min-observations 5

# Propose from successful fix patterns
bluei emergent propose --repo my-app --from-patterns --min-success-count 5

# Validate proposals and shadow-scan
bluei emergent validate --repo my-app
bluei emergent scan --repo my-app --worktree /tmp/wt

# Manual shadow evidence
bluei emergent shadow er-abc123 --repo my-app --matches 12 --false-positives 0

# Approve and promote to plugin
bluei emergent approve er-abc123 --repo my-app
bluei emergent promote er-abc123 --repo my-app --plugin-dir plugins/python/

# Garbage-collect stale rules
bluei emergent gc --repo my-app
```

**Exit codes:** `0` (success), `1` (error/invalid args)

---

### 8. `fix-preview`

Produce a local, inspectable patch artifact for the F401 (unused-import)
Ruff rule on ONE tracked regular Python file of a registered project — the
bounded first-run proof from `docs/plans/FIRST-RUN-READINESS.md`. Nothing is
committed, pushed, PR'd, or written to agent state (no run-state,
learned-state, or workspace-initialization writes); no LLM is invoked; the
source checkout is only read (it must be clean and committed). Like every
named-project command, `fix-preview` requires a project name; omitting it
prints a usage error and exits `1` (CLI-wide convention).

Isolation mechanics (exact, not a sandbox claim):

- Only six read-only git commands touch the source (toplevel, HEAD,
  `status --porcelain`, one `ls-files -s -z`, and two `rev-parse`
  resolutions of the git/common directories used to keep the output
  directory out of git metadata), each with every inherited
  `GIT_*` environment variable dropped and `-c core.hooksPath= -c
  core.fsmonitor=false` overrides, so no user/repo-configured hook, filter,
  or fsmonitor command can execute.
- The fix runs in a disposable `git clone --local --no-hardlinks
  --template=<empty dir>` — a local object-database copy with no transport
  (no upload-pack), no hooks directory, and no repo-local config beyond the
  fresh clone defaults. The clone HEAD is explicitly pinned with
  `checkout --detach <baseline HEAD>` and verified against the captured sha
  (a command-sanity check). The patch baseline is the captured commit: the
  source may move concurrently without changing what is patched — no source
  lock is taken or needed.
- Discovery runs inside the clone over the explicitly listed tracked
  regular `*.py` files only (NUL-parsed, so unusual/non-ASCII names work;
  tracked symlinks and submodules are not candidates). Tracked candidates
  with non-UTF-8 filenames are rejected before any tool runs (Ruff reports
  such names lossily, which would silently drop them from discovery), and
  every candidate's checked-out content must be valid UTF-8 before Ruff
  reads anything — Ruff exits 0 with empty JSON and a `Failed to lint`
  warning for files it cannot decode (e.g. a Latin-1 coding cookie or a
  `working-tree-encoding=UTF-16` working tree), so even one undecodable
  file fails the run as a `tool_error` instead of shrinking discovery into
  a false clean result.
- git and Ruff are resolved to absolute executable paths before the clone
  exists (relative PATH entries are rejected), and every child PATH is
  stripped of relative/empty entries — a bare tool name can never resolve
  against the clone's directory, so a tracked `git`/`ruff` file cannot be
  executed as a tool.
- The fixed tool invocation is `ruff check --isolated --no-cache --fix
  --no-unsafe-fixes --select F401 -- <one tracked file>` (`--isolated`
  ignores the target repo's own Ruff configuration). The diff is taken with
  `git diff --no-ext-diff --no-textconv`, captured as raw bytes, and
  persisted before the temporary clone is removed. If an artifact cannot be
  written the run exits non-zero and retains the clone as recovery
  evidence. The rule is validated against a static allowlist (F401 only in
  this first proof) before any tool runs.

**Syntax:**

```
bluei fix-preview <project> --rule F401 --output-dir <new-dir>
```

**Flags:**

| Flag | Description |
|------|-------------|
| `--rule F401` | Required. Only F401 (unused-import) is supported |
| `--output-dir <new-dir>` | Required. Must not exist, and must be outside the source worktree AND its git metadata (the git-dir and common-dir — for a linked worktree the shared `.git` lives outside the worktree root) |

The `--repo <name>` alias works like the positional `<project>` form.
Flags from other commands (`--live`, `--fix-engine`, `--dry-run`, `--phase`)
are rejected — this path is local-patch-only by design.

**Output:** `fix.patch` (unified diff of the single-file fix) and
`report.json` (status, baseline HEAD, Ruff version, rule, target file,
validation results, and zero-counts for LLM/PR/remote activity). Only one
file is ever fixed per invocation, even when multiple files carry the rule.
`report.json` is written atomically; the atomic-write helper may briefly
leave a `report.json.lock` sidecar next to it in the output directory
(it is not part of the artifact contract).

**Statuses:** `patch_produced`, `no_findings` (including when findings exist
only behind tracked symlinks — they are not candidates), `no_safe_fix`
(findings exist but no safe fix applies — unsafe fixes are never shipped),
`validation_failed` (Ruff re-check or AST compile failed — no patch
shipped), `tool_error` (tool failure or timeout — also when any tracked
candidate has content Ruff cannot decode, e.g. Latin-1 or UTF-16; the run
exits non-zero instead of reporting a shrunken "clean" result),
`artifact_write_failed` (the temporary clone is
retained as recovery evidence; its path is printed to stderr and stored in
the report).

**Exit codes:**

| Code | Meaning |
|------|---------|
| `0` | patch produced, or verified no-op (`no_findings` / `no_safe_fix`) |
| `1` | tool failure (including timeout and undecodable file content), validation failure, or artifact/report write failure — also a missing project name (named-project convention) |
| `2` | precondition rejected (dirty repo, unregistered project, malformed/unsupported rule, existing or in-repo/in-git-metadata output dir, no ruff on PATH, submodules, >5000 tracked Python files, tracked Python filenames that are not valid UTF-8) |

**Example:**

```
bluei fix-preview my-app --rule F401 --output-dir /tmp/my-app-f401-preview
```

> Boundary: trusted fixed tool on trusted code, not a sandbox and not a
> general run mode. Validation is Ruff re-check plus AST compile (no
> execution) — no recipes, plugins, dynamic discovery, batching, or
> publishing.

---

### 9. `heal`

Heal a dirty worktree caused by transient artifacts (pycache, lock files, stale
worktrees). By default runs as a dry-run — add `--no-dry-run` to actually heal.

**Syntax:**

```
bluei heal --repo <path> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--no-dry-run` | flag | — | Actually heal (default: dry-run only) |
| `--remove-artifacts` | flag | — | Also remove transient artifact directory/files |

**Examples:**

```bash
bluei heal --repo my-app                  # Dry-run preview
bluei heal --repo my-app --no-dry-run      # Execute healing
bluei heal --repo my-app --no-dry-run --remove-artifacts
```

**Exit codes:** `0` (success), `1` (error)

---

### 10. `health`

Show the vitality score (0–100) for a project.

**Syntax:**

```
bluei health <project-name> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--days <n>` | int | `30` | Days of history |
| `--format <fmt>` | string | `text` | Output format: `text` or `whatsapp` |

> Additional flags are passed through to the engine.

**Examples:**

```bash
bluei health my-app
bluei health my-app --days 7
bluei health my-app --format whatsapp
```

**Exit codes:** `0` (success), `1` (error or missing project name)

---

### 11. `help`

Show help text.

**Syntax:**

```
bluei help [<command>]
bluei <command> --help
bluei <command> -h
```

**Example:**

```bash
bluei help
bluei help scan
bluei campaign --help
```

**Exit codes:** `0` (always)

---

### 12. `init`

Register a project with bluei. When run without `--path`, launches an
interactive first-run wizard. With `--path`, performs quick auto-registration:
auto-detects git remote, language, prompts for care level, and registers in the
local registry.

**Syntax:**

```
bluei init [--path <dir>] [--name <name>]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--path, -p <dir>` | string | cwd | Path to a git project |
| `--name, -n <name>` | string | dir name | Custom project name |

**Care levels (interactive prompt):**

| Choice | Mode | Behavior |
|--------|------|----------|
| 1 | Watch only | Dry-run only, no GitHub interaction |
| 2 | Note only | Creates issues, no PRs |
| 3 | Offer fixes | Issues + PRs, no auto-merge |
| 4 | Full care | Full autonomy: issues, PRs, merges |

**Examples:**

```bash
bluei init                          # Interactive wizard
bluei init --path ~/my-project      # Quick auto-registration
bluei init -p . -n my-app           # Register cwd with custom name
```

**Exit codes:** `0` (success), `1` (error — path not found, registration failure)

---

### 13. `install`

Print installation/setup instructions.

**Syntax:**

```
bluei install
bluei setup     # alias
```

**Exit codes:** `0` (always)

---

### 14. `install-cron`

Install host cron schedule for project cycle automation. Sets up crontab entries
for issue-cycle, PR-cycle, review-cycle, and merge-cycle.

**Syntax:**

```
bluei install-cron <project-name> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--issue-schedule <cron>` | string | `0 */4 * * *` | Issue cycle schedule |
| `--pr-schedule <cron>` | string | `0 */6 * * *` | PR cycle schedule |
| `--review-schedule <cron>` | string | `30 * * * *` | Review cycle schedule |
| `--merge-schedule <cron>` | string | `0 6,18 * * *` | Merge cycle schedule |

> Additional flags are passed through to the engine.

**Example:**

```bash
bluei install-cron my-app
bluei install-cron my-app --issue-schedule "0 */2 * * *"
```

**Exit codes:** `0` (success), `1` (error or missing project name)

---

### 15. `install-hook`

Install a pre-commit hook that runs `bluei duster` on every commit.

**Syntax:**

```
bluei install-hook <project-name> [--force]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--force` | flag | — | Overwrite existing hook |

> Additional flags are passed through to the engine.

**Example:**

```bash
bluei install-hook my-app
bluei install-hook my-app --force
```

**Exit codes:** `0` (success), `1` (error or missing project name)

---

### 16. `languages`

List installed language packs and their declared detector rules. Each pack shows
its supported languages, rule count, and per-rule metadata (category, confidence,
autofix capability).

**Syntax:**

```
bluei languages
```

**Example output:**

```
go [go] 15 rule(s)
  S1000 category=simplify confidence=0.90 autofix=False
  SA4006 category=bug confidence=0.85 autofix=False
python [python] 23 rule(s)
  B004 category=bug confidence=0.75 autofix=False
  ...
```

**Exit codes:** `0` (success)

---

### 17. `learn`

Inspect governance state, pending approvals, decision history, and create Golden Validation Bundles from known-good fixes. The unified read/inbox surface for the Operator Control Plane. Write-verbs (pause, resume, retire) stay in their native namespaces (`patterns`, `emergent`).

**Syntax:**

```
bluei learn <subcommand> [options]
```

**Subcommands:**

| Subcommand | Description |
|------------|-------------|
| `inbox [--repo <name>]` | List pending governance approvals (assets awaiting operator decision) |
| `status <asset_ref> [--repo <name>]` | Show governance state, native state, and recent SPRT evidence for a Governed Asset |
| `audit <asset_ref> [--repo <name>]` | Show full decision history (all ApprovalRecords) for a Governed Asset |
| `bundle <pattern_id> --worktree <path> --from-finding <finding_id> [--repo <name>]` | Create a Golden Validation Bundle from a known-good fix in a worktree |

**Asset Reference format:** `<class>:<id>` — e.g., `pattern:fp-a1b2c3d4`, `recipe:auto-ruff-b904-...`, `transform:python-ruff-F401`, `emergent_rule:er-abc123`.

**Examples:**

```bash
# Check for pending promotions
bluei learn inbox --repo my-project

# Inspect a Pattern's governance state + SPRT evidence
bluei learn status pattern:fp-a1b2c3d4 --repo my-project

# Full audit trail for a Recipe
bluei learn audit recipe:auto-ruff-b904-a1b2c3d4 --repo my-project

# Create a bundle from a successful fix
bluei learn bundle fp-a1b2c3d4 --worktree /path/to/worktree --from-finding f-001 --repo my-project
```

**Exit codes:** 0 success, 1 not found / error, 2 missing required arguments.

---

### 18. `lesson`

Inspect and manage per-repo lesson entries that feed the fix feedback loop.
Lessons record what broke, what changed, and what worked for cross-finding hints.

**Syntax:**

```
bluei lesson <subcommand> --repo <name> [options]
```

**Subcommands:**

| Subcommand | Description |
|------------|-------------|
| `add` | Write a manual lesson entry (cross-finding hint) |
| `list` | List recent lessons, optionally filtered by rule |
| `show <id>` | Show lesson entries for a specific finding_id |

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--repo <name>` | string | *(required)* | Repository name |
| `--broke <text>` | string | — | What broke or failed (add) |
| `--changed <text>` | string | — | What was changed successfully (add) |
| `--worked <text>` | string | — | What worked or was accomplished (add) |
| `--finding-id <id>` | string | — | Tag entry with a specific finding_id (add) |
| `--rule <rule>` | string | — | Filter by rule name (list) |
| `--limit <n>` | int | `20` | Number of entries to show (list) |

**Examples:**

```bash
bluei lesson add --repo my-app --broke "ruff-b904 bare raises need from AppError(...)"
bluei lesson add --repo my-app --changed "disable xo-complexity for legacy files"
bluei lesson list --repo my-app --rule ruff-b904
bluei lesson show abc123def --repo my-app
```

**Exit codes:** `0` (success), `1` (error/invalid args)

---

### 19. `onboard`

Headless onboarding for an existing local project. Registers the repo with
custom care level and profile without interactive prompts.

**Syntax:**

```
bluei onboard --repo <path> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--name <name>` | string | dir name | Custom project name |
| `--language <lang>` | string | auto-detect | Force language detection |
| `--mode <mode>` | string | — | Care level: `watch-only`, `note-only`, `offer-fixes`, `full-care` |
| `--profile <profile>` | string | — | Care style: `conservative`, `balanced`, `aggressive` |
| `--skip-baseline` | flag | — | Skip starting point capture |
| `--allow-dirty-worktree` | flag | — | Allow onboarding with dirty working tree |

> Additional flags are passed through to the engine.

**Example:**

```bash
bluei onboard --repo ~/my-project --mode watch-only --profile conservative
```

**Exit codes:** `0` (success), `1` (error)

---

### 20. `patches`

An ordinary local or dry-run repair that passes the acceptance gate keeps its
verified diff as a **retained patch** (`local-fix-*.patch`, or `selected-fix-*`
for an explicitly selected attempt, or one `batch-fix-*` shared by every
member of a batch) under the repository's state directory instead of opening
a PR; the registered checkout is untouched and the source issue stays open
with the patch pointer. `patches` lists those patches and applies or discards
one of them. Both verbs default to a dry run; nothing mutates without
`--no-dry-run`. There is no `--force`.

**Syntax:**

```
bluei patches <project> list [--json]
bluei patches <project> apply <issue-id|finding-id|patch-name> [--no-dry-run]
bluei patches <project> discard <issue-id|finding-id|patch-name> [--no-dry-run] [--reason <text>]
```

The `--repo <name>` alias works like the positional `<project>` form. Flags
from other commands (`--live`, `--fix-engine`, `--phase`, `--auto-approve`,
`--force`) are rejected.

**Flags:**

| Flag | Description |
|------|-------------|
| `list` | One line per pending issue: finding id, status, rule, path:line, patch name. `--json` prints the records (finding id, patch, prefix, base, retained time, applicability). |
| `apply <selector>` | Verify and apply the one patch the selector names (an issue id, a finding id or a patch file name). A batch patch is applied for every issue it covers. |
| `discard <selector>` | Drop the pending pointer on every issue the patch covers; the issues stay open with your reason. |
| `--dry-run` / `--no-dry-run` | Dry run is the default. `--no-dry-run` performs the apply or discard. |
| `--reason <text>` | `discard`: recorded under `discarded_fix_patches` on the issue and in the per-repository ledger. |

**What `apply` verifies before touching anything** (each is a refusal, exit
`2`, with the checkout untouched): the retention record exists (patches
retained before it was introduced cannot be applied — discard them and run
again), the patch is a regular file inside repository state whose bytes still
match the digest recorded at retention, the configured checks are unchanged,
the checkout is clean and at the recorded base commit, and `git apply --check
--index` accepts the exact bytes against both tree and index. Solo and
selected patches are resolved relative to the repository state directory;
batch patches are retained next to the batch state file (the engine's default
is a global directory) and are accepted only when their recorded absolute
path lies under that default directory or under the workspace.

**What `apply` does with `--no-dry-run`:** it holds the repository's patch
lock and every run-phase lock for the whole operation (a cycle already running
makes it refuse; a cycle that starts meanwhile is refused by its own lock),
re-asserts that the checkout is still clean at the recorded base, captures a
full checkpoint, proves the baseline with the configured checks under the
validation policy recorded at retention (unchanged-baseline-failure tolerance
and discovery scope), applies the exact retained bytes to tree and index —
never a regenerated diff — refuses if anything is left outside the index, and
runs the same acceptance gate as a repair: qualified checks, detector closure
for every member finding, and an unchanged candidate. Any failure restores
the checkout byte for byte and leaves the issues exactly as they were; a
restore that itself fails keeps the backup, reports its path and records it.
On success it commits exactly the applied files locally (`bluei: apply
retained patch <name> (<rule>)`; never pushes), records the commit on the
ledger, marks every member issue `resolved_verified` with the commit
(`applied_fix_patch`), and — only when `github.live_actions` is on — comments
the verification summary on the source issue and closes it. The patch file
stays as the audit artifact. A failure after the commit (issue persistence or
GitHub) is reported with exit `1`, keeps the commit and the local ledger
entry, and never undoes the local state; the issue then stays pending and a
repeated apply refuses because the checkout moved. The commit uses the
checkout's own git identity; without one the apply is reported as failed with
verified changes left uncommitted and the issue still pending. Ambient
`GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`-style variables are dropped for
the whole operation so every git command sees the registered checkout, and
repository hooks are skipped for this one commit so a pre-commit hook cannot
rewrite the verified bytes.

**What `discard` does:** clears the pointer, records the decision (patch,
reason, time) under `discarded_fix_patches` on the issue, keeps the status
`open` so the finding is eligible again on the next run, and never deletes
the bytes or touches accepted evidence or the shared ledgers — nothing
dangles and the decision is reversible by pointing an issue at the same file.
A real discard holds the same locks while it rewrites the issues file.

**Queue effect:** a verified apply moves its issues out of the actionable
set, so a queue held at `open_issues_cap` admits new work on the next run; a
discard frees nothing but makes the finding re-attemptable.

**Ledger:** every decision (`apply-started`, `apply-failed`, `applied`,
`github-annotation-failed`, `discard-started`, `discarded`) is appended to
`retained_patch_events.jsonl` under the repository state directory — intent
first, the completed decision only once it is persisted; a dry run writes
nothing. A ledger failure before applying refuses before any mutation; after
the commit it is reported (exit `1`) with the commit and issue state kept;
after a persisted discard it is a warning (exit `0`).

**Exit codes:**

| Code | Meaning |
|------|---------|
| `0` | verified dry run; applied, verified and committed; discarded |
| `1` | operational failure — apply, validation or rollback (including a restore that kept its backup), the local commit, checkpoint cleanup, or — after a verified local apply, with the commit kept and on the ledger — issue persistence or the GitHub comment/close, or a missing project name (named-project convention) |
| `2` | usage error, unknown project, or refusal — drift (bytes, checks, base, dirty checkout), missing or legacy provenance, no configured checks, unqualified checks, or a cycle holding the repository lock |

**Example:**

```
bluei patches my-app list
bluei patches my-app apply 61ae39605d130441 --no-dry-run
bluei patches my-app discard 61ae39605d130441 --no-dry-run --reason "wrong target file"
```

> Boundary: apply is the acceptance boundary applied to the registered
> checkout, not a shortcut around it. It re-runs the configured checks and
> the detector on the exact retained bytes and refuses anything it cannot
> verify; the push, PR and merge gates are untouched.

---

### 21. `patterns`

Inspect and manage learned fix patterns. bluei records successful fix patterns
and can reuse them before spending another LLM call on similar findings.

**Syntax:**

```
bluei patterns <subcommand> --repo <name> [options]
```

**Subcommands:**

| Subcommand | Description |
|------------|-------------|
| `list` | List all active patterns with confidence and stats |
| `show <id>` | Show full pattern details including before/after/diff |
| `deactivate <id>` | Manually deactivate a pattern (set confidence to 0) |
| `reactivate <id>` | Reactivate a deactivated pattern (set confidence to 0.5) |

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--repo <name>` | string | *(required)* | Project name |

**Examples:**

```bash
bluei patterns list --repo my-app
bluei patterns show fp-a1b2c3d4e5f6 --repo my-app
bluei patterns deactivate fp-a1b2c3d4e5f6 --repo my-app
bluei patterns reactivate fp-a1b2c3d4e5f6 --repo my-app
```

**Exit codes:** `0` (success), `1` (error/invalid args)

---

### 22. `preflight`

Assess whether a project is ready for bluei registration. Runs checks before
onboarding to surface potential issues.

**Syntax:**

```
bluei preflight --repo <path>
```

**Example:**

```bash
bluei preflight --repo /path/to/new-project
```

**Exit codes:** `0` (ready), `1` (error)

---

### 23. `report`

Generate a comprehensive vitality report for a project. PDF by default. Also
supports text, JSON, HTML, and WhatsApp formats.

**Syntax:**

```
bluei report <project-name> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--format <fmt>` | string | `pdf` | Output format: `pdf`, `text`, `json`, `html`, `whatsapp` |
| `--output, -o <path>` | string | — | Output file path |
| `--days <n>` | int | `30` | Days of history |
| `--funnel` | flag | off | Print the read-only outcome funnel from existing repo state (`text` table by default, `json` with `--format json`; `--format` must be `text` or `json` and `--watch` is rejected) |

> Additional flags are passed through to the engine.

**Outcome funnel (`--funnel`):**

`bluei report <project> --funnel` joins the existing per-repository state files
(`findings.jsonl`, `issues.json`, `state.json`, `retained_patch_events.jsonl`)
into cumulative "ever reached" stage counts keyed per finding (uniquely; a
reopened issue still counts as resolved and verified). Stages are cumulative
and nested: membership in a later stage implies every earlier one, and keys
known only from ledger events or `created[]` PR entries are closed into every
preceding stage (`resolved ⊆ applied ⊆ verified ⊆ attempted ⊆ admitted ⊆
discovered`, plus `published ⊆ verified` and `discarded ⊆ verified`):

- Primary path: `discovered` (unique non-empty `finding_id`s from
  `findings.jsonl`; repeated rows count once, rows without a usable id are
  excluded from the stage and reported as `sources["findings.jsonl"]
  ["rows_without_id"]`, while `records` stays the raw row count) → `admitted`
  (unique non-suppressed issues) → `attempted` (`fix_attempted` history, or
  verified) → `verified` (retained patch pointer, `candidate patch verified`
  history detail, `applied_fix_patch`/`discarded_fix_patches`,
  `resolved_verified` history event, or current
  `resolved_verified`/`resolved_merged` status) → `applied` (`applied_fix_patch`,
  `applied` ledger events including every batch member, `pr_opened` history, or
  `github.pr_number` — the live-PR repair path) → `resolved` (any `resolved_*`
  history event or current status).
- Side stages (counted and rendered as "side stage", but no conversion ratios
  into or out of them): `published` ("reached a PR": `github.pr_number`/`pr_url`,
  `pr_opened` history/status, or `state.json` PR `created[]` entries; it is
  not a step after `resolved` — an in-flight `pr_opened` PR is published but
  not resolved, while a local `bluei patches apply` resolves without ever
  publishing), `discarded` (`discarded_fix_patches` or `discarded` ledger
  events), and `needs_human` (a `needs-human-*` history event or current
  status). `fix_failed_verification` is not an `IssueStatus` member, remains
  actionable, and is excluded from `needs_human`.

An issue without a `finding_id` is keyed by its own issue id and is never
joined to finding-keyed events. Suppressed detection is case-insensitive
(`issue_id` `SUPPRESSED` or status `suppressed_cross_cycle`); a suppressed
finding was discovered, but contradictory later evidence for it (ledger
events, `created[]` PR entries) is ignored and it never re-enters any later
stage. Malformed input never aborts the funnel: a non-dict row in
`findings.jsonl`, an `issues.json` whose `issues` is not a list, or a non-dict
issue record is skipped; a source that cannot be read (including invalid
UTF-8) degrades to empty with `present` still true; all are counted in
`sources[...]["skipped"]`, and the funnel still renders. Conversion ratios
exist only along the primary path (`discovered_to_admitted` …
`applied_to_resolved`) and are `None` where the preceding count is zero; side
stages render as "side stage" without a conversion value. Per-rule counts cover
attempted/verified/applied/discarded/resolved. Each source reports presence and
(raw) record count (`state.json` counts top-level `created[]` entries); the
findings and issues sources always report `skipped`, any source that fails to
load reports `skipped`, and findings reports `rows_without_id`. It is read-only:
missing files and ledgers contribute zeros and are reported as missing. With `--funnel`, `--format` supports `text`
(default) or `json` only (other formats exit 1) and `--watch` is rejected with
exit 1; `--output <path>` (or `-o`, `--output=<path>`) writes the rendered
output to a file, exiting 1 with a `could not write report to` message when the
destination cannot be written.

**Examples:**

```bash
bluei report my-app                            # PDF (default)
bluei report my-app --format html              # HTML dashboard
bluei report my-app --format json -o data.json # JSON export
bluei report my-app --format text --days 7     # Last 7 days
bluei report my-app --funnel                   # Read-only outcome funnel table
bluei report my-app --funnel --format json     # Funnel as JSON
```

**Exit codes:** `0` (success), `1` (error or missing project name)

---

### 24. `run`

Run a full orchestrated sweep (discover, fix, review, merge). Equivalent to
running `scan → clean → verify` in sequence.

**Syntax:**

```
bluei run <project-name> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--dry-run` | flag | — | Preview without making changes |
| `--fix-engine <engine>` | string | `auto` | Fix engine: `auto`, `deterministic`, `claude`, `opencode` |
| `--deterministic-only` | flag | — | Force deterministic fixes; overrides any `--fix-engine` model selection and repo fallback configuration — the run never escalates to a model backend |
| `--no-learning` | flag | — | Disable pattern replay and learning evidence (forced on for selected repair) |
| `--baseline-checks <json>` | string | omitted: repo `baseline_checks` (when non-empty), else workspace `baseline_validation_checks` | JSON list of baseline check command lists; overrides the workspace `baseline_validation_checks` config and the repo's configured baseline checks for this run. An explicit `[]` selects an empty check set (unqualified for mutating repair), not a fallback. The value is forwarded verbatim: malformed JSON or a non-list is preserved as an invalid, unavailable check (no silent fallback). Requires exactly one value |

**Engine mapping:** `run --repo <name> --phase orchestrated --no-dry-run`.

> Additional flags are passed through to the engine.

**Examples:**

```bash
bluei run my-app                     # Full sweep
bluei run my-app --dry-run           # Preview only
bluei run my-app --fix-engine claude # Use Claude for fixes
```

**Bounded Python repair:**

```bash
bluei duster my-app --discovery-scope python
bluei run my-app --discovery-scope python --finding-id <current-finding-id> \
  --fix-engine claude --no-dry-run
```

`--discovery-scope` defaults to `repository`; `python` is the only narrower scope.
Python scans keep the full source tree but invoke only Python producers. Required
producer failures still block routing. Completion is labeled **Python scope complete**
and does not recalculate repository-wide health/history; scoped findings are still recorded.

`--finding-id` requires Python scope, the orchestrated phase, and an explicit
`claude` or `opencode` backend. Every attempt starts with fresh discovery; missing,
ambiguous, suppressed, or ineligible IDs do not select another finding. The selected
lane permits one model attempt, disables batching, replay/learning, GitHub publication,
and merge, and does not process unrelated issues. The selected lane forces
`--no-learning` on; the flag is also available for ordinary runs. F821 uses the
model lane, never deterministic autofix.
`lock-self-reentry` is also eligible through explicit selection only; ordinary
repair keeps it diagnostic. Review the retained patch and independently validate
application liveness, metric behavior, and synchronization. Diagnostic closure
alone does not establish a correct concurrency repair.

Selecting a backend does not grant permission to transmit source or incur charges.
Obtain that authorization and configure backend-enforced spending limits separately;
bluei's token-cost estimates are not actual-spend enforcement. Default dry runs do
not execute the selected repair.

**Ordinary repair lane:** an explicit `deterministic` fix engine (or `--deterministic-only`) never escalates to a model backend. Ordinary repair processes a queued finding only when fresh discovery confirms exactly one current instance whose responsible detector completed; absent, ambiguous, or incomplete fresh evidence leaves the issue open as unqualified. A retained patch already covering identical source is skipped rather than re-applied — no duplicate artifact or attempt.

**Repair acceptance boundaries:**

- Verification separates *passed* from *qualified*: a repair qualifies only when baseline checks were configured, every configured check actually executed in both baseline and post-fix results, and at least one configured check passed in both. Tolerated unchanged baseline failures are permitted only alongside that passing control, so an all-failing baseline stays unqualified; empty, unavailable, and all-failing check sets each block the repair with an explicit unqualified reason instead of silently assuming default checks. A passing check proves the commands launched and passed, not that the intended tests ran (wrapper and test-collection ambiguity remains) — independent behavior validation is still required.
- A successful model exit alone records nothing learned. The fix-success record, success lesson, and pattern extraction are written only after the run ends with an accepted artifact — a retained verified patch or a created PR; pattern-replay misses and failures are recorded immediately. `--no-learning` and paused learning mode write no learning evidence at all. A zero-diff resolution (the finding no longer reproduces) is a verified no-op resolution of the finding, not an accepted repair — it records no learned evidence.
- Local (non-live) and dry-run repairs retain a bounded tracked-file patch (`local-fix-*.patch` under repo state; selected repairs keep `selected-fix-*.patch`) instead of finalizing a PR. The source issue stays open — the patch is a candidate, not a fix applied to the source — and repairs that add new files are rejected; only tracked-file changes are represented.
- `refactor-cycle` performs fresh discovery, keeps durable work under the repository's `state/refactor_queue/`, and uses the qualified single-finding executor. Safety-allowed `ready` work is distinct from `pending_review`; review-required work stays pending until `--approve-refactor-item <work-id>` explicitly approves that exact current finding. `--max-queue-items <positive-integer>` bounds dispatches; bulk `--auto-approve` is rejected. Interrupted executing work can continue under the same identity/approval after fresh evidence, and retained artifacts reconcile without another repair attempt. Local patches do not modify the source checkout or close its issues. New-file structural splits remain unqualified by the tracked-only patch format.
- The bounded JavaScript `no-console` public cascade route requires completed external-tool evidence from `plugin:plugin-typescript` (`status: ran`, `tool_outcome: tool-ran`) for both fresh queue admission and post-fix closure. Unknown bare rule IDs do not inherit this provenance. Repository tools/configuration still require the existing explicit trust opt-in; the association is not permission to execute untrusted code or proof of model correctness.
- Ordinary and structural retries use unique attempt worktrees. An interrupted worktree is retained, not silently deleted or overwritten. Configured cascade fallback preserves logical backend identity and receives private baseline statuses; positive candidate evidence waits for the final retained artifact or successful authorized PR.

**Exit codes:** `0` (completed lifecycle), `1` (error, failed attempted repair, or missing project name), `2` (invalid options or refused structural approval/prerequisite). A completed lifecycle with only pending human-review items does not claim a repair.

---

### 25. `scan`

Run a discovery/issue-cycle scan on a project. Discovers specks and creates
GitHub issues for them. (Contrast with `clean` which also opens PRs.)

**Syntax:**

```
bluei scan <project-name> [options]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--fix-engine <engine>` | string | `auto` | Fix engine: `auto`, `deterministic`, `claude`, `opencode` |

**Engine mapping:** `run --repo <name> --phase issue-cycle --no-dry-run`.

> Additional flags are passed through to the engine.

**Examples:**

```bash
bluei scan my-app
bluei scan my-app --fix-engine deterministic
```

**Exit codes:** `0` (success), `1` (error or missing project name)

---

### 26. `secrets`

Scan a directory for hardcoded secrets (API keys, tokens, passwords, private
keys, high-entropy strings). Delegates to `bin/bluei_secrets.py`.

**Syntax:**

```
bluei secrets <path>
```

**Example:**

```bash
bluei secrets ./src
bluei secrets ~/my-project
```

**Exit codes:** `0` (success), `1` (error or missing path)

---

### 27. `status`

Show agent-wide status or per-project status.

**Syntax:**

```
bluei status [--repo <name>]
```

**Flags:**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--repo <name>` | string | — | Show status for a specific project |

**Examples:**

```bash
bluei status                        # Agent-wide status
bluei status --repo my-app          # Per-project status
```

**Exit codes:** `0` (success), `1` (error)

---

### 28. `update`

Self-update bluei to the latest version. Delegates to the engine's update
mechanism.

**Syntax:**

```
bluei update
```

**Exit codes:** `0` (success), `1` (error)

---

### 29. `upgrade-config`

Upgrade a repository's configuration to the latest schema. Uses the
`OnboardEngine.upgrade_config()` path. Operator-owned fields (repo `id`,
limits, cooldowns, baseline checks, safety and review policy, templates,
GitHub and notification settings) are preserved verbatim; unknown top-level
keys are rejected with a `ValueError`.

**Syntax:**

```
bluei upgrade-config --repo <name>
```

**Example:**

```bash
bluei upgrade-config --repo my-app
```

**Exit codes:** `0` (success), `1` (error or missing `--repo`)

---

### 30. `version`

Print version information for the bluei CLI and the engine backend.

**Syntax:**

```
bluei --version
bluei -v
```

**Example output:**

```
bluei version 2.6.0
```

**Exit codes:** `0` (always)

---

## Exit Codes

The bluei CLI dispatcher returns the following exit codes:

| Code | Meaning | When |
|------|---------|------|
| `0` | Success | Command completed successfully |
| `1` | General failure | Invalid arguments, missing required parameters, unknown command, engine failure, path not found |
| `2` | Campaign aborted / recovery refusal | Campaign plan returned with `aborted` status (no matching findings), or `campaign resume`/`run` refused due to startup recovery inconsistencies |

> **Note:** The engine (`bluei/engine/`) may return
> additional exit codes not tracked by the dispatcher. Safety gates within the
> fix pipeline (e.g., tiered validation in `fix_tiers.py`) use internal result
> objects rather than process exit codes.

---

## Common Command Sequences

### Onboard and assess a new project

```bash
# 1. Check if the project is ready
bluei preflight --repo ~/my-project

# 2. Onboard with conservative settings
bluei onboard --repo ~/my-project --mode watch-only --profile conservative

# 3. Preview specks (dry-run)
bluei duster my-project

# 4. Check health
bluei health my-project
```

### Graduated adoption: watch → note → fix → full care

```bash
# Start safe — scan only, preview everything
bluei scan my-project
bluei duster my-project

# Once comfortable: create issues
bluei onboard --repo ~/my-project --mode note-only

# Graduate to fixes
bluei onboard --repo ~/my-project --mode offer-fixes
bluei clean my-project

# Full autonomy (requires trust)
bluei onboard --repo ~/my-project --mode full-care
bluei run my-project
```

### Monitoring and reporting

```bash
# Daily health check
bluei health my-project --days 1

# Weekly report
bluei report my-project --format html --days 7 -o weekly.html

# Agent-wide overview
bluei status
bluei dashboard --open

# Check what detectors are available
bluei languages
```

### Automating with cron

```bash
# Set up scheduled scanning
bluei install-cron my-project

# Override schedules for high-traffic repos
bluei install-cron my-project \
  --issue-schedule "0 */2 * * *" \
  --pr-schedule "0 */4 * * *"

# Verify + status
crontab -l
bluei status --repo my-project
```

### Worktree hygiene

```bash
# Check for dirty worktrees (dry-run)
bluei heal --repo my-project

# Actually clean up
bluei heal --repo my-project --no-dry-run --remove-artifacts
```

### Pattern and rule management

```bash
# Inspect what bluei has learned
bluei patterns list --repo my-app

# Drill into a pattern
bluei patterns show fp-a1b2c3d4e5f6 --repo my-app

# Manage emergent rules
bluei emergent list --repo my-app
bluei emergent propose --repo my-app
bluei emergent validate --repo my-app
bluei emergent approve er-abc123 --repo my-app

# Record lessons manually
bluei lesson add --repo my-app --worked "ruff-b904 fix applied cleanly"
bluei lesson list --repo my-app
```

### CI/CD integration

```bash
# Generate GitHub Actions workflow
bluei ci my-project > .github/workflows/bluei.yml

# Install pre-commit hook for local scanning
bluei install-hook my-project
```

### Campaign-driven refactoring

```bash
# Plan a focused campaign
bluei campaign plan --repo my-app \
  --rules type-explicit-any,ruff-b904 \
  --paths "src/api/**" --save

# Review the plan
bluei campaign status camp-20260518-abc123 --repo my-app

# Dry-run for safety
bluei campaign run camp-20260518-abc123 --repo my-app --dry-run

# Execute with explicit worktree
bluei campaign run camp-20260518-abc123 --repo my-app \
  --allow-mutate --worktree /tmp/wt

# Monitor progress
bluei campaign events camp-20260518-abc123 --repo my-app
```

### Secret scanning

```bash
# Scan for leaked secrets
bluei secrets ./src

# Scan entire project
bluei secrets ~/my-project
```
