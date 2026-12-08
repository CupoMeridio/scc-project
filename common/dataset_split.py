"""
Divisione del CSV di testing OhioT1DM tra replay e held-out (punto 4).

Il Champion è addestrato e validato solo sui CSV `*-ws-training`. Ogni CSV `*-ws-testing`
viene diviso per paziente in due parti disgiunte nel tempo:

- replay: la prima metà. È l'unica parte che entra nel cluster. Il seed e il simulatore
  del sensore e del microinfusore la rileggono come se fossero dati nuovi del paziente,
  quindi è anche l'unico dato su cui il retraining può addestrare un Challenger.
- held-out: la seconda metà, dopo un distacco. Non entra mai nel cluster e resta come
  benchmark per confrontare il Champion con qualsiasi modello riaddestrato.

Il distacco di 18 righe (12 di storia + 6 di orizzonte) garantisce che nessuna finestra
held-out contenga campioni già visti nel replay.
"""

from typing import List, Sequence, TypeVar

REPLAY_FRACTION = 0.5
SPLIT_GAP_ROWS = 18

T = TypeVar("T")


def replay_end(n_rows: int) -> int:
    """Indice (escluso) dell'ultima riga di replay."""
    return int(n_rows * REPLAY_FRACTION)


def heldout_start(n_rows: int) -> int:
    """Indice della prima riga held-out."""
    return min(n_rows, replay_end(n_rows) + SPLIT_GAP_ROWS)


def replay_rows(rows: Sequence[T]) -> List[T]:
    """Righe del CSV di testing che possono entrare nel cluster."""
    return list(rows[: replay_end(len(rows))])


def heldout_rows(rows: Sequence[T]) -> List[T]:
    """Righe del CSV di testing riservate al benchmark, mai caricate nel cluster."""
    return list(rows[heldout_start(len(rows)):])
