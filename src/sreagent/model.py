from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.base import clone
from sklearn.ensemble import IsolationForest
from sklearn.impute import SimpleImputer
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_recall_curve,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.preprocessing import RobustScaler


@dataclass
class TrainingSummary:
    rows: int
    hosts: int
    timestamps: int
    positive_rows: int
    positive_timestamps: int
    label_source: str
    validation_mode: str
    threshold: float
    average_precision: float
    roc_auc: float
    precision: float
    recall: float
    f1: float
    production_validated: bool


def _new_lgbm(n_estimators: int = 600) -> LGBMClassifier:
    return LGBMClassifier(
        objective="binary",
        n_estimators=n_estimators,
        learning_rate=0.03,
        num_leaves=31,
        min_child_samples=20,
        subsample=0.8,
        colsample_bytree=0.8,
        reg_alpha=0.1,
        reg_lambda=1.0,
        class_weight="balanced",
        random_state=42,
        n_jobs=-1,
        verbosity=-1,
    )


def _best_threshold(y_true: np.ndarray, probability: np.ndarray) -> float:
    precision, recall, thresholds = precision_recall_curve(y_true, probability)
    if thresholds.size == 0:
        return 0.5
    f1 = 2 * precision[:-1] * recall[:-1] / np.maximum(
        precision[:-1] + recall[:-1], 1e-12
    )
    return float(thresholds[int(np.nanargmax(f1))])


def _metrics(y_true: np.ndarray, probability: np.ndarray, threshold: float) -> dict[str, float]:
    prediction = (probability >= threshold).astype(int)
    return {
        "average_precision": float(average_precision_score(y_true, probability)),
        "roc_auc": float(roc_auc_score(y_true, probability)),
        "precision": float(precision_score(y_true, prediction, zero_division=0)),
        "recall": float(recall_score(y_true, prediction, zero_division=0)),
        "f1": float(f1_score(y_true, prediction, zero_division=0)),
    }


def _cross_validated_lgbm(
    X: pd.DataFrame,
    y: np.ndarray,
    groups: np.ndarray,
) -> tuple[np.ndarray, int]:
    group_frame = pd.DataFrame({"group": groups, "label": y}).groupby("group")["label"].max()
    positive_groups = int(group_frame.sum())
    negative_groups = int((group_frame == 0).sum())
    n_splits = min(3, positive_groups, negative_groups)
    if n_splits < 2:
        raise ValueError(
            "LightGBM needs at least two degraded timestamps and two healthy timestamps. "
            f"Found {positive_groups} degraded and {negative_groups} healthy timestamps."
        )

    splitter = StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=42)
    out_of_fold = np.full(len(y), np.nan, dtype=float)
    best_iterations: list[int] = []
    for train_index, valid_index in splitter.split(X, y, groups):
        estimator = _new_lgbm()
        estimator.fit(
            X.iloc[train_index],
            y[train_index],
            eval_set=[(X.iloc[valid_index], y[valid_index])],
            eval_metric="binary_logloss",
            callbacks=[lgb.early_stopping(75, verbose=False)],
        )
        out_of_fold[valid_index] = estimator.predict_proba(X.iloc[valid_index])[:, 1]
        best_iterations.append(estimator.best_iteration_ or estimator.n_estimators_)

    if np.isnan(out_of_fold).any():
        raise RuntimeError("Cross-validation did not score every training row")
    return out_of_fold, max(30, int(np.median(best_iterations)))


def train_hybrid_model(
    feature_frame: pd.DataFrame,
    feature_columns: list[str],
    output_path: str | Path,
    availability_threshold: float = 0.999,
) -> TrainingSummary:
    if "availability" not in feature_frame.columns:
        raise ValueError(
            "An availability export is required for the initial supervised LightGBM target"
        )

    usable = feature_frame.dropna(subset=["availability"]).copy()
    y = (usable["availability"].to_numpy(dtype=float) < availability_threshold).astype(int)
    if np.unique(y).size != 2:
        raise ValueError("Availability data must contain both healthy and degraded observations")

    X = usable[feature_columns].astype(float)
    groups = usable["timestamp"].astype(str).to_numpy()
    out_of_fold, final_iterations = _cross_validated_lgbm(X, y, groups)
    threshold = _best_threshold(y, out_of_fold)
    metric_values = _metrics(y, out_of_fold, threshold)

    lgbm_model = _new_lgbm(n_estimators=final_iterations)
    lgbm_model.fit(X, y)

    healthy_X = X.iloc[np.flatnonzero(y == 0)]
    imputer = SimpleImputer(strategy="median")
    scaler = RobustScaler()
    transformed_healthy = scaler.fit_transform(imputer.fit_transform(healthy_X))
    isolation_model = IsolationForest(
        n_estimators=400,
        max_samples=min(256, len(transformed_healthy)),
        contamination="auto",
        random_state=42,
        n_jobs=-1,
    )
    isolation_model.fit(transformed_healthy)
    reference_scores = np.sort(-isolation_model.score_samples(transformed_healthy))

    timestamp_labels = usable.groupby("timestamp")["availability"].min() < availability_threshold
    positive_timestamps = int(timestamp_labels.sum())
    summary = TrainingSummary(
        rows=len(usable),
        hosts=int(usable["host"].nunique()),
        timestamps=int(usable["timestamp"].nunique()),
        positive_rows=int(y.sum()),
        positive_timestamps=positive_timestamps,
        label_source=f"availability < {availability_threshold}",
        validation_mode="stratified grouped CV by timestamp",
        threshold=threshold,
        production_validated=positive_timestamps >= 20,
        **metric_values,
    )

    bundle: dict[str, Any] = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "feature_columns": feature_columns,
        "availability_threshold": availability_threshold,
        "lgbm_model": lgbm_model,
        "isolation_imputer": imputer,
        "isolation_scaler": scaler,
        "isolation_model": isolation_model,
        "isolation_reference_scores": reference_scores,
        "alert_threshold": threshold,
        "summary": asdict(summary),
    }
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, output_path)
    output_path.with_suffix(".metrics.json").write_text(
        json.dumps(asdict(summary), indent=2), encoding="utf-8"
    )
    return summary


def load_bundle(path: str | Path) -> dict[str, Any]:
    return joblib.load(path)


def _novelty_percentile(scores: np.ndarray, reference: np.ndarray) -> np.ndarray:
    return np.searchsorted(reference, scores, side="right") / max(len(reference), 1)


def score_bundle(bundle: dict[str, Any], feature_frame: pd.DataFrame) -> pd.DataFrame:
    columns: list[str] = bundle["feature_columns"]
    X = feature_frame.reindex(columns=columns).astype(float)

    known_probability = bundle["lgbm_model"].predict_proba(X)[:, 1]
    transformed = bundle["isolation_scaler"].transform(
        bundle["isolation_imputer"].transform(X)
    )
    novelty_score = -bundle["isolation_model"].score_samples(transformed)
    novelty_percentile = _novelty_percentile(
        novelty_score, bundle["isolation_reference_scores"]
    )

    output = feature_frame[["timestamp", "host"]].copy()
    output["known_risk_probability"] = known_probability
    output["novelty_percentile"] = novelty_percentile
    output["known_pattern_alert"] = known_probability >= bundle["alert_threshold"]
    output["novel_pattern_alert"] = novelty_percentile >= 0.99
    output["alert"] = output["known_pattern_alert"] | output["novel_pattern_alert"]
    return output

