"""Consente `python -m saas_app.model_repo <comando>`, usato dai target del Makefile."""

from .cli import main

raise SystemExit(main())
