"""
Split of each OhioT1DM testing CSV into replay and held-out parts (point 4).

The Champion is trained and validated only on the `*-ws-training` CSVs. Each `*-ws-testing` CSV
is split per patient into two parts that do not overlap in time:

- replay: the first half, the only part that enters the cluster. The seed and the sensor and
  insulin pump simulator replay it as new patient data, so it is also the only data a
  retraining run can train a Challenger on.
- held-out: the second half, after a gap. It never enters the cluster and stays as the
  benchmark for comparing the Champion with any retrained model.

The 18-row gap (12 history rows + 6 horizon rows) guarantees that no held-out window
contains samples already seen in the replay.
"""

from pathlib import Path
from typing import List, Sequence, TypeVar

REPLAY_FRACTION = 0.5
SPLIT_GAP_ROWS = 18

T = TypeVar("T")


def replay_end(n_rows: int) -> int:
    """Index (exclusive) of the last replay row."""
    return int(n_rows * REPLAY_FRACTION)


def heldout_start(n_rows: int) -> int:
    """Index of the first held-out row."""
    return min(n_rows, replay_end(n_rows) + SPLIT_GAP_ROWS)


def replay_rows(rows: Sequence[T]) -> List[T]:
    """Rows of the testing CSV that may enter the cluster."""
    return list(rows[: replay_end(len(rows))])


def heldout_rows(rows: Sequence[T]) -> List[T]:
    """Rows of the testing CSV reserved for the benchmark, never loaded into the cluster."""
    return list(rows[heldout_start(len(rows)):])


def ohio_csv_filename(patient: str, split: str) -> str:
    """Canonical file name of an OhioT1DM CSV."""
    return f"{patient}-ws-{split}(t+30).csv"


def ohio_csv_path(data_dir: Path | str, patient: str, split: str) -> Path:
    """Find a patient's CSV in the extracted dataset layouts the project supports."""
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
        f"OhioT1DM CSV {filename} not found. Paths searched: "
        + ", ".join(str(candidate) for candidate in candidates)
    )


def ohio_csv_paths(data_dir: Path | str, split: str) -> list[Path]:
    """Find every extracted CSV of the requested split."""
    root = Path(data_dir)
    pattern = f"*-ws-{split}(t+30).csv"
    paths = sorted(path for path in root.rglob(pattern) if path.is_file())
    if not paths:
        raise FileNotFoundError(
            f"No OhioT1DM CSV found under '{root}' for split '{split}'."
        )
    return paths
