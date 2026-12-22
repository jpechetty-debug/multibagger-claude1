from __future__ import annotations

import json
import ast
import sys
from contextlib import nullcontext
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from modules.scoring import ml_score

pytestmark = pytest.mark.ml


class _FrameResult:
    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame

    def to_pandas(self) -> pd.DataFrame:
        return self._frame.copy()


class _LakeQuery:
    def select(self, *_args):
        return self

    def unique(self):
        return self

    def collect(self) -> pd.DataFrame:
        return pd.DataFrame({"symbol": ["AAA"]})


class _FeatureStore:
    def __init__(self, frame: pd.DataFrame) -> None:
        self.lake = type("Lake", (), {"query_all": lambda _self, _name: _LakeQuery()})()
        self._frame = frame

    def generate_training_dataset(self, *_args) -> _FrameResult:
        return _FrameResult(self._frame)


class _Model:
    def fit(self, *_args, **_kwargs):
        return self


class _Explainer:
    expected_value = 0.125

    def __init__(self, _model) -> None:
        pass


def _training_frame(rows: int = 24) -> pd.DataFrame:
    frame = pd.DataFrame(
        np.zeros((rows, len(ml_score.FEATURES))),
        columns=ml_score.FEATURES,
    )
    frame["forward_return"] = np.linspace(-0.1, 0.2, rows)
    return frame


def test_train_hybrid_model_saves_walk_forward_report(monkeypatch, tmp_path):
    frame = _training_frame()
    reports: list[dict] = []

    monkeypatch.setattr("modules.target_engineering.load_pit_with_features", lambda: frame)
    monkeypatch.setattr(ml_score, "_build_training_frame", lambda _raw: frame)
    monkeypatch.setattr("modules.holdout.split_holdout", lambda data: (data, pd.DataFrame()))
    monkeypatch.setattr(
        ml_score,
        "walk_forward_validate",
        lambda _data: {"status": "OK", "folds": 2, "reason": "test"},
    )
    monkeypatch.setattr(ml_score, "_save_walk_forward_report", reports.append)
    monkeypatch.setattr(ml_score, "_make_xgb_regressor", _Model)
    monkeypatch.setattr(ml_score, "check_shap_dominance", lambda *_a, **_k: (True, "OK", {}))
    monkeypatch.setattr(ml_score, "_get_shap", lambda: type("FakeShap", (), {"TreeExplainer": _Explainer}))
    monkeypatch.setattr(ml_score.joblib, "dump", lambda *_a, **_k: None)
    monkeypatch.setattr(ml_score, "MODEL_PATH", str(tmp_path / "model.pkl"))
    monkeypatch.setattr(ml_score, "CLASSIFIER_PATH", str(tmp_path / "classifier.pkl"))
    monkeypatch.setattr(ml_score, "SHAP_CACHE_PATH", str(tmp_path / "shap.json"))

    assert ml_score.train_hybrid_model() is True
    assert reports == [{
        "status": "OK",
        "folds": 2,
        "reason": "test",
        "source_rows": len(frame),
        "eligible_snapshots": len(frame),
        "labeled_rows": len(frame),
        "horizon_months": ml_score.TARGET_HORIZON_MONTHS,
        "model_promoted": True,
        "is_bootstrap": False,
        "shap_dominance": {
            "checked": True,
            "passes_threshold": True,
            "top_feature": None,
            "top_feature_share": None,
            "threshold": ml_score.SHAP_DOMINANCE_THRESHOLD,
        },
    }]


def test_training_defers_promotion_when_walk_forward_is_skipped(monkeypatch, tmp_path):
    frame = _training_frame()
    reports = []
    model_path = tmp_path / "model.pkl"
    model_path.write_bytes(b"existing")
    monkeypatch.setattr("modules.target_engineering.load_pit_with_features", lambda: frame)
    monkeypatch.setattr(ml_score, "_build_training_frame", lambda _raw: frame)
    monkeypatch.setattr("modules.holdout.split_holdout", lambda data: (data, pd.DataFrame()))
    monkeypatch.setattr(ml_score, "walk_forward_validate", lambda _data: {"status": "SKIPPED", "reason": "no folds"})
    monkeypatch.setattr(ml_score, "load_walk_forward_report", lambda: {"is_bootstrap": True})
    monkeypatch.setattr(ml_score, "_save_walk_forward_report", reports.append)
    monkeypatch.setattr(ml_score, "MODEL_PATH", str(model_path))
    assert ml_score.train_hybrid_model() is False
    assert model_path.read_bytes() == b"existing"
    assert reports[0]["model_promoted"] is False
    assert reports[0]["is_bootstrap"] is True


@pytest.mark.parametrize("mature_label", [False, True])
def test_validation_cli_rebuilds_artifacts_without_model_promotion(monkeypatch, tmp_path, mature_label):
    import polars as pl
    from scripts import train_hybrid_model
    from modules.scoring import walk_forward

    raw = _training_frame(1).drop(columns=["forward_return"])
    raw["symbol"] = ["AAA.NS"]
    raw["as_of_date"] = pd.to_datetime(["2025-01-01"])
    raw["snapshot_date"] = raw["as_of_date"]
    raw["pit_price"] = 100.0
    raw.attrs["source_rows"] = 2
    quotes = [("AAA.NS", "2025-01-02", 100.0)]
    if mature_label:
        quotes.append(("AAA.NS", "2025-04-02", 112.0))
    prices = pd.DataFrame(quotes, columns=["symbol", "date", "close"])
    prices["date"] = pd.to_datetime(prices["date"])
    dataset_dir = tmp_path / "dataset"
    report_path = tmp_path / "walk_forward.json"
    model = tmp_path / "existing.pkl"
    model.write_bytes(b"original model")
    monkeypatch.setattr(train_hybrid_model, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(walk_forward, "WALK_FORWARD_REPORT_PATH", str(report_path))
    monkeypatch.setattr(ml_score, "MODEL_PATH", str(model))
    monkeypatch.setattr("modules.target_engineering.load_pit_with_features", lambda: raw)
    monkeypatch.setattr("modules.data_layer.price_history.load_closes", lambda: prices)
    monkeypatch.setattr(sys, "argv", ["train_hybrid_model.py", "--validate", "--dataset-dir", str(dataset_dir)])

    with pytest.raises(SystemExit) as exited:
        train_hybrid_model.main()
    assert exited.value.code == 0
    features = pl.read_parquet(dataset_dir / "verified_features.parquet")
    labels = pl.read_parquet(dataset_dir / "labeled_returns.parquet")
    assert features.height == 1 and features.schema["symbol"] == pl.String
    assert labels.height == int(mature_label) and labels.schema["symbol"] == pl.String
    assert "label_end_date" in labels.columns
    if mature_label:
        assert labels["forward_return"][0] == pytest.approx(0.12)
    report = json.loads((dataset_dir / "walk_forward.json").read_text(encoding="utf-8"))
    assert report == json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "SKIPPED" and report["model_promoted"] is False
    assert report["labeled_rows"] == int(mature_label)
    assert model.read_bytes() == b"original model"


def test_bootstrap_writes_shap_cache(monkeypatch, tmp_path):
    frame = _training_frame()
    frame["symbol"] = [f"S{i}" for i in range(len(frame))]

    monkeypatch.setattr(
        "modules.data_layer.db_utils.get_db_connection",
        lambda _name: nullcontext(object()),
    )
    monkeypatch.setattr(ml_score.pd, "read_sql", lambda *_a, **_k: frame.copy())
    monkeypatch.setattr(ml_score, "compute_features_batch", lambda data: data)
    monkeypatch.setattr(ml_score, "_make_xgb_regressor", _Model)
    monkeypatch.setattr(ml_score, "check_shap_dominance", lambda *_a, **_k: (True, "OK", {}))
    monkeypatch.setattr(ml_score, "_get_shap", lambda: type("FakeShap", (), {"TreeExplainer": _Explainer}))
    monkeypatch.setattr(ml_score.joblib, "dump", lambda *_a, **_k: None)
    monkeypatch.setattr(ml_score, "_save_walk_forward_report", lambda _report: None)
    monkeypatch.setattr(ml_score, "MODEL_PATH", str(tmp_path / "model.pkl"))
    monkeypatch.setattr(ml_score, "SHAP_CACHE_PATH", str(tmp_path / "shap.json"))

    assert ml_score.bootstrap_synthetic_model() is True
    assert json.loads((tmp_path / "shap.json").read_text()) == {
        "expected_value": 0.125,
        "bootstrap": True,
    }


def test_ml_safe_float_preserves_default_and_rejects_non_finite_values():
    assert ml_score.safe_float("[12.5]", default=-1.0) == 12.5
    assert ml_score.safe_float(float("nan"), default=7.0) == 7.0


def test_optional_ml_packages_are_not_imported_at_module_scope():
    tree = ast.parse(Path(ml_score.__file__).read_text(encoding="utf-8"))
    eager = {
        alias.name.split(".")[0]
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(node.module or "")])
    }
    assert eager.isdisjoint({"shap", "xgboost", "optuna"})
