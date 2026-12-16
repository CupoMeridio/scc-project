"""CLI amministrativa del Model Repository."""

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
    parser = argparse.ArgumentParser(description="Model Repository: versioni, promozione e rollback.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("versions", help="Elenca le versioni conservate e quella attiva.")
    sub.add_parser("history", help="Mostra il registro di pubblicazioni, promozioni e rollback.")
    rp = sub.add_parser("reports", help="Mostra gli ultimi report di qualità del Champion.")
    rp.add_argument("--last", type=int, default=5, help="Quanti report mostrare (default 5).")
    pr = sub.add_parser("promote", help="Mette in servizio una versione pubblicata.")
    pr.add_argument("--to", dest="to_version", default=None,
                    help="Versione da mettere in servizio (default: la più recente).")
    pr.add_argument("--force", action="store_true",
                    help="Promuove anche una versione che non ha superato il gate (richiede --reason).")
    pr.add_argument("--reason", default=None, help="Motivazione della promozione forzata (resta nel registro).")
    sv = sub.add_parser("show", help="Mostra metriche ed esito del gate di una versione.")
    sv.add_argument("version", nargs="?", default=None, help="Versione (default: la più recente).")
    rb = sub.add_parser("rollback", help="Riattiva una versione precedente.")
    rb.add_argument("--to", dest="to_version", default=None,
                    help="Versione da riattivare (default: quella attiva prima dell'attuale).")
    return parser


def _print_versions() -> int:
    print("* in servizio   ? in attesa di promozione")
    for v in list_versions():
        mark = "*" if v["active"] else ("?" if v["pending"] else " ")
        signed = "firmata" if v["signed"] else "NON firmata"
        gate = {"passed": "gate superato", "failed": "gate NON superato", "none": "-"}[str(v["gate"])]
        print(f"{mark} {v['model_version']:<20} {signed:<12} {gate:<18} creata {v['created_at']}  sha256 {v['model_sha256']}")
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
        print(f"[ERRORE] Versione {version} non presente.", file=sys.stderr)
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
        print(f"[ERRORE] {exc}", file=sys.stderr)
        return 1
    label = "Promozione eseguita" if command == "promote" else "Rollback eseguito"
    print(f"[✓] {label}: {previous} -> {current}. Riavviare i pod di predizione per caricarla.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """
    CLI dell'amministratore: `python -m saas_app.model_repo versions|history|show [X]|rollback [--to X]`
    e `promote [--to X] [--force --reason "..."]`.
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
