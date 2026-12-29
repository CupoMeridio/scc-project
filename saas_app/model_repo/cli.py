"""Administrative CLI of the Model Repository."""

import argparse
import json
import sys
from typing import List, Optional

from .http import latest_reports
from .storage import (
    RepositoryError,
    _version_dir,
    list_versions,
    promote,
    read_history,
    rollback,
    stored_versions,
    version_key,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Model Repository: versions, promotion and rollback.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("versions", help="List the stored versions and the active one.")
    sub.add_parser("history", help="Show the log of publications, promotions and rollbacks.")
    rp = sub.add_parser("reports", help="Show the latest Champion quality reports.")
    rp.add_argument("--last", type=int, default=5, help="How many reports to show (default 5).")
    pr = sub.add_parser("promote", help="Put a published version in service.")
    pr.add_argument("--to", dest="to_version", default=None,
                    help="Version to put in service (default: the most recent).")
    pr.add_argument("--force", action="store_true",
                    help="Also promote a version that did not pass the gate (requires --reason).")
    pr.add_argument("--reason", default=None, help="Reason for the forced promotion (kept in the log).")
    sv = sub.add_parser("show", help="Show metrics and gate outcome of a version.")
    sv.add_argument("version", nargs="?", default=None, help="Version (default: the most recent).")
    rb = sub.add_parser("rollback", help="Reactivate an earlier version.")
    rb.add_argument("--to", dest="to_version", default=None,
                    help="Version to reactivate (default: the one active before the current one).")
    return parser


def _print_versions() -> int:
    print("* in service   ? awaiting promotion")
    for v in list_versions():
        mark = "*" if v["active"] else ("?" if v["pending"] else " ")
        signed = "signed" if v["signed"] else "NOT signed"
        gate = {"passed": "gate passed", "failed": "gate NOT passed", "none": "-"}[str(v["gate"])]
        print(f"{mark} {v['model_version']:<20} {signed:<12} {gate:<18} created {v['created_at']}  sha256 {v['model_sha256']}")
    return 0


def _print_reports(last: int) -> int:
    for report in latest_reports(max(1, last)):
        print(json.dumps(report, ensure_ascii=False))
    return 0


def _print_history() -> int:
    for entry in read_history():
        print(json.dumps(entry, ensure_ascii=False))
    return 0


def _show_version(version: Optional[str]) -> int:
    stored = stored_versions()
    version = version or (max(stored, key=version_key) if stored else None)
    try:
        meta = json.loads((_version_dir(str(version)) / "model_metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RepositoryError):
        print(f"[ERROR] Version {version} not present.", file=sys.stderr)
        return 1
    print(json.dumps({
        "model_version": meta.get("model_version"),
        "created_at": meta.get("created_at"),
        "trained_until": meta.get("trained_until"),
        "test_metrics": meta.get("test_metrics"),
        "promotion_gate": meta.get("promotion_gate"),
    }, indent=2, ensure_ascii=False))
    return 0


def _change_version(command: str, to_version: Optional[str], force: bool, reason: Optional[str]) -> int:
    try:
        if command == "promote":
            previous, current = promote(to_version, force=force, reason=reason)
        else:
            previous, current = rollback(to_version)
    except RepositoryError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    label = "Promotion done" if command == "promote" else "Rollback done"
    print(f"[✓] {label}: {previous} -> {current}. Restart the prediction pods to load it.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """
    Administrator CLI: `python -m saas_app.model_repo versions|history|show [X]|rollback [--to X]`
    and `promote [--to X] [--force --reason "..."]`.
    """
    args = _build_parser().parse_args(argv)
    if args.command == "versions":
        return _print_versions()
    if args.command == "reports":
        return _print_reports(args.last)
    if args.command == "history":
        return _print_history()
    if args.command == "show":
        return _show_version(args.version)
    return _change_version(
        args.command,
        args.to_version,
        getattr(args, "force", False),
        getattr(args, "reason", None),
    )


if __name__ == "__main__":
    sys.exit(main())
