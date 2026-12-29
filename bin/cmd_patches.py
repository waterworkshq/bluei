"""`bluei patches` — list, apply or discard the patches an ordinary run retained.

A retained patch is the exact ``git diff`` of a repair that passed the
acceptance gate; the registered checkout was left untouched and the source
issue stays open until an operator applies it. This command is that step:
``apply`` re-verifies the exact bytes against the checkout (same checks,
detector closure, unchanged candidate) before committing them locally, and
``discard`` drops the pending pointer while keeping the bytes and every piece
of accepted evidence. Both default to a dry run; nothing mutates without
``--no-dry-run``. There is no ``--force``: a drifted or unverifiable patch
is refused, never applied on trust.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

from bin.help_text import HELP_TEXT

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REJECTED = 2

USAGE = (
    "Usage: bluei patches <project> list [--json]\n"
    "       bluei patches <project> apply <issue-id|finding-id|patch-name> [--no-dry-run]\n"
    "       bluei patches <project> discard <issue-id|finding-id|patch-name> [--no-dry-run] [--reason <text>]"
)
SUBCOMMANDS = ("list", "apply", "discard")
INAPPLICABLE = ("--force", "--live", "--no-verify", "--fix-engine", "--phase", "--auto-approve", "--repo")


def _reject(message: str) -> int:
    print(f"bluei: patches: {message}", file=sys.stderr)
    print(USAGE, file=sys.stderr)
    return EXIT_REJECTED


def _parse(rest: list[str]) -> Optional[dict]:
    """Parse strictly: one subcommand, its positional, and only its options."""
    if not rest:
        return None
    sub = rest[0]
    if sub not in SUBCOMMANDS:
        return None
    options = {"sub": sub, "selector": None, "json": False, "reason": None, "mutate": None}
    allowed = {
        "list": {"--json"},
        "apply": {"--dry-run", "--no-dry-run"},
        "discard": {"--dry-run", "--no-dry-run", "--reason"},
    }[sub]
    args = rest[1:]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg.startswith("--"):
            if arg in INAPPLICABLE and arg not in allowed:
                return {"error": f"'{arg}' is not applicable to patches."}
            if arg not in allowed:
                return {"error": f"unknown option '{arg}' for patches {sub}."}
            if arg == "--json":
                options["json"] = True
            elif arg == "--reason":
                index += 1
                if index >= len(args) or args[index].startswith("--"):
                    return {"error": "'--reason' needs a value."}
                options["reason"] = args[index]
            else:
                mutate = arg == "--no-dry-run"
                if options["mutate"] is not None and options["mutate"] != mutate:
                    return {"error": "'--dry-run' and '--no-dry-run' cannot be combined."}
                options["mutate"] = mutate
        else:
            if sub == "list":
                return {"error": f"unexpected argument '{arg}'."}
            if options["selector"] is not None:
                return {"error": f"unexpected argument '{arg}'; name one issue, finding or patch."}
            options["selector"] = arg
        index += 1
    if sub != "list" and options["selector"] is None:
        return {"error": f"patches {sub} needs one issue id, finding id or patch name."}
    return options


def _describe(issue: dict, pointer: str, provenance_key: str, state_dir: Path, workspace: Path) -> dict:
    provenance = issue.get(provenance_key) or {}
    from bluei.engine.retained_patches import is_applicable

    return {
        "issue_id": issue.get("id"),
        "finding_id": issue.get("finding_id"),
        "status": issue.get("status"),
        "rule": issue.get("rule"),
        "path": issue.get("path"),
        "line": issue.get("line"),
        "patch": Path(pointer).name,
        "prefix": provenance.get("prefix"),
        "base": provenance.get("base"),
        "retained_at": provenance.get("retained_at"),
        # The same record, location and containment tests the resolver applies,
        # so list never promises more than apply will accept.
        "applicable": is_applicable(provenance, state_dir=state_dir, workspace=workspace),
    }


def _cmd_patches(name: str, passthrough: list[str]) -> int:
    from bluei.app.config import ConfigManager
    from bluei.app.registry import RepoRegistry
    from bluei.app.state import StateManager
    from bluei.engine.constants import load_validation_config
    from bluei.engine.state import load_issues
    from bluei.engine import retained_patches as rp

    parsed = _parse(passthrough)
    if parsed is None:
        return _reject("expected one of: list, apply, discard.")
    if "error" in parsed:
        return _reject(parsed["error"])

    config_mgr = ConfigManager()
    registry = RepoRegistry(config_mgr)
    repo = registry.find_by_name(name)
    if not repo:
        print(f"bluei: project not found: {name}", file=sys.stderr)
        return EXIT_REJECTED
    repo_config = repo.config
    state = StateManager(config_mgr.repos_dir)
    issues_file = state.get_issues_file(name)
    state_dir = state.get_state_file(name).parent
    issues_data = load_issues(issues_file)

    if parsed["sub"] == "list":
        pending = rp.pending_issues(issues_data)
        rows = [_describe(issue, rp.pointer(issue), rp.PROVENANCE_KEY, state_dir,
                        config_mgr.workspace) for issue in pending]
        if parsed["json"]:
            print(json.dumps(rows, indent=2, sort_keys=True))
        elif not rows:
            print(f"No pending patches for {name}.")
        else:
            print(f"Pending patches for {name} ({len(rows)} issue(s)):")
            for row in rows:
                flag = "" if row["applicable"] else "  (cannot be applied: discard and re-run)"
                print(f"  {row['finding_id']}  {row['status']:<18} {row['rule']:<16} "
                      f"{row['path']}:{row['line']}  {row['patch']}{flag}")
        return EXIT_OK

    if repo_config.baseline_checks:
        checks = {f"baseline-{i}": list(cmd) for i, cmd in enumerate(repo_config.baseline_checks)}
    else:
        # Mirror the run: an empty repo configuration resolves to the workspace checks.
        checks = dict(load_validation_config()["baseline_validation_checks"])
    mutate = parsed["mutate"] is True
    log_file = state_dir / "patches.log"
    try:
        if parsed["sub"] == "apply":
            from bluei.engine.constants import repo_docs_index_path

            result = rp.apply_retained(
                repo_path=Path(repo_config.path), repo_config=repo_config, repo_name=name,
                state_dir=state_dir, workspace=config_mgr.workspace, issues_file=issues_file,
                issues_data=issues_data, checks=checks, selector=parsed["selector"],
                dry_run=not mutate, log_file=log_file,
                docs_index_file=repo_docs_index_path(Path(repo_config.path)),
            )
        else:
            result = rp.discard_retained(
                state_dir=state_dir, issues_file=issues_file, issues_data=issues_data,
                selector=parsed["selector"], reason=parsed["reason"] or "", dry_run=not mutate,
                workspace=config_mgr.workspace, repo_name=name,
            )
    except rp.PatchRefusal as exc:
        print(f"bluei: patches {parsed['sub']} refused: {exc.reason}", file=sys.stderr)
        return EXIT_REJECTED
    except Exception as exc:  # operational failure after mutation began or in its bookkeeping
        print(f"bluei: patches {parsed['sub']} failed: {exc}", file=sys.stderr)
        print(f"  decisions are recorded in {state_dir / rp.EVENTS_FILE}", file=sys.stderr)
        return EXIT_FAILED

    members = ", ".join(result["finding_ids"])
    if parsed["sub"] == "apply":
        if not result["applied"]:
            print(f"Dry-run: patch {result['patch_name']} ({', '.join(result['rules'])}) verifies against "
                  f"{repo_config.path} at {result['base'][:12]}; would apply for {len(result['finding_ids'])} "
                  f"issue(s): {members}. Nothing was changed.")
            return EXIT_OK
        print(f"Applied {result['patch_name']} in commit {result['commit'][:12]}; "
              f"{len(result['finding_ids'])} issue(s) resolved_verified: {members}.")
        if result.get("ledger_error"):
            print(f"bluei: the ledger could not record the outcome ({result['ledger_error']}); "
                  f"the commit and the issue state are kept", file=sys.stderr)
            return EXIT_FAILED
        if result.get("github"):
            print(f"bluei: {result['github']}", file=sys.stderr)
            return EXIT_FAILED
        return EXIT_OK

    if not result["discarded"]:
        print(f"Dry-run: would discard {result['patch_name']} for {len(result['finding_ids'])} "
              f"issue(s): {members}; the issue stays open and the patch bytes are kept. Nothing was changed.")
        return EXIT_OK
    print(f"Discarded {result['patch_name']} for {len(result['finding_ids'])} issue(s): {members}; "
          f"the issues stay open and the patch bytes are kept.")
    if result.get("ledger_error"):
        print(f"bluei: the discard is persisted but the ledger could not record its completion "
              f"({result['ledger_error']})", file=sys.stderr)
    return EXIT_OK


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(HELP_TEXT["patches"], file=sys.stderr)
        raise SystemExit(EXIT_REJECTED)
    raise SystemExit(_cmd_patches(sys.argv[1], sys.argv[2:]))
