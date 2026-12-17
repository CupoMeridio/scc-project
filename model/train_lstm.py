#!/usr/bin/env python3
"""
===============================================================================
FILE: model/train_lstm.py
PURPOSE: Complete offline training pipeline (Task A) and ONNX export
DATASET: OhioT1DM Preprocessed (GlucoseClassification/)
CLINICAL GOAL:
    Forecast glucose 30 minutes ahead (time horizon t+6) and
    classify the glycemic risk automatically (7 clinical classes).
    
    REGULATORY AND CLINICAL NOTE (Software as a Medical Device - SaMD):
    As the course instructor clarified, insulin dosing is the sole responsibility
    of the medical staff. The algorithm makes no therapeutic decision on drug
    dosing: it acts as an Early Warning System that alerts the patient to
    impending hypoglycemia or hyperglycemia.
    
    ANNOUNCED FUTURE EXOGENOUS VARIABLES:
    In clinical diabetes applications, meals and insulin boluses are entered
    by the patient before they are consumed.
    The features I(t+k) and CHO(t+k) for k in [1..6] (next 30 minutes) are
    therefore exogenous variables known at time t (announced by the patient).
===============================================================================
"""

import argparse  # Command-line parameters (e.g. --epochs, --data)
import datetime  # Timestamps recording the exact training date
import inspect  # Inspects the torch.onnx.export signature (PyTorch >=2.9 compatibility, dynamo=False)
import json  # Serialises and saves the metadata and the normalisation parameters
import os  # Folders and paths on the filesystem
from typing import Any, Dict, NamedTuple, Tuple

import numpy as np  # Scientific computing and tensor handling
import pandas as pd  # Structured handling and analysis of tabular data (DataFrames)

# PyTorch: Deep Learning framework
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

# =============================================================================
# 1. CLINICAL FEATURES AND MEDICAL THRESHOLDS
# =============================================================================

# GLUCOSE HISTORY (13 time steps of 5 minutes = 60 minutes of monitoring):
# G(t-12) is the measurement of 60 minutes ago, G(t) is the current measurement.
G_HIST = [f"G(t-{k})" for k in range(12, 0, -1)] + ["G(t)"]

# GLUCOSE VARIATION HISTORY (dG):
# The instantaneous rate at which blood glucose rises or falls.
# dG(t-m-1) = G(t-m) - G(t-m-1). For the first time step G(t-12) the dataset has no
# previous measurement, so the first value is None (initialised to 0.0).
DG_HIST = [None] + [f"dG(t-{m + 1})" for m in range(11, -1, -1)]

# EXOGENOUS FEATURES (14 values):
# Insulin I(t) and carbohydrates taken at the current time CHO(t),
# plus the doses and meals planned/announced for the next 6 steps of 5 min (t+1 .. t+6 = 30 min).
EXOG = ["I(t)", "CHO(t)"] + [f"{v}(t+{k})" for k in range(1, 7) for v in ("I", "CHO")]

# TARGET VARIABLES:
# TARGET: continuous glucose value at 30 minutes (G(t+6)) in mmol/L.
# CLASS_TARGET: discrete risk class computed by the official OhioT1DM dataset.
TARGET = "G(t+6)"
CLASS_TARGET = "RiskClass(t+6)"

# SIGNALS LEFT OUT OF THE ANALYSIS:
# ST(t) = Skin Temperature
# EA(t) = Electrodermal Activity
# HR(t) = Heart Rate
# In the dataset they are often constant (= 1) or unavailable in production, so they are dropped
# to keep noise out of the network gradient (they are not among the columns read).

# INTERNATIONAL CLINICAL THRESHOLDS FOR TYPE 1 DIABETES (in mmol/L):
# 1 mmol/L equals 18.018 mg/dL.
# - Class 1: [0.0, 3.0)  -> Severe Hypoglycemia (immediate risk of losing consciousness)
# - Class 2: [3.0, 3.9)  -> Mild/Moderate Hypoglycemia (fast-acting sugars needed)
# - Class 3: [3.9, 5.0)  -> Low pre-meal safety band
# - Class 4: [5.0, 7.8)  -> OPTIMAL TARGET (euglycemia for a diabetic patient)
# - Class 5: [7.8, 10.0) -> Slightly above target (acceptable post-meal hyperglycemia)
# - Class 6: [10.0, 13.9) -> High Hyperglycemia (monitoring needed)
# - Class 7: [13.9, +inf) -> Severe Hyperglycemia (risk of diabetic ketoacidosis - DKA)
from common import CLASS_BINS, MMOL_TO_MGDL, RISK_CLASSES
from common.dataset_split import SPLIT_GAP_ROWS, heldout_start, ohio_csv_paths
from common.model_integrity import sha256_file
from common.normalization import build_zscore_scaler, normalize_zscore


def to_class(glucose_mmol: np.ndarray) -> np.ndarray:
    """
    Assign each continuous glucose value (in mmol/L) to its
    discrete risk class (1 to 7).
    
    Vectorised version of common.classify_glucose (same CLASS_BINS boundaries):
    np.digitize splits the values into half-open intervals [a, b); adding 1
    turns the indices 0..6 into the classes 1..7.
    """
    return np.digitize(glucose_mmol, CLASS_BINS[1:-1]) + 1


def export_onnx_model(
    model: nn.Module,
    dummy_seq: torch.Tensor,
    dummy_exog: torch.Tensor,
    onnx_path: str,
) -> None:
    """Export the LSTM network to ONNX (opset 18, compatible with PyTorch <2.5 and >=2.9)."""
    model.eval()
    extra_kwargs: Dict[str, Any] = {}
    if "dynamo" in inspect.signature(torch.onnx.export).parameters:
        # PyTorch 2.9+ defaults to dynamo=True (which needs onnxscript, not installed in the trainer).
        extra_kwargs["dynamo"] = False
    torch.onnx.export(
        model,
        (dummy_seq, dummy_exog),
        onnx_path,
        export_params=True,
        opset_version=18,
        do_constant_folding=True,
        input_names=["seq", "exog"],
        output_names=["delta_glucose"],
        dynamic_axes={
            "seq": {0: "batch_size"},
            "exog": {0: "batch_size"},
            "delta_glucose": {0: "batch_size"},
        },
        **extra_kwargs,
    )


# =============================================================================
# 2. DATA LOADING AND TRAINING TENSORS
# =============================================================================

def load_patient_csvs(data_dir: str, split: str) -> list[pd.DataFrame]:
    """
    Find and load every CSV file of the given split
    ('training' or 'testing') for each of the 12 patients.
    
    PARAMETERS:
    - data_dir (str): path of the folder holding the patient folders.
    - split (str): 'training' for the training data, 'testing' for the final validation.
    
    RETURNS:
    - frames (list[pd.DataFrame]): list of pandas DataFrames, one per patient.
    """
    csv_paths = ohio_csv_paths(data_dir, split)
        
    frames = []
    for path in csv_paths:
        df = pd.read_csv(path)
        # Keeps the patient identifier (e.g. '540') for per-patient analyses
        patient_id = os.path.basename(os.path.dirname(path))
        df["patient"] = patient_id
        frames.append(df)
        
    print(f"[✓] Loaded {len(frames)} CSV files for split '{split}' from {data_dir}")
    return frames


def extract_features_and_targets(df: pd.DataFrame):
    """
    Extract the structured numeric matrices from the raw DataFrame:
    1. Temporal branch (LSTM): sequence of 13 time steps with 2 channels [Glucose, Delta_Glucose].
    2. Exogenous branch (Dense MLP): 14 features of present and future carbohydrates and insulin.
    3. Target (Delta G): glucose change at 30 minutes from the current time.
    
    MATHEMATICAL FORMULATION OF THE TARGET:
    Predicting G(t+6) directly risks the model learning the trivial function f(x) = x,
    because glucose at t+6 is strongly correlated with G(t).
    Predicting the change instead:
        delta_y = G(t+6) - G(t)
    forces the network to learn the biological DYNAMICS (effect of meals and insulin).
    At runtime the predicted value is simply:
        G_pred(t+6) = G(t) + delta_y_pred
    """
    # 1. Glucose history [N, 13]
    g = df[G_HIST].to_numpy(np.float32)
    
    # 2. Glucose change history [N, 13] (the first time step is filled with 0.0)
    dg = np.stack(
        [np.zeros(len(df), dtype=np.float32) if col is None else df[col].to_numpy(np.float32)
         for col in DG_HIST],
        axis=1
    )
    
    # Concatenated along the third axis (features per timestamp): final shape [N, 13, 2]
    # This tensor is the time series fed to the LSTM
    seq = np.stack([g, dg], axis=2)
    
    # 3. Exogenous features [N, 14]: current insulin and meals, and those announced for the next 30 min
    exog = df[EXOG].to_numpy(np.float32)
    
    # 4. Current glucose G(t) [N]
    g_now = df["G(t)"].to_numpy(np.float32)
    
    # 5. Differential target: delta_y = G(t+6) - G(t)
    y_delta = df[TARGET].to_numpy(np.float32) - g_now
    
    # 6. Target clinical risk class (1 to 7)
    target_classes = df[CLASS_TARGET].to_numpy(int)
    
    return seq, exog, y_delta, g_now, target_classes


# =============================================================================
# 3. NEURAL NETWORK ARCHITECTURE: GlucoseHybridLSTM
# =============================================================================

class GlucoseHybridLSTM(nn.Module):
    """
    Hybrid neural network for multivariate time series with exogenous signals:
    
    1. LSTM module (Long Short-Term Memory):
       - Models the non-linear temporal dependencies and the glucose trend of the last 60 minutes.
       - input_size = 2: for each time step it reads the pair [Glucose, dG rate].
       - hidden_size = 64: size of the memory cell's internal state.
       - num_layers = 2: two stacked recurrent layers to extract higher-level patterns.
       - dropout = 0.2: regularisation against overfitting.
       - batch_first = True: the first tensor axis is the batch dimension [Batch, Seq, Features].
       
    2. Exogenous module (Dense MLP):
       - Processes the 14 tabular insulin and carbohydrate values (known in advance).
       - Linear(14, 32) -> ReLU(): projects carbohydrates and insulin into a 32-dimensional latent space.
       
    3. Regression head:
       - Concatenates the last LSTM hidden state (64 dims) with the exogenous embedding (32 dims) = 96 dims.
       - Linear(96, 32) -> ReLU() -> Linear(32, 1): produces the final scalar delta_y (estimated change).
    """
    def __init__(self, n_seq_features: int = 2, n_exog_features: int = 14, hidden_dim: int = 64):
        super().__init__()
        
        # Recurrent branch (LSTM) for the sequential time series
        self.lstm = nn.LSTM(
            input_size=n_seq_features,
            hidden_size=hidden_dim,
            num_layers=2,
            batch_first=True,
            dropout=0.2
        )
        
        # Feed-forward branch for the instantaneous and future exogenous variables
        self.exog_net = nn.Sequential(
            nn.Linear(n_exog_features, 32),
            nn.ReLU()
        )
        
        # Multimodal fusion and regression head
        self.head = nn.Sequential(
            nn.Linear(hidden_dim + 32, 32),
            nn.ReLU(),
            nn.Linear(32, 1)
        )

    def forward(self, seq: torch.Tensor, exog: torch.Tensor) -> torch.Tensor:
        """
        Forward pass:
        - seq: tensor of shape [BatchSize, 13, 2]
        - exog: tensor of shape [BatchSize, 14]
        - Returns: tensor of shape [BatchSize] with the delta_y estimate.
        """
        # lstm_out: output of every time step
        # h: tensor of the final hidden states [num_layers, BatchSize, hidden_dim]
        _, (h, _) = self.lstm(seq)
        
        # h[-1] selects the last LSTM layer for each batch element: shape [BatchSize, hidden_dim]
        lstm_embedding = h[-1]
        
        # Exogenous embedding: shape [BatchSize, 32]
        exog_embedding = self.exog_net(exog)
        
        # Fusion of the two branches by concatenation along the feature axis: shape [BatchSize, 96]
        fused = torch.cat([lstm_embedding, exog_embedding], dim=1)
        
        # Final estimate, with the superfluous dimension removed: shape [BatchSize]
        delta_pred = self.head(fused).squeeze(1)
        return delta_pred


# =============================================================================
# 4. CLINICAL PERFORMANCE EVALUATION (METRICS)
# =============================================================================

def evaluate_model(model: nn.Module, seq: np.ndarray, exog: np.ndarray,
                   y_delta_true: np.ndarray, g_now: np.ndarray, target_classes: np.ndarray):
    """
    Run inference on the validation or test set and compute the clinical metrics:
    - RMSE (Root Mean Square Error) in mmol/L and mg/dL: penalises large errors.
    - MAE (Mean Absolute Error) in mmol/L: mean absolute error.
    - Accuracy over the 7 risk classes: share of cases where the estimated clinical band
      matches the patient's actual band.
    """
    model.eval()
    with torch.no_grad():
        # NumPy arrays converted to PyTorch tensors for inference
        seq_tensor = torch.from_numpy(seq)
        exog_tensor = torch.from_numpy(exog)
        delta_preds = model(seq_tensor, exog_tensor).numpy()
        
    # Absolute estimated glucose: G_pred = G(t) + delta_pred
    g_predicted = g_now + delta_preds
    # Actual glucose: G_true = G(t) + delta_true
    g_actual = g_now + y_delta_true
    
    # 1. Root Mean Square Error (RMSE)
    rmse = float(np.sqrt(np.mean((g_predicted - g_actual) ** 2)))
    
    # 2. Mean Absolute Error (MAE)
    mae = float(np.mean(np.abs(g_predicted - g_actual)))
    
    # 3. Risk band classification (1 to 7)
    predicted_classes = to_class(g_predicted)
    accuracy = float(np.mean(predicted_classes == target_classes))
    
    return rmse, mae, accuracy, g_predicted


# =============================================================================
# 5. TRAINING PIPELINE AND ONNX EXPORT (TASK A)
# =============================================================================

class SplitArrays(NamedTuple):
    """Matrices of a split: glucose sequence, exogenous inputs, delta target, G(t) and actual class."""
    seq: np.ndarray
    exog: np.ndarray
    y: np.ndarray
    g_now: np.ndarray
    cls: np.ndarray


def _load_chronological_splits(data_dir: str) -> Dict[str, pd.DataFrame]:
    """
    PHASE 1: Loading and chronological split per patient.
    For each of the 12 patients the records of the training file are in chronological order.
    The split is ordered in time: the first 80% of the samples for training and the remaining
    20% for internal validation, with no random shuffle that would contaminate the sequence.
    The official test set (*-testing) is fully disjoint in time (later days).
    """
    train_frames, val_frames = [], []
    for df_patient in load_patient_csvs(data_dir, "training"):
        split_idx = int(len(df_patient) * 0.8)
        train_frames.append(df_patient.iloc[:split_idx])
        # Gap of SPLIT_GAP_ROWS rows at the boundary: each row is a window of 19 readings
        # (12 of history, the current one and 6 of horizon), so skipping 18 of them no reading
        # of the last training window, target included, appears in a validation window.
        val_frames.append(df_patient.iloc[split_idx + SPLIT_GAP_ROWS:])

    # Official test set (provided by the course in the *-testing files)
    test_patient_frames = load_patient_csvs(data_dir, "testing")
    return {
        "train": pd.concat(train_frames, ignore_index=True),
        "val": pd.concat(val_frames, ignore_index=True),
        "test": pd.concat(test_patient_frames, ignore_index=True),
        # Held-out part (point 4, common/dataset_split.py): the second half of each testing CSV
        # never enters the cluster, so no retrained Challenger sees it. It is the benchmark
        # for comparing the Champion with any retrained model.
        "heldout": pd.concat(
            [df.iloc[heldout_start(len(df)):] for df in test_patient_frames], ignore_index=True
        ),
    }


def _normalized(split: SplitArrays, scaler: Dict[str, Any]) -> SplitArrays:
    seq, exog = normalize_zscore(split.seq, split.exog, scaler)
    return split._replace(seq=seq, exog=exog)


def _train_with_early_stopping(
    train: SplitArrays, val: SplitArrays, epochs: int, batch_size: int, max_patience: int = 5
) -> nn.Module:
    """
    PHASE 3: Neural network training with PyTorch, with early stopping on the validation
    RMSE: if it does not improve for max_patience epochs in a row, training stops and
    the model goes back to the weights of the best epoch.
    """
    # PyTorch DataLoader iterating over the data in mini-batches of 256 samples
    train_dataset = TensorDataset(
        torch.from_numpy(train.seq),
        torch.from_numpy(train.exog),
        torch.from_numpy(train.y)
    )
    train_loader = DataLoader(train_dataset, batch_size=batch_size, shuffle=True)

    model = GlucoseHybridLSTM()

    # Adam optimiser (Adaptive Moment Estimation) with learning rate = 0.001
    optimizer = torch.optim.Adam(model.parameters(), lr=1e-3, weight_decay=1e-5)

    # Loss: Mean Squared Error (MSE Loss) on the delta_y change
    criterion = nn.MSELoss()

    best_rmse = np.inf
    best_state_dict = None
    patience = 0

    print("\nTraining epochs:")
    for epoch in range(1, epochs + 1):
        model.train()
        running_loss = 0.0

        for batch_seq, batch_exog, batch_y in train_loader:
            optimizer.zero_grad() # Resets the gradients accumulated by the previous batch
            preds = model(batch_seq, batch_exog)
            loss = criterion(preds, batch_y)
            loss.backward() # Backpropagation of the gradient
            optimizer.step() # Weight update
            running_loss += loss.item() * len(batch_y)

        epoch_loss = running_loss / len(train.seq)

        # Validation metrics
        val_rmse, val_mae, val_acc, _ = evaluate_model(model, val.seq, val.exog, val.y, val.g_now, val.cls)

        print(
            f"Epoch {epoch:2d}/{epochs:2d} | Train Loss: {epoch_loss:.4f} | "
            f"Val RMSE: {val_rmse:.3f} mmol/L ({val_rmse * MMOL_TO_MGDL:.1f} mg/dL) | "
            f"Val MAE: {val_mae:.3f} | Class acc: {val_acc * 100:.1f}%"
        )

        # Early stopping and best-model checkpoint
        if val_rmse < best_rmse:
            best_rmse = val_rmse
            best_state_dict = {k: v.clone() for k, v in model.state_dict().items()}
            patience = 0
        else:
            patience += 1
            if patience >= max_patience:
                print(f"[!] Early stopping after epoch {epoch}: no improvement for {max_patience} epochs.")
                break

    # Restores the state with the best validation performance
    if best_state_dict is not None:
        model.load_state_dict(best_state_dict)
    return model


def _evaluate_with_baseline(model: nn.Module, split: SplitArrays) -> Dict[str, float]:
    """
    Metrics of the model and of the persistence baseline: the baseline naively assumes that in
    30 minutes glucose stays equal to the current value, G(t+6) = G(t), i.e. delta_y = 0.
    """
    rmse, mae, acc, _ = evaluate_model(model, split.seq, split.exog, split.y, split.g_now, split.cls)
    return {
        "rmse": rmse,
        "mae": mae,
        "acc": acc,
        "baseline_rmse": float(np.sqrt(np.mean(split.y ** 2))),
        "baseline_acc": float(np.mean(to_class(split.g_now) == split.cls)),
    }


def _metrics_record(m: Dict[str, float]) -> Dict[str, float]:
    """Rounded metrics as they appear in model_metadata.json."""
    return {
        "test_rmse_mmol_l": round(m["rmse"], 4),
        "test_rmse_mg_dl": round(m["rmse"] * MMOL_TO_MGDL, 2),
        "test_mae_mmol_l": round(m["mae"], 4),
        "test_risk_class_accuracy": round(m["acc"], 4),
        "baseline_persistence_rmse_mmol_l": round(m["baseline_rmse"], 4),
        "baseline_persistence_accuracy": round(m["baseline_acc"], 4),
    }


def _export_artifacts(model: nn.Module, output_dir: str) -> Tuple[str, Dict[str, str]]:
    """
    PHASE 5: Export to ONNX (Open Neural Network Exchange).
    CLOUD ARCHITECTURE RATIONALE:
    ONNX lets the production container use the lightweight C++ runtime
    'onnxruntime' without the whole PyTorch library.
    This shrinks the image from ~2 GB to ~150 MB,
    cutting cold start times and the number of security CVEs.
    Returns the graph hash and the hashes of all exported artifacts.
    """
    os.makedirs(output_dir, exist_ok=True)
    onnx_path = os.path.join(output_dir, "model.onnx")
    pt_path = os.path.join(output_dir, "lstm_glucose.pt")
    
    # Native PyTorch weights saved for future fine-tuning
    torch.save(model.state_dict(), pt_path)
    print(f"[✓] PyTorch weights saved: {pt_path}")
    
    # 'dummy' tensors (fake samples) used to trace the computational graph
    model.eval()
    dummy_seq = torch.randn(1, 13, 2, dtype=torch.float32)
    dummy_exog = torch.randn(1, 14, dtype=torch.float32)
    
    # torch.onnx.export:
    # - (dummy_seq, dummy_exog): tuple with the two inputs required by forward()
    # - input_names/output_names/dynamic_axes: ONNX graph contract (opset 18).
    # A model.onnx.data left by an earlier export would sit next to the new graph and
    # end up in the manifest without being used: it is removed before exporting.
    stale_data = onnx_path + ".data"
    if os.path.exists(stale_data):
        os.remove(stale_data)
    export_onnx_model(model, dummy_seq, dummy_exog, onnx_path)
    print(f"[✓] ONNX model exported: {onnx_path}")
    
    # SHA256 hashes of the artifacts for security audit (Supply Chain Security).
    # If PyTorch exported the weights to an external file (.data), its checksum is included too.
    model_sha256 = sha256_file(onnx_path)
    data_path = onnx_path + ".data"
    data_sha256 = sha256_file(data_path) if os.path.exists(data_path) else None
    
    artifacts_integrity = {
        "model.onnx": model_sha256
    }
    if data_sha256 is not None:
        artifacts_integrity["model.onnx.data"] = data_sha256
    return model_sha256, artifacts_integrity


def run_training_pipeline(data_dir: str, epochs: int, output_dir: str, batch_size: int = 256):
    """
    Run the whole training, validation and artifact export sequence:
    - load the data of the 12 patients;
    - chronological split per patient (minimises autoregressive data leakage);
    - standard normalisation with statistics computed on the training set only;
    - training with early stopping on the validation loss;
    - export to the open ONNX format;
    - JSON metadata manifest with the SHA-256 audit fingerprint.
    """
    # Fixed seed so training is fully reproducible
    torch.manual_seed(42)
    np.random.seed(42)
    
    print("\n" + "=" * 75)
    print(" CLINICAL MODEL TRAINING (OhioT1DM - Task A)")
    print("=" * 75)
    
    frames = _load_chronological_splits(data_dir)
    print(f"Samples extracted -> Training: {len(frames['train'])} | Validation: {len(frames['val'])} | Test: {len(frames['test'])}")

    # Numeric matrices
    raw = {name: SplitArrays(*extract_features_and_targets(df)) for name, df in frames.items()}

    # -------------------------------------------------------------------------
    # PHASE 2: Statistical normalisation (StandardScaler)
    # -------------------------------------------------------------------------
    # Neural networks and LSTMs converge much faster and more stably
    # when the input features have mean = 0 and standard deviation = 1.
    # ESSENTIAL: the statistics (mean and std) MUST be computed on the
    # training set only, then applied to validation, test and serving.
    scaler_metadata = build_zscore_scaler(raw["train"].seq, raw["train"].exog)
    norm = {name: _normalized(split, scaler_metadata) for name, split in raw.items()}

    model = _train_with_early_stopping(norm["train"], norm["val"], epochs, batch_size)

    # -------------------------------------------------------------------------
    # PHASE 4: Final evaluation on the official test set and baseline comparison
    # -------------------------------------------------------------------------
    test = _evaluate_with_baseline(model, norm["test"])
    print("\n" + "=" * 75)
    print(" FINAL RESULTS ON THE OFFICIAL TEST SET (OhioT1DM - later time windows):")
    print(f" LSTM model -> RMSE: {test['rmse']:.3f} mmol/L ({test['rmse'] * MMOL_TO_MGDL:.1f} mg/dL) | Class acc: {test['acc'] * 100:.1f}%")
    print(f" Persistence baseline -> RMSE: {test['baseline_rmse']:.3f} mmol/L ({test['baseline_rmse'] * MMOL_TO_MGDL:.1f} mg/dL) | Class acc: {test['baseline_acc'] * 100:.1f}%")
    print("=" * 75)

    heldout = _evaluate_with_baseline(model, norm["heldout"])
    heldout_windows = len(norm["heldout"].y)
    print(f" Held-out (second half of testing, never in the cluster, {heldout_windows} windows) -> "
          f"RMSE: {heldout['rmse']:.3f} mmol/L ({heldout['rmse'] * MMOL_TO_MGDL:.1f} mg/dL) | Class acc: {heldout['acc'] * 100:.1f}%")
    print("=" * 75)

    model_sha256, artifacts_integrity = _export_artifacts(model, output_dir)

    # -------------------------------------------------------------------------
    # PHASE 6: Unified metadata file (model_metadata.json)
    # -------------------------------------------------------------------------
    metadata_path = os.path.join(output_dir, "model_metadata.json")
    full_metadata = {
        "model_name": "OhioT1DM-GlucoseHybridLSTM",
        "model_version": "1.0.0",
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        # The Champion is trained only on the OhioT1DM training CSVs, which have no calendar
        # dates: every reading in the cluster (seed and simulator, with current times) is
        # therefore later. Retraining uses this value to separate history from new data.
        "trained_until": "2020-01-01T00:00:00+00:00",
        "model_sha256": model_sha256,
        "artifacts_integrity": artifacts_integrity,
        "framework": "PyTorch -> ONNX Runtime",
        "clinical_task": "Forecasting Glucose at t+30 min (G(t+6)) and Risk Classification (OhioT1DM)",
        "prediction_target": "delta_glucose (mmol/L) -> G_pred = G(t) + delta_glucose",
        "test_metrics": _metrics_record(test),
        # Held-out benchmark: comparable with any model retrained in the cluster.
        "heldout_test_metrics": {**_metrics_record(heldout), "windows": int(heldout_windows)},
        "scaler": scaler_metadata,
        "risk_classes": RISK_CLASSES,
        "input_schema": {
            "glucose_history_steps": 13,
            "glucose_history_interval_min": 5,
            "exogenous_features_count": 14,
            "exogenous_features": EXOG
        }
    }
    
    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(full_metadata, f, indent=2, ensure_ascii=False)
        
    print(f"[✓] Unified metadata saved to: {metadata_path}")
    print(f"[✓] SHA-256 integrity: {model_sha256}")
    print("=" * 75)
    print(" TRAINING AND EXPORT COMPLETED (Task A done)")
    print("=" * 75 + "\n")
    return full_metadata


# =============================================================================
# SCRIPT ENTRY POINT
# =============================================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Offline training of the clinical LSTM model on the OhioT1DM dataset with ONNX export."
    )
    parser.add_argument(
        "--data",
        type=str,
        default="Diabetes/GlucoseClassification",
        help="Folder holding the patient files (default: Diabetes/GlucoseClassification)"
    )
    parser.add_argument(
        "--epochs",
        type=int,
        default=25,
        help="Maximum number of training epochs (default: 25)"
    )
    parser.add_argument(
        "--out",
        type=str,
        default="model",
        help="Destination folder for the compiled ONNX model and the metadata (default: model)"
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=256,
        help="Mini-batch size for gradient descent (default: 256)"
    )
    
    args = parser.parse_args()
    run_training_pipeline(
        data_dir=args.data,
        epochs=args.epochs,
        output_dir=args.out,
        batch_size=args.batch_size
    )
