"""Enables `python -m saas_app.model_repo <command>`, used by the Makefile targets."""

from .cli import main

raise SystemExit(main())
