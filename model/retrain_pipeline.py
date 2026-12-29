#!/usr/bin/env python3
"""
FILE: model/retrain_pipeline.py
PURPOSE: Retraining pipeline in the Training Zone with the Champion vs Challenger rule (V4).

- Reads ONLY from the pseudonymised PostgreSQL view `v_training_cgm_series` (role `saas_trainer`).
- Splits the data on the Champion's `trained_until`: the test set evaluates ONLY windows
  after `trained_until` (data the Champion never saw; simulated in the demo),
  while the Challenger can train on history plus the first part of the new data.
- What is simulated (point 4, common/dataset_split.py): only the replay rows enter the
  cluster, i.e. the first half of each `*-ws-testing` CSV, replayed by the seed and by the
  sensor and insulin pump simulator. The Champion never saw them (it is trained on the
  training CSVs), so for retraining they are new data. The second half of each testing
  CSV (held-out) never enters the cluster: no Challenger trains on the benchmark
  that `train_lstm.py` uses for `heldout_test_metrics`.
- The Challenger does not start from scratch: it is the Champion (rebuilt from its signed
  ONNX) fine-tuned on the new data, with the same normalisation. Trained from scratch on the
  cluster data alone, a few thousand windows, it would always be worse than the Champion.
- Applies a paired bootstrap on the test windows (95% CI) before publishing:
    RMSE_gain_CI_lo >= MIN_RMSE_IMPROVEMENT AND Acc_diff_CI_lo >= -MAX_ACC_REGRESSION,
  and the Challenger must not detect hypoglycemia worse (MAX_HYPO_SENSITIVITY_DROP).
- Signs the JSON manifest with the Ed25519 private key (present ONLY in the Training Zone).
- Only publishes: the version waits in the Model Repository until the administrator
  puts it in service (`make model-promote`). The job has no permissions on the orchestrator
  and no network access to the kube-apiserver.
"""

import argparse
import datetime
import json
import logging
import math
import os
import re
import shutil
import ssl
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

from common import MMOL_TO_MGDL, RISK_CLASSES
from common.model_integrity import (
    public_pem_from_private,
    sha256_file,
    verify_model_dir,
)
from common.model_signing import sign_manifest_ed25519
from common.normalization import build_zscore_scaler, normalize_zscore
from model.quality_check import (
    QUALITY_WINDOW_DAYS,
    check_champion_quality,
    fetch_recent_forecasts,
    psycopg_dsn,
)
from model.train_lstm import (
    EXOG,
    GlucoseHybridLSTM,
    evaluate_model,
    export_onnx_model,
    to_class,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("training-zone")

SEQ_HISTORY_STEPS = 13
HORIZON_STEPS = 6
# A window covers 19 readings (12 of history, the current one and 6 of horizon): between the
# last window of a set and the first of the next one 18 windows are skipped, so no
# reading (not even a target) appears in two different sets.
WINDOW_GAP_STEPS = SEQ_HISTORY_STEPS - 1 + HORIZON_STEPS
# Champion fine-tuning: a small step, to adapt the model to the new data without
# forgetting what it learnt on the whole training dataset (which is not in the cluster).
FINETUNE_LR = 1e-4
STEP_SECONDS = 300
STEP_TOLERANCE_SECONDS = 65


@dataclass
class TrainingRow:
    pseudo_patient_id: str
    recorded_at: datetime.datetime
    glucose_mmol: float
    insulin_u: float
    cho_rate: float


@dataclass
class SplitTensors:
    seq: np.ndarray
    exog: np.ndarray
    y_delta: np.ndarray
    g_now: np.ndarray
    risk_classes: np.ndarray


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime.datetime]:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(val)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


# One window: (sequence [13, 2], exogenous [14], target delta, G(t), target class).
Window = Tuple[np.ndarray, np.ndarray, float, float, int]


def _has_regular_steps(series: Sequence[TrainingRow], idx: int) -> bool:
    """True if all readings of the window whose target is at idx+6 are 5 min apart (± tolerance)."""
    for j in range(idx - (SEQ_HISTORY_STEPS - 1), idx + HORIZON_STEPS):
        dt_s = (series[j + 1].recorded_at - series[j].recorded_at).total_seconds()
        if abs(dt_s - STEP_SECONDS) > STEP_TOLERANCE_SECONDS:
            return False
    return True


def _window_at(series: Sequence[TrainingRow], idx: int) -> Window:
    """Window with the current reading at idx: 13 history readings (with differences) and 7 exogenous steps."""
    g_vals = np.array(
        [series[k].glucose_mmol for k in range(idx - (SEQ_HISTORY_STEPS - 1), idx + 1)],
        dtype=np.float32,
    )
    dg_vals = np.zeros(SEQ_HISTORY_STEPS, dtype=np.float32)
    dg_vals[1:] = g_vals[1:] - g_vals[:-1]
    seq_item = np.stack([g_vals, dg_vals], axis=1)

    exog_vals: List[float] = []
    for k in range(idx, idx + HORIZON_STEPS + 1):
        exog_vals.append(float(series[k].insulin_u))
        exog_vals.append(float(series[k].cho_rate))
    exog_item = np.array(exog_vals, dtype=np.float32)

    g_now_val = float(series[idx].glucose_mmol)
    g_target_val = float(series[idx + HORIZON_STEPS].glucose_mmol)
    target_cls = int(to_class(np.array([g_target_val], dtype=np.float32))[0])
    return seq_item, exog_item, g_target_val - g_now_val, g_now_val, target_cls


def _split_chronologically(
    windows: List[Window], val_frac: float, test_frac: float,
    train: List[Window], val: List[Window], test: List[Window],
) -> None:
    """First part in train, then val and test, each preceded by WINDOW_GAP_STEPS discarded windows."""
    n = len(windows)
    i_val = int(n * val_frac)
    i_test = int(n * test_frac)
    train.extend(windows[:i_val])
    if i_val + WINDOW_GAP_STEPS < i_test:
        val.extend(windows[i_val + WINDOW_GAP_STEPS : i_test])
    if i_test + WINDOW_GAP_STEPS < n:
        test.extend(windows[i_test + WINDOW_GAP_STEPS :])


def _pack(items: List[Window]) -> SplitTensors:
    if not items:
        return SplitTensors(
            seq=np.empty((0, SEQ_HISTORY_STEPS, 2), dtype=np.float32),
            exog=np.empty((0, 14), dtype=np.float32),
            y_delta=np.empty((0,), dtype=np.float32),
            g_now=np.empty((0,), dtype=np.float32),
            risk_classes=np.empty((0,), dtype=np.int64),
        )
    return SplitTensors(
        seq=np.stack([x[0] for x in items], axis=0).astype(np.float32),
        exog=np.stack([x[1] for x in items], axis=0).astype(np.float32),
        y_delta=np.array([x[2] for x in items], dtype=np.float32),
        g_now=np.array([x[3] for x in items], dtype=np.float32),
        risk_classes=np.array([x[4] for x in items], dtype=np.int64),
    )


def build_temporal_splits_from_series(
    rows: Sequence[TrainingRow],
    trained_until: Optional[datetime.datetime] = None,
) -> Tuple[SplitTensors, SplitTensors, SplitTensors]:
    """
    Build valid time windows (5 min step) for each `pseudo_patient_id`.
    When `trained_until` is given, every window with target `<= trained_until`
    goes only into `train` (history); `val` and `test` are taken only from the
    windows with target `> trained_until`, with a 30-minute safety gap.
    """
    grouped: Dict[str, List[TrainingRow]] = {}
    for row in rows:
        grouped.setdefault(row.pseudo_patient_id, []).append(row)

    train: List[Window] = []
    val: List[Window] = []
    test: List[Window] = []

    for pid in sorted(grouped):
        series = sorted(grouped[pid], key=lambda r: r.recorded_at)
        if len(series) < SEQ_HISTORY_STEPS + HORIZON_STEPS + 10:
            continue

        hist_windows: List[Window] = []
        new_windows: List[Window] = []
        for idx in range(SEQ_HISTORY_STEPS - 1, len(series) - HORIZON_STEPS):
            if not _has_regular_steps(series, idx):
                continue
            target_ts = series[idx + HORIZON_STEPS].recorded_at
            is_history = trained_until is not None and target_ts <= trained_until
            (hist_windows if is_history else new_windows).append(_window_at(series, idx))

        if trained_until is not None and hist_windows:
            # All history in train; of the new data 30% in train, then validation and test.
            train.extend(hist_windows)
            if len(new_windows) >= 12:
                _split_chronologically(new_windows, 0.30, 0.50, train, val, test)
        elif len(new_windows) >= 20:
            _split_chronologically(new_windows, 0.50, 0.65, train, val, test)

    return _pack(train), _pack(val), _pack(test)


def should_promote_challenger(
    champion_rmse: float,
    champion_acc: float,
    challenger_rmse: float,
    challenger_acc: float,
    min_rmse_improvement: float = 0.005,
    max_acc_regression: float = 0.01,
) -> bool:
    """Point threshold rule, Champion vs Challenger."""
    return (
        challenger_rmse <= (champion_rmse - min_rmse_improvement)
        and challenger_acc >= (champion_acc - max_acc_regression)
    )


# Hypoglycemia (classes 1-2, future glucose < 3.9 mmol/L) is rare, so a Challenger
# can improve average RMSE and accuracy while detecting it worse. A sensitivity loss
# above 2 points is not allowed, and at least 30 hypoglycemia windows in the test are needed to assess it.
MAX_HYPO_SENSITIVITY_DROP = 0.02
MIN_HYPO_WINDOWS = 30


def hypoglycemia_sensitivity(pred_glucose: np.ndarray, target_classes: np.ndarray) -> Tuple[int, float]:
    """
    (number of true hypoglycemia windows, share of them predicted as hypoglycemia): a window is
    a hypoglycemia if the class at +30 min is 1 or 2, and it is detected if the predicted
    class is also 1 or 2, i.e. if the patient would have received the alert.
    """
    hypo = np.asarray(target_classes) <= 2
    n_hypo = int(hypo.sum())
    if n_hypo == 0:
        return 0, 0.0
    return n_hypo, float(np.mean(to_class(np.asarray(pred_glucose)[hypo]) <= 2))


def hypoglycemia_alert_stats(
    champ_pred: np.ndarray, chal_pred: np.ndarray, target_classes: np.ndarray
) -> Dict[str, float]:
    """
    Information for the administrator, not part of the gate: a model that predicts lower values
    detects more hypoglycemia only by raising more alerts, so the false alerts are reported
    next to the sensitivity. An alert is a window predicted as hypoglycemia (class 1 or 2); it is
    false if the class at +30 min is not. The paired difference in detection is assessed with
    the exact McNemar test on the true hypoglycemia windows detected by only one of the two
    models. Consecutive windows of the same episode are not independent, so the p-value is
    optimistic.
    """
    hypo = np.asarray(target_classes) <= 2
    champ_alert = to_class(np.asarray(champ_pred)) <= 2
    chal_alert = to_class(np.asarray(chal_pred)) <= 2
    stats: Dict[str, float] = {}
    for name, alert in (("champion", champ_alert), ("challenger", chal_alert)):
        n_alerts = int(alert.sum())
        stats[f"hypo_alerts_{name}"] = float(n_alerts)
        stats[f"hypo_false_alerts_{name}"] = float(int((alert & ~hypo).sum()))
        stats[f"hypo_alert_precision_{name}"] = (
            float((alert & hypo).sum()) / n_alerts if n_alerts else float("nan")
        )
    only_chal = int((hypo & chal_alert & ~champ_alert).sum())
    only_champ = int((hypo & champ_alert & ~chal_alert).sum())
    stats["hypo_detected_only_challenger"] = float(only_chal)
    stats["hypo_detected_only_champion"] = float(only_champ)
    stats["hypo_mcnemar_p"] = _mcnemar_exact_p(only_chal, only_champ)
    return stats


def _mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value: binomial test of b successes out of b + c at 1/2."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2.0 ** n
    return min(1.0, 2.0 * tail)


def bootstrap_promotion_decision(
    g_true: np.ndarray,
    champ_pred: np.ndarray,
    chal_pred: np.ndarray,
    target_classes: np.ndarray,
    min_rmse_improvement: float = 0.005,
    max_acc_regression: float = 0.01,
    min_test_windows: int = 50,
    n_boot: int = 500,
    max_hypo_sensitivity_drop: float = MAX_HYPO_SENSITIVITY_DROP,
    min_hypo_windows: int = MIN_HYPO_WINDOWS,
) -> Tuple[bool, Dict[str, float]]:
    """
    Check the promotion rule with a paired bootstrap (95% CI, seed 42):
    promotes ONLY if the test has enough windows, the point metrics improve,
    the lower bound of the 95% CI on `RMSE_champ - RMSE_chal` exceeds the threshold and the
    Challenger does not detect hypoglycemia worse (see `hypoglycemia_sensitivity`).
    """
    n = len(g_true)
    hypo_n, champ_sens = hypoglycemia_sensitivity(champ_pred, target_classes)
    _, chal_sens = hypoglycemia_sensitivity(chal_pred, target_classes)
    # Fail-closed: without enough hypoglycemia windows in the test there is no evidence that the
    # Challenger detects them at least as well as the Champion, so nothing is published.
    hypo_ok = bool(
        hypo_n >= min_hypo_windows and chal_sens >= champ_sens - max_hypo_sensitivity_drop
    )
    hypo_stats = {
        "hypo_windows": float(hypo_n),
        "hypo_sensitivity_champion": champ_sens,
        "hypo_sensitivity_challenger": chal_sens,
        **hypoglycemia_alert_stats(champ_pred, chal_pred, target_classes),
    }
    champ_rmse = float(np.sqrt(np.mean((champ_pred - g_true) ** 2)))
    chal_rmse = float(np.sqrt(np.mean((chal_pred - g_true) ** 2)))
    champ_cls = to_class(champ_pred)
    chal_cls = to_class(chal_pred)
    champ_acc = float(np.mean(champ_cls == target_classes))
    chal_acc = float(np.mean(chal_cls == target_classes))

    if n < min_test_windows:
        return False, {
            "n_test": float(n),
            "rmse_gain": champ_rmse - chal_rmse,
            "rmse_gain_ci_lo": float("-inf"),
            "rmse_gain_ci_hi": float("inf"),
            "acc_diff": chal_acc - champ_acc,
            "acc_diff_ci_lo": float("-inf"),
            "acc_diff_ci_hi": float("inf"),
            **hypo_stats,
        }

    rng = np.random.default_rng(42)
    champ_sq = (champ_pred - g_true) ** 2
    chal_sq = (chal_pred - g_true) ** 2
    champ_ok = (champ_cls == target_classes).astype(np.float64)
    chal_ok = (chal_cls == target_classes).astype(np.float64)

    rmse_gains = np.empty(n_boot, dtype=np.float64)
    acc_diffs = np.empty(n_boot, dtype=np.float64)
    for b in range(n_boot):
        idx = rng.integers(0, n, size=n)
        rmse_gains[b] = np.sqrt(np.mean(champ_sq[idx])) - np.sqrt(np.mean(chal_sq[idx]))
        acc_diffs[b] = np.mean(chal_ok[idx]) - np.mean(champ_ok[idx])

    rmse_lo, rmse_hi = np.percentile(rmse_gains, [2.5, 97.5])
    acc_lo, acc_hi = np.percentile(acc_diffs, [2.5, 97.5])

    point_ok = should_promote_challenger(
        champ_rmse, champion_acc=champ_acc, challenger_rmse=chal_rmse, challenger_acc=chal_acc,
        min_rmse_improvement=min_rmse_improvement, max_acc_regression=max_acc_regression,
    )
    ci_ok = bool(rmse_lo >= min_rmse_improvement and acc_lo >= -max_acc_regression)
    stats = {
        "n_test": float(n),
        "rmse_gain": float(champ_rmse - chal_rmse),
        "rmse_gain_ci_lo": float(rmse_lo),
        "rmse_gain_ci_hi": float(rmse_hi),
        "acc_diff": float(chal_acc - champ_acc),
        "acc_diff_ci_lo": float(acc_lo),
        "acc_diff_ci_hi": float(acc_hi),
        **hypo_stats,
    }
    return bool(point_ok and ci_ok and hypo_ok), stats


def build_gate_record(
    passed: bool,
    stats: Dict[str, float],
    champion_version: str,
    min_rmse_improvement: float,
    max_acc_regression: float,
) -> Dict[str, Any]:
    """Gate outcome written in the signed manifest: it is what the administrator assesses."""
    return {
        "passed": bool(passed),
        "champion_version": str(champion_version),
        "criteria": {
            "min_rmse_improvement_ci_lo": min_rmse_improvement,
            "max_acc_regression_ci_lo": max_acc_regression,
            "max_hypo_sensitivity_drop": MAX_HYPO_SENSITIVITY_DROP,
            "min_hypo_windows": MIN_HYPO_WINDOWS,
        },
        # p-values keep 3 significant digits: rounded to 4 decimals a strong result would read 0.0.
        "results": {k: (_round_stat(k, float(v)) if np.isfinite(v) else None) for k, v in stats.items()},
    }


def _round_stat(name: str, value: float) -> float:
    return float(f"{value:.3g}") if name.endswith("_p") else round(value, 4)


def _bump_patch_version(current_version: str) -> str:
    parts = current_version.strip().split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return datetime.datetime.now(datetime.timezone.utc).strftime("1.0.%Y%m%d%H%M")


def evaluate_onnx_champion_with_preds(
    model_dir: Path, test: SplitTensors
) -> Tuple[float, float, float, Dict[str, Any], np.ndarray]:
    """
    Evaluate the Champion in ONNX Runtime and also return the vector of predictions.
    Re-checks the file hashes; run_retrain_job verifies the signature right after the download.
    """
    import onnxruntime as ort

    onnx_path = model_dir / "model.onnx"
    meta = verify_model_dir(model_dir, None, require_signature=False)

    seq_n, exog_n = normalize_zscore(test.seq, test.exog, meta["scaler"])
    so = ort.SessionOptions()
    so.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=so, providers=["CPUExecutionProvider"])
    delta_preds = sess.run(None, {"seq": seq_n, "exog": exog_n})[0].reshape(-1)

    g_pred = test.g_now + delta_preds
    g_true = test.g_now + test.y_delta
    rmse = float(np.sqrt(np.mean((g_pred - g_true) ** 2)))
    mae = float(np.mean(np.abs(g_pred - g_true)))
    acc = float(np.mean(to_class(g_pred) == test.risk_classes))
    return rmse, mae, acc, meta, g_pred


def load_champion_torch(model_dir: Path, hidden_dim: int = 64, atol: float = 1e-4) -> nn.Module:
    """
    Rebuild the Champion in PyTorch from its `model.onnx`, the only signed
    artifact the repository distributes (starting point of the fine-tuning).

    ONNX LSTM nodes keep the gates in the order (i, o, f, c) with the W|R biases concatenated;
    PyTorch uses (i, f, g, o) with separate biases. W, R and B of each LSTM node are read from
    the graph (also when the exporter derives them through intermediate nodes) and reordered. Fail-closed:
    if the rebuilt model does not reproduce ONNX Runtime within `atol`, it raises RuntimeError.
    """
    import onnx
    import onnxruntime as ort
    from onnx import helper, numpy_helper

    onnx_path = str(model_dir / "model.onnx")
    graph_model = onnx.load(onnx_path)
    values: Dict[str, np.ndarray] = {
        init.name: numpy_helper.to_array(init) for init in graph_model.graph.initializer
    }
    lstm_nodes = [n for n in graph_model.graph.node if n.op_type == "LSTM"]
    gemm_nodes = [n for n in graph_model.graph.node if n.op_type == "Gemm"]
    if len(lstm_nodes) != 2 or len(gemm_nodes) != 3:
        raise RuntimeError(
            f"Unexpected ONNX graph: {len(lstm_nodes)} LSTM and {len(gemm_nodes)} Gemm (expected 2 and 3)."
        )
    for node in gemm_nodes:
        attrs = {a.name: helper.get_attribute_value(a) for a in node.attribute}
        if attrs.get("transA", 0) != 0 or attrs.get("transB", 0) != 1:
            raise RuntimeError(f"Gemm {node.name} with unexpected transpositions: {attrs}.")

    # W, R, B tensors computed by intermediate nodes: they are exposed as outputs and read
    # with a dry run (they are constants, independent of the input).
    computed = [
        name for node in lstm_nodes for name in node.input[1:4] if name and name not in values
    ]
    if computed:
        for name in computed:
            graph_model.graph.output.append(
                helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, None)
            )
        probe = ort.InferenceSession(graph_model.SerializeToString(), providers=["CPUExecutionProvider"])
        outs = probe.run(
            computed,
            {
                "seq": np.zeros((1, SEQ_HISTORY_STEPS, 2), dtype=np.float32),
                "exog": np.zeros((1, len(EXOG)), dtype=np.float32),
            },
        )
        values.update(dict(zip(computed, outs, strict=True)))

    h = hidden_dim
    # ONNX (i, o, f, c) -> PyTorch (i, f, g, o)
    perm = np.concatenate([np.arange(0, h), np.arange(2 * h, 3 * h), np.arange(3 * h, 4 * h), np.arange(h, 2 * h)])
    state: Dict[str, np.ndarray] = {}
    for layer, node in enumerate(lstm_nodes):
        w = values[node.input[1]][0]
        r = values[node.input[2]][0]
        b = values[node.input[3]][0]
        state[f"lstm.weight_ih_l{layer}"] = w[perm]
        state[f"lstm.weight_hh_l{layer}"] = r[perm]
        state[f"lstm.bias_ih_l{layer}"] = b[: 4 * h][perm]
        state[f"lstm.bias_hh_l{layer}"] = b[4 * h:][perm]
    for node, prefix in zip(gemm_nodes, ("exog_net.0", "head.0", "head.2"), strict=True):
        state[f"{prefix}.weight"] = values[node.input[1]]
        state[f"{prefix}.bias"] = values[node.input[2]]

    model = GlucoseHybridLSTM(hidden_dim=hidden_dim)
    model.load_state_dict({k: torch.tensor(np.asarray(v, dtype=np.float32)) for k, v in state.items()})
    model.eval()

    rng = np.random.default_rng(0)
    seq = rng.normal(size=(64, SEQ_HISTORY_STEPS, 2)).astype(np.float32)
    exog = rng.normal(size=(64, len(EXOG))).astype(np.float32)
    ref = ort.InferenceSession(onnx_path, providers=["CPUExecutionProvider"]).run(
        None, {"seq": seq, "exog": exog}
    )[0].reshape(-1)
    with torch.no_grad():
        got = model(torch.from_numpy(seq), torch.from_numpy(exog)).numpy()
    max_diff = float(np.abs(ref - got).max())
    if max_diff > atol:
        raise RuntimeError(f"Rebuilt Champion differs from ONNX Runtime (max diff {max_diff:.2e}).")
    logger.info("Champion rebuilt from ONNX in PyTorch (max diff %.1e).", max_diff)
    return model


def train_and_export_challenger(
    train: SplitTensors,
    val: SplitTensors,
    test: SplitTensors,
    output_dir: Path,
    champion_version: str,
    trained_until: datetime.datetime,
    signing_private_pem: str = "",
    epochs: int = 12,
    batch_size: int = 128,
    champion_dir: Optional[Path] = None,
    champion_scaler: Optional[Dict[str, Any]] = None,
) -> Tuple[float, float, float, Dict[str, Any], np.ndarray]:
    """
    Train the Challenger on `train`, export it to ONNX and sign the Ed25519 manifest.

    With `champion_dir` and `champion_scaler` (the job's case) the Challenger is a fine-tuning
    of the Champion with its normalisation; without them it is trained from scratch with a scaler
    computed on `train`.
    """
    torch.manual_seed(42)
    np.random.seed(42)

    if champion_dir is not None and champion_scaler is not None:
        model = load_champion_torch(champion_dir)
        scaler = {k: list(champion_scaler[k]) for k in ("seq_mean", "seq_std", "exog_mean", "exog_std")}
        lr = FINETUNE_LR
    else:
        model = GlucoseHybridLSTM()
        scaler = build_zscore_scaler(train.seq, train.exog)
        lr = 1e-3
    s_tr, e_tr = normalize_zscore(train.seq, train.exog, scaler)
    s_va, e_va = normalize_zscore(val.seq, val.exog, scaler)
    s_te, e_te = normalize_zscore(test.seq, test.exog, scaler)

    loader = DataLoader(
        TensorDataset(torch.from_numpy(s_tr), torch.from_numpy(e_tr), torch.from_numpy(train.y_delta)),
        batch_size=batch_size,
        shuffle=True,
    )
    optimizer = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=1e-5)
    criterion = nn.MSELoss()

    # The starting point is already a candidate: fine-tuning keeps only the epochs that
    # improve validation over the Champion itself.
    best_rmse, _, _, _ = evaluate_model(model, s_va, e_va, val.y_delta, val.g_now, val.risk_classes)
    best_state = {k: v.clone() for k, v in model.state_dict().items()}
    for _epoch in range(1, epochs + 1):
        model.train()
        for b_seq, b_exog, b_y in loader:
            optimizer.zero_grad()
            loss = criterion(model(b_seq, b_exog), b_y)
            loss.backward()
            optimizer.step()
        val_rmse, _, _, _ = evaluate_model(model, s_va, e_va, val.y_delta, val.g_now, val.risk_classes)
        if val_rmse < best_rmse:
            best_rmse = val_rmse
            best_state = {k: v.clone() for k, v in model.state_dict().items()}

    if best_state is not None:
        model.load_state_dict(best_state)

    test_rmse, test_mae, test_acc, g_pred = evaluate_model(
        model, s_te, e_te, test.y_delta, test.g_now, test.risk_classes
    )
    baseline_rmse = float(np.sqrt(np.mean(test.y_delta ** 2)))
    baseline_acc = float(np.mean(to_class(test.g_now) == test.risk_classes))

    output_dir.mkdir(parents=True, exist_ok=True)
    onnx_path = output_dir / "model.onnx"
    export_onnx_model(
        model,
        torch.randn(1, SEQ_HISTORY_STEPS, 2),
        torch.randn(1, 14),
        str(onnx_path),
    )

    onnx_sha = sha256_file(str(onnx_path))
    integrity: Dict[str, str] = {"model.onnx": onnx_sha}
    data_path = output_dir / "model.onnx.data"
    if data_path.is_file():
        integrity["model.onnx.data"] = sha256_file(str(data_path))

    new_version = _bump_patch_version(champion_version)
    metadata: Dict[str, Any] = {
        "model_name": "OhioT1DM-GlucoseHybridLSTM",
        "model_version": new_version,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "trained_until": trained_until.isoformat(),
        "model_sha256": onnx_sha,
        "artifacts_integrity": integrity,
        "framework": "PyTorch -> ONNX Runtime",
        "clinical_task": "Forecasting Glucose at t+30 min (G(t+6)) and Risk Classification (OhioT1DM)",
        "prediction_target": "delta_glucose (mmol/L) -> G_pred = G(t) + delta_glucose",
        "test_metrics": {
            "test_rmse_mmol_l": round(test_rmse, 4),
            "test_rmse_mg_dl": round(test_rmse * MMOL_TO_MGDL, 2),
            "test_mae_mmol_l": round(test_mae, 4),
            "test_risk_class_accuracy": round(test_acc, 4),
            "baseline_persistence_rmse_mmol_l": round(baseline_rmse, 4),
            "baseline_persistence_accuracy": round(baseline_acc, 4),
        },
        "scaler": scaler,
        "risk_classes": RISK_CLASSES,
        "input_schema": {
            "glucose_history_steps": SEQ_HISTORY_STEPS,
            "glucose_history_interval_min": 5,
            "exogenous_features_count": 14,
            "exogenous_features": EXOG,
        },
    }
    if signing_private_pem:
        metadata["manifest_signature"] = sign_manifest_ed25519(metadata, signing_private_pem)
    (output_dir / "model_metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return test_rmse, test_mae, test_acc, metadata, g_pred


def fetch_training_rows(database_url: str) -> List[TrainingRow]:
    import psycopg

    rows: List[TrainingRow] = []
    with psycopg.connect(psycopg_dsn(database_url)) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pseudo_patient_id, recorded_at, glucose_mmol, insulin_u, cho_rate "
            "FROM v_training_cgm_series ORDER BY pseudo_patient_id, recorded_at ASC"
        )
        for pid, raw_at, g, ins, cho in cur.fetchall():
            rec_at = raw_at if raw_at.tzinfo else raw_at.replace(tzinfo=datetime.timezone.utc)
            rows.append(
                TrainingRow(
                    pseudo_patient_id=str(pid),
                    recorded_at=rec_at,
                    glucose_mmol=float(g),
                    insulin_u=float(ins),
                    cho_rate=float(cho),
                )
            )
    return rows


def _model_ssl_context() -> Optional[ssl.SSLContext]:
    ca_path = os.getenv("MODEL_CA_CERT_PATH", "")
    return ssl.create_default_context(cafile=ca_path) if ca_path else None


def _repo_put(repo_url: str, path: str, token: str, payload: Dict[str, Any], timeout: float):
    """Authenticated PUT to the Model Repository (TLS verified with the internal CA, when mounted)."""
    import httpx

    return httpx.put(repo_url.rstrip("/") + path, json=payload, headers={"X-Repo-Token": token},
                     verify=_model_ssl_context() or True, timeout=timeout)


def download_champion_artifacts(repo_url: str, target_dir: Path) -> Dict[str, Any]:
    """Download the active version (by explicit version) and return the repository manifest."""
    repo = repo_url.rstrip("/")
    ctx = _model_ssl_context()
    with urllib.request.urlopen(f"{repo}/models/current/manifest", context=ctx, timeout=10.0) as resp:  # nosec B310
        manifest = json.loads(resp.read().decode("utf-8"))
    version = str(manifest.get("model_version", ""))
    if not re.match(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$", version):
        raise ValueError(f"Invalid version in the manifest: {version!r}")
    target_dir.mkdir(parents=True, exist_ok=True)
    for fname in manifest.get("files", []):
        if fname not in {"model.onnx", "model.onnx.data", "model_metadata.json"}:
            continue
        with urllib.request.urlopen(f"{repo}/models/versions/{version}/{fname}", context=ctx, timeout=15.0) as art:  # nosec B310
            (target_dir / fname).write_bytes(art.read())
    return manifest


def publish_challenger_artifacts(repo_url: str, token: str, challenger_dir: Path) -> dict:
    import base64

    payload = {
        "metadata_b64": base64.b64encode((challenger_dir / "model_metadata.json").read_bytes()).decode("ascii"),
        "onnx_b64": base64.b64encode((challenger_dir / "model.onnx").read_bytes()).decode("ascii"),
    }
    data_path = challenger_dir / "model.onnx.data"
    if data_path.is_file():
        payload["data_b64"] = base64.b64encode(data_path.read_bytes()).decode("ascii")

    resp = _repo_put(repo_url, "/models/publish", token, payload, timeout=20.0)
    if resp.is_error:
        # The repository explains the refusal (checksum, signature, existing version): it goes into the job log.
        logger.error("Publication refused by the Model Repository (HTTP %s): %s", resp.status_code, resp.text[:500])
    resp.raise_for_status()
    return resp.json()


def publish_quality_report(repo_url: str, token: str, report: Dict[str, Any]) -> None:
    """The run report stays in the Model Repository: the SLA monitor reads its status."""
    try:
        _repo_put(repo_url, "/reports", token, report, timeout=10.0).raise_for_status()
    except Exception as exc:
        logger.error("Quality report not saved in the Model Repository: %s", exc)


def run_retrain_job(
    database_url: str,
    model_repo_url: str,
    repo_upload_token: str,
    signing_private_pem: str = "",
    min_sequences: int = 200,
    min_test_windows: int = 50,
    min_rmse_improvement: float = 0.005,
    max_acc_regression: float = 0.01,
    epochs: int = 12,
) -> str:
    """
    Weekly run: verification of the Champion in service, check of its quality on the
    week's forecasts, then training and publication of the Challenger. The quality
    report, with the outcome of the run, goes to the Model Repository even when the run fails.
    """
    rows = fetch_training_rows(database_url)
    work_dir = Path(tempfile.mkdtemp(prefix="retrain_"))
    quality: Optional[Dict[str, Any]] = None
    outcome = "failed"
    try:
        champion_dir = work_dir / "champion"
        repo_manifest = download_champion_artifacts(model_repo_url, champion_dir)
        # The Challenger starts from the Champion's weights and is signed by the trainer: a Champion
        # tampered with in the repository would come out with a valid signature. Its signature
        # is therefore verified first, with the public key derived from the signing key.
        verify_model_dir(champion_dir, public_pem_from_private(signing_private_pem))
        champ_meta_raw = json.loads((champion_dir / "model_metadata.json").read_text(encoding="utf-8"))

        # Before training: in-service quality of the Champion on the week's forecasts.
        now = datetime.datetime.now(datetime.timezone.utc)
        quality = check_champion_quality(
            fetch_recent_forecasts(database_url, now - datetime.timedelta(days=QUALITY_WINDOW_DAYS)),
            champ_meta_raw, now,
        )
        log = logger.warning if quality["status"] == "alert" else logger.info
        log("In-service quality of Champion %s: %s (forecasts=%d, RMSE=%s, accuracy=%s) %s",
            quality["champion_version"], quality["status"].upper(), quality["n_forecasts"],
            quality["rmse_mmol_l"], quality["band_accuracy"], "; ".join(quality["reasons"]))

        outcome = _train_and_publish_challenger(
            rows, champion_dir, work_dir / "challenger", repo_manifest,
            trained_until=_parse_iso_utc(champ_meta_raw.get("trained_until")),
            model_repo_url=model_repo_url, repo_upload_token=repo_upload_token,
            signing_private_pem=signing_private_pem, min_sequences=min_sequences,
            min_test_windows=min_test_windows, min_rmse_improvement=min_rmse_improvement,
            max_acc_regression=max_acc_regression, epochs=epochs,
        )
        return outcome
    finally:
        if quality is not None:
            quality["retrain_outcome"] = outcome
            publish_quality_report(model_repo_url, repo_upload_token, quality)
        shutil.rmtree(work_dir, ignore_errors=True)


def _train_and_publish_challenger(
    rows: List[TrainingRow],
    champion_dir: Path,
    challenger_dir: Path,
    repo_manifest: Dict[str, Any],
    trained_until: Optional[datetime.datetime],
    model_repo_url: str,
    repo_upload_token: str,
    signing_private_pem: str,
    min_sequences: int,
    min_test_windows: int,
    min_rmse_improvement: float,
    max_acc_regression: float,
    epochs: int,
) -> str:
    """Train the Challenger from the Champion, run the gate and publish; returns the run outcome."""
    if not rows:
        logger.info("No rows available in v_training_cgm_series: retraining skipped.")
        return "skipped"

    train, val, test = build_temporal_splits_from_series(rows, trained_until=trained_until)
    total_windows = len(train.y_delta) + len(val.y_delta) + len(test.y_delta)
    logger.info(
        "Training Zone (trained_until=%s, simulated demo data if >2020): read %d rows -> "
        "windows train=%d, val=%d, test=%d (total=%d)",
        trained_until.isoformat() if trained_until else "none",
        len(rows),
        len(train.y_delta),
        len(val.y_delta),
        len(test.y_delta),
        total_windows,
    )
    if total_windows < min_sequences or len(train.y_delta) == 0 or len(val.y_delta) == 0 or len(test.y_delta) < min_test_windows:
        logger.info(
            "Not enough windows (total=%d<%d or test=%d<%d): retraining skipped.",
            total_windows, min_sequences, len(test.y_delta), min_test_windows,
        )
        return "skipped"

    champ_rmse, champ_mae, champ_acc, champ_meta, champ_pred = evaluate_onnx_champion_with_preds(
        champion_dir, test
    )
    logger.info(
        "Current Champion (%s): RMSE=%.4f mmol/L | MAE=%.4f | RiskAcc=%.2f%%",
        champ_meta.get("model_version", "unknown"),
        champ_rmse,
        champ_mae,
        champ_acc * 100.0,
    )

    max_ts = max(r.recorded_at for r in rows)
    chal_rmse, chal_mae, chal_acc, chal_meta, chal_pred = train_and_export_challenger(
        train, val, test, challenger_dir,
        # After a rollback the active version is not the highest: numbering starts from the highest
        # one kept, because published versions are immutable and never reused.
        str(repo_manifest.get("latest_version") or champ_meta.get("model_version", "1.0.0")),
        trained_until=max_ts, signing_private_pem=signing_private_pem, epochs=epochs,
        # Champion fine-tuning with its normalisation.
        champion_dir=champion_dir,
        champion_scaler=champ_meta["scaler"],
    )
    logger.info(
        "Candidate Challenger (%s): RMSE=%.4f mmol/L | MAE=%.4f | RiskAcc=%.2f%%",
        chal_meta["model_version"],
        chal_rmse,
        chal_mae,
        chal_acc * 100.0,
    )

    g_true = test.g_now + test.y_delta
    publishable, ci = bootstrap_promotion_decision(
        g_true=g_true,
        champ_pred=champ_pred,
        chal_pred=chal_pred,
        target_classes=test.risk_classes,
        min_rmse_improvement=min_rmse_improvement,
        max_acc_regression=max_acc_regression,
        min_test_windows=min_test_windows,
    )
    logger.info(
        "Bootstrap 95%% CI (n=%d): ΔRMSE=%.4f [%.4f, %.4f] mmol/L | ΔAcc=%.4f [%.4f, %.4f]",
        int(ci["n_test"]),
        ci["rmse_gain"], ci["rmse_gain_ci_lo"], ci["rmse_gain_ci_hi"],
        ci["acc_diff"], ci["acc_diff_ci_lo"], ci["acc_diff_ci_hi"],
    )
    logger.info(
        "Hypoglycemia detected (n=%d): Champion %.1f%% | Challenger %.1f%% (maximum loss %.0f points)",
        int(ci["hypo_windows"]),
        ci["hypo_sensitivity_champion"] * 100.0,
        ci["hypo_sensitivity_challenger"] * 100.0,
        MAX_HYPO_SENSITIVITY_DROP * 100.0,
    )
    logger.info(
        "Hypoglycemia alerts: Champion %d (false %d) | Challenger %d (false %d); detected by only one: "
        "Challenger %d, Champion %d, McNemar p=%.4g (not part of the gate)",
        int(ci["hypo_alerts_champion"]), int(ci["hypo_false_alerts_champion"]),
        int(ci["hypo_alerts_challenger"]), int(ci["hypo_false_alerts_challenger"]),
        int(ci["hypo_detected_only_challenger"]), int(ci["hypo_detected_only_champion"]),
        ci["hypo_mcnemar_p"],
    )

    # The Challenger is always published, with the gate outcome in the signed manifest:
    # the final decision belongs to the administrator (make model-promote). A version that did not
    # pass the gate is promoted only with explicit confirmation and a reason.
    meta_path = challenger_dir / "model_metadata.json"
    chal_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    chal_meta["promotion_gate"] = build_gate_record(
        publishable, ci, champ_meta.get("model_version", "unknown"),
        min_rmse_improvement=min_rmse_improvement, max_acc_regression=max_acc_regression,
    )
    chal_meta.pop("manifest_signature", None)
    chal_meta["manifest_signature"] = sign_manifest_ed25519(chal_meta, signing_private_pem)
    meta_path.write_text(json.dumps(chal_meta, indent=2, ensure_ascii=False), encoding="utf-8")

    res = publish_challenger_artifacts(model_repo_url, repo_upload_token, challenger_dir)
    if publishable:
        logger.info("[✓] Challenger PUBLISHED, gate PASSED: awaiting promotion (%s).", res)
        return "published_gate_passed"
    logger.info(
        "[!] Challenger PUBLISHED, gate NOT passed (95%% CI, point thresholds or hypoglycemia): "
        "it stays pending and is promoted only with explicit confirmation by the administrator (%s).", res,
    )
    return "published_gate_failed"


def main() -> int:
    parser = argparse.ArgumentParser(description="Training Zone CronJob: retraining Champion/Challenger.")
    parser.add_argument("--epochs", type=int, default=int(os.getenv("TRAIN_EPOCHS", "12")))
    parser.add_argument("--min-sequences", type=int, default=int(os.getenv("MIN_TRAINING_SEQUENCES", "200")))
    parser.add_argument("--min-test-windows", type=int, default=int(os.getenv("MIN_TEST_WINDOWS", "50")))
    parser.add_argument(
        "--min-rmse-improvement",
        type=float,
        default=float(os.getenv("MIN_RMSE_IMPROVEMENT", "0.005")),
    )
    parser.add_argument(
        "--max-acc-regression",
        type=float,
        default=float(os.getenv("MAX_ACC_REGRESSION", "0.01")),
    )
    args = parser.parse_args()

    db_url = os.getenv("DATABASE_URL", "")
    repo_url = os.getenv("MODEL_REPO_URL", "http://diabetes-model-repo")
    token = os.getenv("MODEL_REPO_UPLOAD_TOKEN", "")
    signing_priv = os.getenv("MODEL_SIGNING_PRIVATE_KEY_PEM", "").replace("\\n", "\n")
    if not db_url or not token or "BEGIN PRIVATE KEY" not in signing_priv:
        logger.error("[FAIL-CLOSED] DATABASE_URL, MODEL_REPO_UPLOAD_TOKEN or MODEL_SIGNING_PRIVATE_KEY_PEM missing.")
        return 1

    outcome = run_retrain_job(
        database_url=db_url,
        model_repo_url=repo_url,
        repo_upload_token=token,
        signing_private_pem=signing_priv,
        min_sequences=args.min_sequences,
        min_test_windows=args.min_test_windows,
        min_rmse_improvement=args.min_rmse_improvement,
        max_acc_regression=args.max_acc_regression,
        epochs=args.epochs,
    )
    logger.info("Retraining job outcome: %s", outcome)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
