#!/usr/bin/env python3
"""
FILE: model/retrain_pipeline.py
RUOLO: Pipeline di retraining nella Training Zone con regola Champion vs Challenger (V4).

- Legge SOLO dalla vista pseudonimizzata PostgreSQL `v_training_cgm_series` (ruolo `saas_trainer`).
- Separa i dati tramite `trained_until` del Champion: il test set valuta SOLO finestre
  successive a `trained_until` (dati mai visti dal Champion; nella demo sono simulati),
  mentre il Challenger può addestrarsi su storico + porzione iniziale dei nuovi dati.
- Cosa è simulato (punto 4, common/dataset_split.py): nel cluster entrano solo le righe di
  replay, cioè la prima metà di ogni CSV `*-ws-testing`, rilette dal seed e dal simulatore
  di sensore e microinfusore. Il Champion non le ha mai viste (è addestrato sui CSV di
  training), quindi per il retraining sono dati nuovi. La seconda metà di ogni CSV di
  testing (held-out) non entra mai nel cluster: nessun Challenger si addestra sul benchmark
  usato da `train_lstm.py` per `heldout_test_metrics`.
- Il Challenger non parte da zero: è il Champion (ricostruito dal suo ONNX firmato) con
  un fine-tuning sui dati nuovi, con la stessa normalizzazione. Addestrato da zero sui soli
  dati del cluster, poche migliaia di finestre, sarebbe sempre peggiore del Champion.
- Applica bootstrap appaiato sulle finestre di test (IC 95%) prima di pubblicare:
    RMSE_gain_CI_lo >= MIN_RMSE_IMPROVEMENT AND Acc_diff_CI_lo >= -MAX_ACC_REGRESSION,
  e il Challenger non deve riconoscere peggio le ipoglicemie (MAX_HYPO_SENSITIVITY_DROP).
- Firma il manifest JSON con chiave privata Ed25519 (presente SOLO nella Training Zone).
- Pubblica soltanto: la versione resta in attesa nel Model Repository finché l'amministratore
  non la mette in servizio (`make model-promote`). Il job non ha permessi sull'orchestratore
  né accesso di rete al kube-apiserver.
"""

import argparse
import datetime
import json
import logging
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
from common.model_integrity import public_pem_from_private, sha256_file, verify_model_dir
from common.model_signing import sign_manifest_ed25519
from model.quality_check import QUALITY_WINDOW_DAYS, check_champion_quality, fetch_recent_forecasts, psycopg_dsn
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
# Una finestra copre 19 letture (12 di storia, l'attuale e 6 di orizzonte): fra l'ultima
# finestra di un insieme e la prima del successivo si saltano 18 finestre, così nessuna
# lettura (nemmeno un target) compare in due insiemi diversi.
WINDOW_GAP_STEPS = SEQ_HISTORY_STEPS - 1 + HORIZON_STEPS
# Fine-tuning del Champion: passo piccolo, per adattare il modello ai dati nuovi senza
# dimenticare quanto appreso sull'intero dataset di training (che non è nel cluster).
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


def build_temporal_splits_from_series(
    rows: Sequence[TrainingRow],
    trained_until: Optional[datetime.datetime] = None,
) -> Tuple[SplitTensors, SplitTensors, SplitTensors]:
    """
    Costruisce finestre temporali valide (passo 5 min) per ciascun `pseudo_patient_id`.
    Se `trained_until` è specificato, tutte le finestre con target `<= trained_until`
    entrano solo in `train` (storico); `val` e `test` vengono estratti esclusivamente
    dalle finestre con target `> trained_until` con gap di sicurezza di 30 minuti.
    """
    grouped: Dict[str, List[TrainingRow]] = {}
    for row in rows:
        grouped.setdefault(row.pseudo_patient_id, []).append(row)

    train_buckets: List[Tuple[np.ndarray, np.ndarray, float, float, int]] = []
    val_buckets: List[Tuple[np.ndarray, np.ndarray, float, float, int]] = []
    test_buckets: List[Tuple[np.ndarray, np.ndarray, float, float, int]] = []

    for pid in sorted(grouped):
        series = sorted(grouped[pid], key=lambda r: r.recorded_at)
        n = len(series)
        if n < SEQ_HISTORY_STEPS + HORIZON_STEPS + 10:
            continue

        hist_windows: List[Tuple[np.ndarray, np.ndarray, float, float, int]] = []
        new_windows: List[Tuple[np.ndarray, np.ndarray, float, float, int]] = []
        for idx in range(SEQ_HISTORY_STEPS - 1, n - HORIZON_STEPS):
            valid = True
            for j in range(idx - (SEQ_HISTORY_STEPS - 1), idx + HORIZON_STEPS):
                dt_s = (series[j + 1].recorded_at - series[j].recorded_at).total_seconds()
                if abs(dt_s - STEP_SECONDS) > STEP_TOLERANCE_SECONDS:
                    valid = False
                    break
            if not valid:
                continue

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
            y_delta_val = g_target_val - g_now_val
            target_cls = int(to_class(np.array([g_target_val], dtype=np.float32))[0])
            target_ts = series[idx + HORIZON_STEPS].recorded_at
            item = (seq_item, exog_item, y_delta_val, g_now_val, target_cls)

            if trained_until is not None and target_ts <= trained_until:
                hist_windows.append(item)
            else:
                new_windows.append(item)

        if trained_until is not None and hist_windows:
            train_buckets.extend(hist_windows)
            w_len = len(new_windows)
            if w_len >= 12:
                i_val = int(w_len * 0.30)
                i_test = int(w_len * 0.50)
                train_buckets.extend(new_windows[:i_val])
                if i_val + WINDOW_GAP_STEPS < i_test:
                    val_buckets.extend(new_windows[i_val + WINDOW_GAP_STEPS : i_test])
                if i_test + WINDOW_GAP_STEPS < w_len:
                    test_buckets.extend(new_windows[i_test + WINDOW_GAP_STEPS :])
        else:
            w_len = len(new_windows)
            if w_len < 20:
                continue
            i_val = int(w_len * 0.50)
            i_test = int(w_len * 0.65)
            train_buckets.extend(new_windows[:i_val])
            if i_val + WINDOW_GAP_STEPS < i_test:
                val_buckets.extend(new_windows[i_val + WINDOW_GAP_STEPS : i_test])
            if i_test + WINDOW_GAP_STEPS < w_len:
                test_buckets.extend(new_windows[i_test + WINDOW_GAP_STEPS :])

    def _pack(items: List[Tuple[np.ndarray, np.ndarray, float, float, int]]) -> SplitTensors:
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

    return _pack(train_buckets), _pack(val_buckets), _pack(test_buckets)


def should_promote_challenger(
    champion_rmse: float,
    champion_acc: float,
    challenger_rmse: float,
    challenger_acc: float,
    min_rmse_improvement: float = 0.005,
    max_acc_regression: float = 0.01,
) -> bool:
    """Regola di soglia puntuale Champion vs Challenger."""
    return (
        challenger_rmse <= (champion_rmse - min_rmse_improvement)
        and challenger_acc >= (champion_acc - max_acc_regression)
    )


# Ipoglicemie (classi 1-2, glicemia futura < 3,9 mmol/L): sono rare, quindi un Challenger
# può migliorare RMSE e accuratezza medie riconoscendole peggio. Non è ammessa una perdita
# di sensibilità superiore a 2 punti, e servono almeno 30 ipoglicemie nel test per valutarla.
MAX_HYPO_SENSITIVITY_DROP = 0.02
MIN_HYPO_WINDOWS = 30


def hypoglycemia_sensitivity(pred_glucose: np.ndarray, target_classes: np.ndarray) -> Tuple[int, float]:
    """
    (numero di ipoglicemie vere, quota di queste previste come ipoglicemia): una finestra è
    un'ipoglicemia se la classe a +30 min è 1 o 2, ed è riconosciuta se anche la classe
    prevista è 1 o 2, cioè se il paziente avrebbe ricevuto l'allerta.
    """
    hypo = np.asarray(target_classes) <= 2
    n_hypo = int(hypo.sum())
    if n_hypo == 0:
        return 0, 0.0
    return n_hypo, float(np.mean(to_class(np.asarray(pred_glucose)[hypo]) <= 2))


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
    Verifica la regola di promozione tramite bootstrap appaiato (IC 95%, seed 42):
    promuove SOLO se il test ha abbastanza finestre, le metriche puntuali migliorano,
    il limite inferiore dell'IC 95% su `RMSE_champ - RMSE_chal` supera la soglia e il
    Challenger non riconosce peggio le ipoglicemie (vedi `hypoglycemia_sensitivity`).
    """
    n = len(g_true)
    hypo_n, champ_sens = hypoglycemia_sensitivity(champ_pred, target_classes)
    _, chal_sens = hypoglycemia_sensitivity(chal_pred, target_classes)
    # Fail-closed: senza abbastanza ipoglicemie nel test non si può dire che il Challenger
    # le riconosca almeno quanto il Champion, quindi non si pubblica.
    hypo_ok = bool(
        hypo_n >= min_hypo_windows and chal_sens >= champ_sens - max_hypo_sensitivity_drop
    )
    hypo_stats = {
        "hypo_windows": float(hypo_n),
        "hypo_sensitivity_champion": champ_sens,
        "hypo_sensitivity_challenger": chal_sens,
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
    """Esito del gate scritto nel manifest firmato: è ciò che l'amministratore valuta."""
    return {
        "passed": bool(passed),
        "champion_version": str(champion_version),
        "criteria": {
            "min_rmse_improvement_ci_lo": min_rmse_improvement,
            "max_acc_regression_ci_lo": max_acc_regression,
            "max_hypo_sensitivity_drop": MAX_HYPO_SENSITIVITY_DROP,
            "min_hypo_windows": MIN_HYPO_WINDOWS,
        },
        "results": {k: (round(float(v), 4) if np.isfinite(v) else None) for k, v in stats.items()},
    }


def _bump_patch_version(current_version: str) -> str:
    parts = current_version.strip().split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return datetime.datetime.now(datetime.timezone.utc).strftime("1.0.%Y%m%d%H%M")


def _normalize(seq: np.ndarray, exog: np.ndarray, scaler: Dict[str, Any]) -> Tuple[np.ndarray, np.ndarray]:
    s_mean = np.array(scaler["seq_mean"], dtype=np.float32)
    s_std = np.array(scaler["seq_std"], dtype=np.float32)
    e_mean = np.array(scaler["exog_mean"], dtype=np.float32)
    e_std = np.array(scaler["exog_std"], dtype=np.float32)
    return (seq - s_mean) / s_std, (exog - e_mean) / e_std


def evaluate_onnx_champion_with_preds(
    model_dir: Path, test: SplitTensors
) -> Tuple[float, float, float, Dict[str, Any], np.ndarray]:
    """
    Valuta in ONNX Runtime il Champion e restituisce anche il vettore delle predizioni.
    Ricontrolla gli hash dei file; la firma la verifica run_retrain_job subito dopo il download.
    """
    import onnxruntime as ort

    onnx_path = model_dir / "model.onnx"
    meta = verify_model_dir(model_dir, None, require_signature=False)

    seq_n, exog_n = _normalize(test.seq, test.exog, meta["scaler"])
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
    Ricostruisce in PyTorch il Champion a partire dal suo `model.onnx`, cioè dall'unico
    artefatto firmato che il repository distribuisce (punto di partenza del fine-tuning).

    I nodi LSTM di ONNX tengono i gate nell'ordine (i, o, f, c) e i bias W|R concatenati;
    PyTorch usa (i, f, g, o) con bias separati. W, R e B di ogni nodo LSTM sono letti dal
    grafo (anche quando l'esportatore li ricava con nodi intermedi) e riordinati. Fail-closed:
    se il modello ricostruito non riproduce ONNX Runtime entro `atol`, solleva RuntimeError.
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
            f"Grafo ONNX inatteso: {len(lstm_nodes)} LSTM e {len(gemm_nodes)} Gemm (attesi 2 e 3)."
        )
    for node in gemm_nodes:
        attrs = {a.name: helper.get_attribute_value(a) for a in node.attribute}
        if attrs.get("transA", 0) != 0 or attrs.get("transB", 0) != 1:
            raise RuntimeError(f"Gemm {node.name} con trasposizioni inattese: {attrs}.")

    # Tensori W, R, B calcolati da nodi intermedi: si espongono come uscite e si leggono
    # con un'esecuzione a vuoto (sono costanti, non dipendono dall'input).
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
        values.update(dict(zip(computed, outs)))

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
    for node, prefix in zip(gemm_nodes, ("exog_net.0", "head.0", "head.2")):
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
        raise RuntimeError(f"Champion ricostruito diverso da ONNX Runtime (max diff {max_diff:.2e}).")
    logger.info("Champion ricostruito da ONNX in PyTorch (max diff %.1e).", max_diff)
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
    Addestra il Challenger su `train`, esporta in ONNX e firma il manifest Ed25519.

    Con `champion_dir` e `champion_scaler` (il caso del job) il Challenger è un fine-tuning
    del Champion con la sua normalizzazione; senza, è addestrato da zero con uno scaler
    calcolato su `train`.
    """
    torch.manual_seed(42)
    np.random.seed(42)

    if champion_dir is not None and champion_scaler is not None:
        model = load_champion_torch(champion_dir)
        scaler = {k: list(champion_scaler[k]) for k in ("seq_mean", "seq_std", "exog_mean", "exog_std")}
        lr = FINETUNE_LR
    else:
        model = GlucoseHybridLSTM()
        scaler = {
            "seq_mean": train.seq.mean(axis=(0, 1)).astype(float).tolist(),
            "seq_std": (train.seq.std(axis=(0, 1)) + 1e-6).astype(float).tolist(),
            "exog_mean": train.exog.mean(axis=0).astype(float).tolist(),
            "exog_std": (train.exog.std(axis=0) + 1e-6).astype(float).tolist(),
        }
        lr = 1e-3
    s_tr, e_tr = _normalize(train.seq, train.exog, scaler)
    s_va, e_va = _normalize(val.seq, val.exog, scaler)
    s_te, e_te = _normalize(test.seq, test.exog, scaler)

    loader = DataLoader(
        TensorDataset(torch.from_numpy(s_tr), torch.from_numpy(e_tr), torch.from_numpy(train.y_delta)),
        batch_size=batch_size,
        shuffle=True,
    )
    optimizer = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=1e-5)
    criterion = nn.MSELoss()

    # Il punto di partenza è già un candidato: il fine-tuning tiene solo le epoche che
    # migliorano la validazione rispetto al Champion stesso.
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
    with psycopg.connect(psycopg_dsn(database_url)) as conn:
        with conn.cursor() as cur:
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
    """PUT autenticato al Model Repository (TLS verificato con la CA interna, se montata)."""
    import httpx

    return httpx.put(repo_url.rstrip("/") + path, json=payload, headers={"X-Repo-Token": token},
                     verify=_model_ssl_context() or True, timeout=timeout)


def download_champion_artifacts(repo_url: str, target_dir: Path) -> Dict[str, Any]:
    """Scarica la versione attiva (per versione esplicita) e ritorna il manifest del repository."""
    repo = repo_url.rstrip("/")
    ctx = _model_ssl_context()
    with urllib.request.urlopen(f"{repo}/models/current/manifest", context=ctx, timeout=10.0) as resp:  # nosec B310
        manifest = json.loads(resp.read().decode("utf-8"))
    version = str(manifest.get("model_version", ""))
    if not re.match(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$", version):
        raise ValueError(f"Versione nel manifest non valida: {version!r}")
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
        # Il repository spiega il rifiuto (checksum, firma, versione esistente): va nel log del job.
        logger.error("Pubblicazione rifiutata dal Model Repository (HTTP %s): %s", resp.status_code, resp.text[:500])
    resp.raise_for_status()
    return resp.json()


def publish_quality_report(repo_url: str, token: str, report: Dict[str, Any]) -> None:
    """Il report del giro resta nel Model Repository: l'SLA monitor ne legge lo stato."""
    try:
        _repo_put(repo_url, "/reports", token, report, timeout=10.0).raise_for_status()
    except Exception as exc:
        logger.error("Report di qualità non salvato nel Model Repository: %s", exc)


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
    Giro settimanale: verifica del Champion in servizio, controllo della sua qualità sulle
    previsioni della settimana, poi training e pubblicazione del Challenger. Il report di
    qualità, con l'esito del giro, va al Model Repository anche se il giro fallisce.
    """
    rows = fetch_training_rows(database_url)
    work_dir = Path(tempfile.mkdtemp(prefix="retrain_"))
    quality: Optional[Dict[str, Any]] = None
    outcome = "failed"
    try:
        champion_dir = work_dir / "champion"
        repo_manifest = download_champion_artifacts(model_repo_url, champion_dir)
        # Il Challenger nasce dai pesi del Champion e viene firmato dal trainer: un Champion
        # alterato nel repository ne uscirebbe con una firma valida. Prima di usarlo se ne
        # verifica quindi la firma, con la chiave pubblica ricavata da quella di firma.
        verify_model_dir(champion_dir, public_pem_from_private(signing_private_pem))
        champ_meta_raw = json.loads((champion_dir / "model_metadata.json").read_text(encoding="utf-8"))

        # Prima del training: qualità in servizio del Champion sulle previsioni della settimana.
        now = datetime.datetime.now(datetime.timezone.utc)
        quality = check_champion_quality(
            fetch_recent_forecasts(database_url, now - datetime.timedelta(days=QUALITY_WINDOW_DAYS)),
            champ_meta_raw, now,
        )
        log = logger.warning if quality["status"] == "alert" else logger.info
        log("Qualità in servizio del Champion %s: %s (previsioni=%d, RMSE=%s, accuratezza=%s) %s",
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
    """Training del Challenger dal Champion, gate e pubblicazione; ritorna l'esito del giro."""
    if not rows:
        logger.info("Nessuna riga disponibile in v_training_cgm_series: retraining saltato.")
        return "skipped"

    train, val, test = build_temporal_splits_from_series(rows, trained_until=trained_until)
    total_windows = len(train.y_delta) + len(val.y_delta) + len(test.y_delta)
    logger.info(
        "Training Zone (trained_until=%s, demo dati simulati se >2020): lette %d righe -> "
        "finestre train=%d, val=%d, test=%d (tot=%d)",
        trained_until.isoformat() if trained_until else "none",
        len(rows),
        len(train.y_delta),
        len(val.y_delta),
        len(test.y_delta),
        total_windows,
    )
    if total_windows < min_sequences or len(train.y_delta) == 0 or len(val.y_delta) == 0 or len(test.y_delta) < min_test_windows:
        logger.info(
            "Finestre insufficienti (tot=%d<%d o test=%d<%d): retraining saltato.",
            total_windows, min_sequences, len(test.y_delta), min_test_windows,
        )
        return "skipped"

    champ_rmse, champ_mae, champ_acc, champ_meta, champ_pred = evaluate_onnx_champion_with_preds(
        champion_dir, test
    )
    logger.info(
        "Champion attuale (%s): RMSE=%.4f mmol/L | MAE=%.4f | RiskAcc=%.2f%%",
        champ_meta.get("model_version", "unknown"),
        champ_rmse,
        champ_mae,
        champ_acc * 100.0,
    )

    max_ts = max(r.recorded_at for r in rows)
    chal_rmse, chal_mae, chal_acc, chal_meta, chal_pred = train_and_export_challenger(
        train, val, test, challenger_dir,
        # Dopo un rollback la versione attiva non è la più alta: si numera dalla più alta
        # conservata, perché le versioni pubblicate sono immutabili e non si riusano.
        str(repo_manifest.get("latest_version") or champ_meta.get("model_version", "1.0.0")),
        trained_until=max_ts, signing_private_pem=signing_private_pem, epochs=epochs,
        # Fine-tuning del Champion con la sua normalizzazione.
        champion_dir=champion_dir,
        champion_scaler=champ_meta["scaler"],
    )
    logger.info(
        "Challenger candidato (%s): RMSE=%.4f mmol/L | MAE=%.4f | RiskAcc=%.2f%%",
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
        "Ipoglicemie riconosciute (n=%d): Champion %.1f%% | Challenger %.1f%% (perdita massima %.0f punti)",
        int(ci["hypo_windows"]),
        ci["hypo_sensitivity_champion"] * 100.0,
        ci["hypo_sensitivity_challenger"] * 100.0,
        MAX_HYPO_SENSITIVITY_DROP * 100.0,
    )

    # Il Challenger viene pubblicato in ogni caso, con l'esito del gate nel manifest firmato:
    # la decisione finale è dell'amministratore (make model-promote). Una versione che non
    # ha superato il gate si promuove solo con conferma esplicita e motivazione.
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
        logger.info("[✓] Challenger PUBBLICATO, gate SUPERATO: in attesa di promozione (%s).", res)
        return "published_gate_passed"
    logger.info(
        "[!] Challenger PUBBLICATO, gate NON superato (IC 95%%, soglie puntuali o ipoglicemie): "
        "resta in attesa e si promuove solo con conferma esplicita dell'amministratore (%s).", res,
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
        logger.error("[FAIL-CLOSED] DATABASE_URL, MODEL_REPO_UPLOAD_TOKEN o MODEL_SIGNING_PRIVATE_KEY_PEM mancanti.")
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
    logger.info("Esito job di retraining: %s", outcome)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
