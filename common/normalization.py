"""Z-score standardisation shared by training, retraining and inference.

The statistics are computed on the training set only; the same function applies them
to validation, test and serving, so training and serving never diverge."""

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

Z_SCORE_EPSILON = np.float32(1e-6)


def build_zscore_scaler(
    seq: np.ndarray,
    exog: np.ndarray,
) -> dict[str, list[float]]:
    seq = np.asarray(seq, dtype=np.float32)
    exog = np.asarray(exog, dtype=np.float32)

    seq_mean = seq.mean(axis=(0, 1)).astype(float).tolist()
    seq_std = (seq.std(axis=(0, 1)) + Z_SCORE_EPSILON).astype(float).tolist()
    exog_mean = exog.mean(axis=0).astype(float).tolist()
    exog_std = (exog.std(axis=0) + Z_SCORE_EPSILON).astype(float).tolist()

    return {
        "seq_mean": seq_mean,
        "seq_std": seq_std,
        "exog_mean": exog_mean,
        "exog_std": exog_std,
    }


def normalize_zscore(
    seq: np.ndarray,
    exog: np.ndarray,
    scaler: Mapping[str, Sequence[Any]],
) -> tuple[np.ndarray, np.ndarray]:
    seq_mean = np.asarray(scaler["seq_mean"], dtype=np.float32)
    seq_std = np.asarray(scaler["seq_std"], dtype=np.float32)
    exog_mean = np.asarray(scaler["exog_mean"], dtype=np.float32)
    exog_std = np.asarray(scaler["exog_std"], dtype=np.float32)

    normalized_seq = (np.asarray(seq, dtype=np.float32) - seq_mean) / seq_std
    normalized_exog = (np.asarray(exog, dtype=np.float32) - exog_mean) / exog_std
    return normalized_seq, normalized_exog
