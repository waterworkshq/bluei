#!/usr/bin/env python3
"""
bluei — Trust the silence.

Thin, smart dispatcher. Handles venv bootstrap, lexicon mapping,
help text, and dispatch — then hands off to the engine.
"""

import os
import json
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

# ── Resolve paths ──────────────────────────────────────────────
BLUEI_DIR = Path(__file__).resolve().parent.parent
ENGINE_MODULE = "bluei.engine"
VENV_PYTHON = BLUEI_DIR / ".venv" / "bin" / "python3"
BLUEI_SECRETS = BLUEI_DIR / "bin" / "bluei_secrets.py"
if str(BLUEI_DIR) in sys.path:
    sys.path.remove(str(BLUEI_DIR))
sys.path.insert(0, str(BLUEI_DIR))

from bluei.version import __version__ as BLUEI_VERSION

try:
    from bluei.campaigns.types import CampaignStatus, PhaseStatus
except ImportError:
    CampaignStatus = None
    PhaseStatus = None


# ── Colors and help text ──────────────────────────────────────
from bin.help_text import BOLD, CYAN, DIM, GREEN, HELP_TEXT, RED, RESET, YELLOW


# ── Venv bootstrap ──────────────────────────────────────────────
def _has_venv() -> bool:
    return VENV_PYTHON.exists()


def _python_works() -> bool:
    try:
        subprocess.run([str(VENV_PYTHON), "--version"], capture_output=True, check=True)
        return True
    except Exception:
        return False


def _bootstrap() -> bool:
    print("bluei: Python environment not found, running bootstrap...", file=sys.stderr)
    bootstrap_script = BLUEI_DIR / "scripts" / "bootstrap.sh"
    try:
        subprocess.run(["bash", str(bootstrap_script)], cwd=str(BLUEI_DIR), check=True)
        return True
    except subprocess.CalledProcessError:
        print(
            f"bluei: bootstrap failed. Run 'bash {bootstrap_script}' manually.",
            file=sys.stderr,
        )
        return False


def _ensure_python() -> str:
    """Return a working python3 path. Bootstraps if needed."""
    if _has_venv() and _python_works():
        return str(VENV_PYTHON)
    if not _has_venv() and _bootstrap() and _python_works():
        return str(VENV_PYTHON)
    for candidate in ["python3", "python"]:
        try:
            subprocess.run([candidate, "--version"], capture_output=True, text=True)
            return candidate
        except FileNotFoundError:
            continue
    print("bluei: no Python interpreter found.", file=sys.stderr)
    sys.exit(1)


def _load_review_care_diagnostics(state, repo_name: str) -> dict:
    """Build review-care diagnostics from persisted active/review state."""
    active_state = state.load_active_prs(repo_name)
    review_state = state.load_review_state(repo_name)
    prs = active_state.get("prs", {}) if isinstance(active_state, dict) else {}
    review_prs = review_state.get("prs", {}) if isinstance(review_state, dict) else {}

    pending_push = []
    failed_push = []
    for pr_key, pr in prs.items():
        execution = pr.get("execution_result") or {}
        push_result = execution.get("push_result") or {}
        review = review_prs.get(str(pr_key), {})
        detail = {
            "pr_number": pr.get("pr_number") or int(pr_key),
            "branch": pr.get("branch", ""),
            "changed_files": execution.get("changed_files", []),
            "push_target_branch": push_result.get("target_branch", ""),
            "attempts_used": review.get("attempts_used", 0),
            "reason": review.get("last_action_reason", ""),
        }
        if pr.get("status") == "retry_pending_push":
            pending_push.append(detail)
        elif pr.get("status") == "retry_failed_push":
            failed_push.append(detail)

    return {
        "pending_push_prs": len(pending_push),
        "failed_push_prs": len(failed_push),
        "pending_push_prs_detail": pending_push,
        "failed_push_prs_detail": failed_push,
    }


# ── Command dispatch ───────────────────────────────────────────
def _run_engine(args: list[str]) -> int:
    """Run the engine with given args, returns exit code."""
    python = _ensure_python()
    cmd = [python, "-m", ENGINE_MODULE] + args
    result = subprocess.run(cmd)
    return result.returncode


def _cmd_version():
    """Print version info — bluei + backend."""
    try:
        python = _ensure_python()
        backend = subprocess.run(
            [python, "-m", ENGINE_MODULE, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        backend_ver = backend.stdout.strip()
    except Exception:
        backend_ver = None

    print(f"bluei version {BLUEI_VERSION}")
    if backend_ver:
        print(f"backend: {backend_ver}")
    return 0


def _cmd_help(cmd: str | None = None):
    """Print help text."""
    if cmd and cmd in HELP_TEXT:
        print(HELP_TEXT[cmd])
    else:
        print(HELP_TEXT["bluei"])
    return 0


def _help_requested(args: list[str]) -> bool:
    """Check if -h/--help is anywhere in remaining args."""
    return any(a in ("-h", "--help") for a in args)


def _requires_name(cmd: str, rest: list[str]) -> bool:
    """Validate that a positional name was provided; return error if not."""
    if not rest or rest[0].startswith("-"):
        print(
            f"bluei: '{cmd}' needs a project name. Try 'bluei {cmd} <project>'.",
            file=sys.stderr,
        )
        return False
    return True


# ── Subcommand handlers ────────────────────────────────────────
def _cmd_install():
    print(HELP_TEXT["install"])
    return 0


def _cmd_update():
    return _run_engine(["update"])


def _cmd_status(rest: list[str]):
    from bluei.app.config import ConfigManager
    from bluei.app.registry import RepoRegistry

    registry = RepoRegistry(ConfigManager())
    repos = registry.list_all()
    print("Repositories:")
    if rest and not rest[0].startswith("-"):
        repo = registry.find_by_name(rest[0])
        if not repo:
            print(f"bluei: project not found: {rest[0]}", file=sys.stderr)
            return 1
        print(
            f"{repo.config.name}: {repo.status.value} vitality={repo.current_health_score:.1f}"
        )
        return 0
    if not repos:
        print("bluei: no projects registered")
        return 0
    for repo in repos:
        print(
            f"{repo.config.name}: {repo.status.value} vitality={repo.current_health_score:.1f}"
        )
    return 0


def _cmd_repos(rest: list[str]):
    from bluei.app.config import ConfigManager
    from bluei.app.registry import RepoRegistry

    registry = RepoRegistry(ConfigManager())
    repos = registry.list_all()
    if not repos:
        print("bluei: no projects registered")
        return 0

    enabled_only = "--all" not in rest
    if enabled_only:
        repos = [r for r in repos if r.config.enabled]

    print(f"{'Name':<30} {'Language':<12} {'Enabled':<8} {'Path'}")
    print("-" * 80)
    for repo in repos:
        enabled = "yes" if repo.config.enabled else "no"
        lang = repo.config.language or "unknown"
        path = str(repo.config.path)[:40]
        print(f"{repo.config.name:<30} {lang:<12} {enabled:<8} {path}")
    return 0


def _cmd_scan(name: str, passthrough: list[str]):
    return _cmd_run(name, ["--phase", "issue-cycle", "--no-dry-run"] + passthrough)


def _cmd_clean(name: str, passthrough: list[str]):
    return _cmd_run(name, ["--phase", "pr-cycle", "--no-dry-run"] + passthrough)


def _cmd_duster(name: str):
    return _cmd_run(name, ["--phase", "issue-cycle", "--dry-run"])


def _cmd_doctor(rest: list[str]):
    checks = [
        ("workspace", BLUEI_DIR.exists(), str(BLUEI_DIR)),
        ("python", bool(_ensure_python()), _ensure_python()),
        ("plugins", (BLUEI_DIR / "plugins").exists(), str(BLUEI_DIR / "plugins")),
        ("templates", (BLUEI_DIR / "templates").exists(), str(BLUEI_DIR / "templates")),
    ]

    from pathlib import Path
    from bluei.engine.notify import load_notification_config

    notif_config = load_notification_config(None, Path.cwd())
    notif_enabled = notif_config.get("enabled", False)
    notif_channels = notif_config.get("channels", [])
    has_channels = len(notif_channels) > 0

    if notif_enabled:
        checks.append(
            (
                "notifications",
                has_channels,
                f"enabled, {len(notif_channels)} channel(s)",
            )
        )
        from bluei.engine.notifiers import CHANNEL_REGISTRY

        for i, ch in enumerate(notif_channels):
            ch_type = ch.get("type", "?")
            registered = ch_type in CHANNEL_REGISTRY
            has_url = bool(ch.get("url") or ch.get("to"))
            ok = registered and has_url
            detail = f"channel[{i}] type={ch_type}" + (
                ""
                if ok
                else f" ({'unregistered' if not registered else 'missing config'})"
            )
            checks.append((f"notif-channel-{i}", ok, detail))
    else:
        checks.append(("notifications", True, "disabled (default)"))

    print("bluei doctor")
    failed = 0
    for name, ok, detail in checks:
        print(f"{'OK' if ok else 'ERR'} {name}: {detail}")
        failed += 0 if ok else 1
    return 0 if failed == 0 else 1


def _cmd_run(name: str, passthrough: list[str]):
    from bluei.app.config import ConfigManager
    from bluei.app.health import HealthEngine
    from bluei.app.registry import RepoRegistry
    from bluei.app.runner import RunEngine, RunOptions
    from bluei.app.state import StateManager

    config_mgr = ConfigManager()
    registry = RepoRegistry(config_mgr)
    repo = registry.find_by_name(name)
    if not repo:
        print(f"bluei: project not found: {name}", file=sys.stderr)
        return 1

    phase = _parse_option(passthrough, "--phase") or "orchestrated"
    if phase == "e2e":
        phase = "orchestrated"
    dry_run = _has_flag(passthrough, "--dry-run") or not _has_flag(
        passthrough, "--no-dry-run"
    )
    fix_engine = _parse_option(passthrough, "--fix-engine")
    deterministic_only = _has_flag(passthrough, "--deterministic-only")
    if deterministic_only:
        # The operator asked for deterministic fixes: force the deterministic
        # engine and never escalate to a model backend, regardless of
        # --fix-engine or repo fallback configuration.
        fix_engine = "deterministic"
    baseline_checks = _parse_option(passthrough, "--baseline-checks")
    discovery_scope = _parse_option(passthrough, "--discovery-scope") or "repository"
    finding_id = _parse_option(passthrough, "--finding-id")
    approve_refactor_item = _parse_option(passthrough, "--approve-refactor-item")
    max_queue_value = _parse_option(passthrough, "--max-queue-items")
    if _has_flag(passthrough, "--auto-approve"):
        print("bluei: bulk refactor auto-approval is not supported; approve an explicit item", file=sys.stderr)
        return 2
    try:
        max_queue_items = int(max_queue_value) if max_queue_value is not None else None
        if max_queue_items is not None and max_queue_items < 1:
            raise ValueError
    except ValueError:
        print("bluei: --max-queue-items requires a positive integer", file=sys.stderr)
        return 2
    if approve_refactor_item is not None and phase != "refactor-cycle":
        print("bluei: --approve-refactor-item requires refactor-cycle", file=sys.stderr)
        return 2
    for flag in ("--discovery-scope", "--finding-id", "--approve-refactor-item", "--max-queue-items", "--baseline-checks"):
        if flag in passthrough and (_parse_option(passthrough, flag) is None
                                    or _parse_option(passthrough, flag).startswith("--")
                                    or not _parse_option(passthrough, flag).strip()
                                    or passthrough.count(flag) != 1):
            print(f"bluei: {flag} requires exactly one value", file=sys.stderr)
            return 2
    if discovery_scope != "repository" or finding_id is not None:
        value_flags = {"--phase", "--fix-engine", "--discovery-scope", "--finding-id", "--baseline-checks"}
        switches = {"--dry-run", "--no-dry-run", "--no-learning", "--deterministic-only"}
        index = 0
        while index < len(passthrough):
            flag = passthrough[index]
            if flag in value_flags and index + 1 < len(passthrough) and not passthrough[index + 1].startswith("--"):
                index += 2
            elif flag in switches:
                index += 1
            else:
                print(f"bluei: unsupported scoped option: {flag}", file=sys.stderr)
                return 2
        if fix_engine is not None and fix_engine not in {"auto", "deterministic", "claude", "opencode"}:
            print("bluei: unknown fix engine", file=sys.stderr)
            return 2
    if discovery_scope not in {"repository", "python"}:
        print("bluei: discovery scope must be repository or python", file=sys.stderr)
        return 2
    if finding_id is not None and (discovery_scope != "python" or phase != "orchestrated"
                                   or fix_engine not in {"claude", "opencode"} or not finding_id.strip()):
        print("bluei: --finding-id requires Python scope, orchestrated phase, and an explicit model engine", file=sys.stderr)
        return 2
    if discovery_scope == "python" and (phase not in {"issue-cycle", "orchestrated"}
                                       or phase == "orchestrated" and finding_id is None):
        print("bluei: Python scope supports discovery or selected orchestrated repair only", file=sys.stderr)
        return 2
    engine = RunEngine(
        registry, StateManager(config_mgr.repos_dir), HealthEngine(), config_mgr
    )
    try:
        result = engine.run(
            repo, RunOptions(phase=phase, dry_run=dry_run, fix_engine=fix_engine,
                             discovery_scope=discovery_scope, finding_id=finding_id,
                             no_learning=_has_flag(passthrough, "--no-learning"),
                             batch_pr_enabled=_has_flag(passthrough, "--batch-pr-enabled")
                             and not _has_flag(passthrough, "--no-batch-pr"),
                             max_queue_items=max_queue_items,
                             approve_refactor_item=approve_refactor_item,
                             deterministic_only=deterministic_only,
                             baseline_checks=baseline_checks)
        )
    except ValueError as exc:
        print(f"bluei: {exc}", file=sys.stderr)
        return 2
    if result.output:
        print(result.output, end="" if result.output.endswith("\n") else "\n")
    if result.error:
        print(result.error, file=sys.stderr)
    run = result.run
    if getattr(run, "scan_complete", False):
        if getattr(run, "discovery_scope", "repository") == "python":
            print("Python scope complete; repository-wide health unchanged.")
        print(f"Findings: {run.findings_detected}")
    elif result.success and phase in {"pr-cycle", "merge-cycle", "review-cycle", "refactor-cycle"}:
        print(f"Completed {phase}; no discovery scan was performed.")
    else:
        # Interrupted/partial scan — never present it as a clean count.
        print(
            f"bluei: scan INCOMPLETE ({run.status})"
            + (f": {run.error}" if run.error else ""),
            file=sys.stderr,
        )
        if run.findings_recovered is not None:
            print(
                f"Findings: {run.findings_recovered} "
                "(recovered from this run; may be a lower bound; "
                "health/state not updated)"
            )
        else:
            print(
                "Findings: unknown — scan did not complete; no count is claimed.",
                file=sys.stderr,
            )
    return 0 if result.success else 1


def _cmd_secrets(path: str):
    python = _ensure_python()
    return subprocess.run([python, str(BLUEI_SECRETS), path]).returncode


def _cmd_health(name: str, passthrough: list[str]):
    return _run_engine(["health", "--repo", name] + passthrough)


def _cmd_languages(rest: list[str]) -> int:
    from bluei.app.plugins import PluginLoader

    loader = PluginLoader(BLUEI_DIR / "plugins")
    manifests = loader.discover()
    for manifest in sorted(manifests, key=lambda item: item.get("id", "")):
        rules = (manifest.get("discovery") or {}).get("rules") or []
        languages = ",".join(manifest.get("languages") or [])
        print(f"{manifest.get('id')} [{languages}] {len(rules)} rule(s)")
        for rule in rules:
            print(
                f"  {rule.get('id')} "
                f"category={rule.get('category', 'lint')} "
                f"confidence={float(rule.get('confidence', 0.0)):.2f} "
                f"autofix={bool(rule.get('autofix', False))}"
            )
    return 0


def _cmd_preflight(rest: list[str]):
    from bin.cmd_onboard import _cmd_preflight as _impl

    return _impl(rest)


def _cmd_heal(rest: list[str]):
    return _run_engine(["heal"] + rest)


def _cmd_ci(name: str, passthrough: list[str]):
    return _run_engine(["ci", "--repo", name] + passthrough)


def _cmd_install_hook(name: str, passthrough: list[str]):
    return _run_engine(["install-hook", "--repo", name] + passthrough)


def _cmd_install_cron(name: str, passthrough: list[str]):
    return _run_engine(["install-cron", "--repo", name] + passthrough)


# ── Shared utilities ──────────────────────────────────────────
from bin.cmd_utils import (
    has_flag as _has_flag,
    parse_csv_option as _parse_csv_option,
    parse_option as _parse_option,
    parse_positive_int as _parse_positive_int,
    parse_repo_arg as _parse_repo_arg,
)


def _cmd_campaign(rest: list[str]) -> int:
    from bin.cmd_campaign import _cmd_campaign as _impl

    return _impl(rest)


def _cmd_benchmark(rest: list[str]) -> int:
    from bin.cmd_benchmark import _cmd_benchmark as _impl

    return _impl(rest)


def _cmd_emergent(rest: list[str]) -> int:
    from bin.cmd_emergent import _cmd_emergent as _impl

    return _impl(rest)


def _cmd_patterns(rest: list[str]) -> int:
    from bin.cmd_patterns import _cmd_patterns as _impl

    return _impl(rest)


# Re-exports for test monkeypatch compat
from bin.cmd_patterns import (  # noqa: E402, F401
    _patterns_deactivate,
    _patterns_exclude,
    _patterns_list,
    _patterns_reactivate,
    _patterns_show,
    _patterns_unexclude,
)


def _cmd_lesson(rest: list[str]) -> int:
    from bin.cmd_lesson import _cmd_lesson as _impl

    return _impl(rest)


def _cmd_notify(rest: list[str]) -> int:
    from bin.cmd_notify import _cmd_notify as _impl

    return _impl(rest)


# Re-exports for test monkeypatch compat
from bin.cmd_notify import (  # noqa: E402, F401
    _notify_config,
)


def _cmd_create_plugin(rest: list[str]) -> int:
    from bin.cmd_create_plugin import _cmd_create_plugin as _impl

    return _impl(rest)


def _cmd_learn(rest: list[str]) -> int:
    from bin.cmd_learn import _cmd_learn as _impl

    return _impl(rest)


def _cmd_report(name: str, passthrough: list[str]):
    from bin.cmd_report import _cmd_report as _impl

    return _impl(name, passthrough)


# Flags that exist on other bluei commands but contradict the fixed
# fix-preview boundary (local patch artifact only — never live, never a
# fix-engine choice, never a run mode).
_FIX_PREVIEW_INCOMPATIBLE_FLAGS = {
    "--live",
    "--dry-run",
    "--no-dry-run",
    "--fix-engine",
    "--phase",
}


def _parse_fix_preview_args(passthrough: list[str]) -> tuple[str, str] | None:
    """Parse fix-preview options strictly. Returns (rule, output_dir) or None."""
    options: dict[str, str] = {}
    i = 0
    while i < len(passthrough):
        arg = passthrough[i]
        if arg in ("--rule", "--output-dir"):
            if i + 1 >= len(passthrough) or passthrough[i + 1].startswith("--"):
                print(
                    f"bluei: fix-preview: '{arg}' needs a value.",
                    file=sys.stderr,
                )
                return None
            if arg in options:
                print(
                    f"bluei: fix-preview: '{arg}' given more than once.",
                    file=sys.stderr,
                )
                return None
            options[arg] = passthrough[i + 1]
            i += 2
        elif arg in _FIX_PREVIEW_INCOMPATIBLE_FLAGS:
            print(
                f"bluei: fix-preview: '{arg}' is not applicable to fix-preview "
                "(local patch artifact only — no live run, no engine selection).",
                file=sys.stderr,
            )
            return None
        elif arg.startswith("--"):
            print(
                f"bluei: fix-preview: unknown option '{arg}'. "
                "Only --rule and --output-dir are accepted.",
                file=sys.stderr,
            )
            return None
        else:
            print(
                f"bluei: fix-preview: unexpected argument '{arg}'. "
                "Usage: bluei fix-preview <project> --rule <code> --output-dir <new-dir>.",
                file=sys.stderr,
            )
            return None
    for required in ("--rule", "--output-dir"):
        if required not in options:
            print(
                f"bluei: fix-preview: '{required}' is required.",
                file=sys.stderr,
            )
            return None
    return options["--rule"], options["--output-dir"]


def _cmd_fix_preview(name: str, passthrough: list[str]) -> int:
    from bluei.app.config import ConfigManager
    from bluei.app.registry import RepoRegistry
    from bluei.engine.patch_preview import EXIT_REJECTED, PatchPreviewError, run_patch_preview

    parsed = _parse_fix_preview_args(passthrough)
    if parsed is None:
        return EXIT_REJECTED
    rule, output_dir = parsed

    # ConfigManager() (no explicit workspace) follows QA_AGENT_WORKSPACE /
    # the module WORKSPACE default — same convention as status/repos.
    config_mgr = ConfigManager()
    registry = RepoRegistry(config_mgr)
    repo = registry.find_by_name(name)
    if not repo:
        print(f"bluei: project not found: {name}", file=sys.stderr)
        return EXIT_REJECTED

    try:
        result = run_patch_preview(
            Path(repo.config.path), rule, Path(output_dir), repo_name=name
        )
    except PatchPreviewError as exc:
        print(f"bluei: fix-preview: {exc}", file=sys.stderr)
        return exc.exit_code

    for line in result.get("stderr_lines", []):
        print(line, file=sys.stderr)
    print(result["summary"])
    report = result["report"]
    if result["status"] == "patch_produced":
        print(f"  target: {report['scope']['target_file']}")
        print(f"  baseline: {report['baseline_head']} (ruff {report['tool']['version']})")
        print(f"  report: {report['artifacts']['report']}")
    return result["exit_code"]


def _cmd_patches(name: str, passthrough: list[str]) -> int:
    from bin.cmd_patches import _cmd_patches as _impl

    return _impl(name, passthrough)


def _cmd_dashboard(rest: list[str]) -> int:
    from bin.cmd_report import _cmd_dashboard as _impl

    return _impl(rest)


def _cmd_init(rest=None):
    from bin.cmd_onboard import _cmd_init as _impl

    return _impl(rest)


def _cmd_onboard(rest: list[str]):
    from bin.cmd_onboard import _cmd_onboard as _impl

    return _impl(rest)


def _cmd_upgrade_config(rest: list[str]) -> int:
    from bin.cmd_onboard import _cmd_upgrade_config as _impl

    return _impl(rest)


# Re-exports for test monkeypatch compat
from bin.cmd_onboard import (  # noqa: E402, F401
    _confirm_high_risk_mode,
    _parse_init_args,
    _print_safety_summary,
)


# ── Main ───────────────────────────────────────────────────────
def main():
    args = sys.argv[1:]

    # --version / -v
    if not args or args[0] in ("--version", "-v"):
        return _cmd_version()

    # --help / -h (without subcommand)
    if args[0] in ("--help", "-h"):
        return _cmd_help()

    cmd = args[0]
    rest = args[1:]

    # help <subcommand>
    if cmd in ("help",):
        sub = rest[0] if rest else None
        return _cmd_help(sub)

    # intercept --help / -h for specific commands
    if _help_requested(rest):
        return _cmd_help(cmd)

    # ── Zero-arg commands ──
    if cmd == "init":
        return _cmd_init(rest)
    if cmd in ("install", "setup"):
        return _cmd_install()
    if cmd == "update":
        return _cmd_update()

    # ── Named-project or path commands (positional) ──
    if cmd in (
        "scan",
        "clean",
        "duster",
        "run",
        "health",
        "report",
        "ci",
        "install-hook",
        "install-cron",
        "fix-preview",
        "patches",
    ):
        if rest and rest[0] == "--repo" and len(rest) > 1:
            name = rest[1]
            passthrough = rest[2:]
        else:
            if not _requires_name(cmd, rest):
                return 1
            name = rest[0]
            passthrough = rest[1:]
        handlers = {
            "scan": _cmd_scan,
            "clean": _cmd_clean,
            "duster": _cmd_duster,
            "run": _cmd_run,
            "health": _cmd_health,
            "report": _cmd_report,
            "ci": _cmd_ci,
            "install-hook": _cmd_install_hook,
            "install-cron": _cmd_install_cron,
            "fix-preview": _cmd_fix_preview,
            "patches": _cmd_patches,
        }
        fn = handlers[cmd]
        if cmd == "duster":
            return _cmd_run(name, ["--phase", "issue-cycle", "--dry-run"] + passthrough) if passthrough else fn(name)
        return fn(name, passthrough)

    # ── Commands with optional project name ──
    if cmd == "status":
        return _cmd_status(rest)
    if cmd == "doctor":
        return _cmd_doctor(rest)
    if cmd == "dashboard":
        return _cmd_dashboard(rest)
    if cmd == "languages":
        return _cmd_languages(rest)
    if cmd == "repos":
        return _cmd_repos(rest)

    # ── Named-argument commands (--repo, --mode, etc.) ──
    if cmd == "onboard":
        return _cmd_onboard(rest)
    if cmd == "upgrade-config":
        return _cmd_upgrade_config(rest)
    if cmd == "preflight":
        return _cmd_preflight(rest)
    if cmd == "heal":
        return _cmd_heal(rest)
    if cmd == "patterns":
        return _cmd_patterns(rest)
    if cmd == "campaign":
        return _cmd_campaign(rest)
    if cmd == "benchmark":
        return _cmd_benchmark(rest)
    if cmd == "emergent":
        return _cmd_emergent(rest)
    if cmd == "lesson":
        return _cmd_lesson(rest)
    if cmd == "notify":
        return _cmd_notify(rest)
    if cmd == "create-plugin":
        return _cmd_create_plugin(rest)
    if cmd == "learn":
        return _cmd_learn(rest)

    # ── Path command ──
    if cmd == "secrets":
        if not rest:
            print(
                "bluei: 'secrets' needs a directory path. Try 'bluei secrets /path/to/project'.",
                file=sys.stderr,
            )
            return 1
        return _cmd_secrets(rest[0])

    # Unknown command
    print(
        f"bluei: '{cmd}' is not a command. Run 'bluei help' to see what's available.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
