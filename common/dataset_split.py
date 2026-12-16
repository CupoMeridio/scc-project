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

from pathlib import Path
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


def ohio_csv_filename(patient: str, split: str) -> str:
    """Nome canonico di un CSV OhioT1DM."""
    return f"{patient}-ws-{split}(t+30).csv"


def ohio_csv_path(data_dir: Path | str, patient: str, split: str) -> Path:
    """Trova il CSV di un paziente nei layout estratti supportati dal progetto."""
    root = Path(data_dir)
    filename = ohio_csv_filename(patient, split)
    candidates = (
        root / "GlucoseClassification" / patient / filename,
        root / patient / filename,
        root / filename,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"CSV OhioT1DM {filename} non trovato. Percorsi cercati: "
        + ", ".join(str(candidate) for candidate in candidates)
    )


def ohio_csv_paths(data_dir: Path | str, split: str) -> list[Path]:
    """Trova tutti i CSV estratti dello split richiesto."""
    root = Path(data_dir)
    pattern = f"*-ws-{split}(t+30).csv"
    paths = sorted(path for path in root.rglob(pattern) if path.is_file())
    if not paths:
        raise FileNotFoundError(
            f"Nessun CSV OhioT1DM trovato sotto '{root}' per lo split '{split}'."
        )
    return paths
