"""Configurazione comune dei test: il servizio ML gira in ambiente di test.

Fuori dai test la firma Ed25519 del modello è obbligatoria (app/main.py,
signature_required); qui i test che la verificano impostano la chiave esplicitamente.
Va impostato prima che app.config venga importato.
"""

import os

os.environ.setdefault("ML_ENV", "test")
