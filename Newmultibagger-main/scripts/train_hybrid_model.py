#!/usr/bin/env python
# scripts/train_hybrid_model.py
# Sovereign AI — ML Meta-Model Training Entry Point
# Reproducibly retrains the XGBoost forward-return predictor.
#
# Usage:
#   python scripts/train_hybrid_model.py              # retrain if enough new data
#   python scripts/train_hybrid_model.py --force      # always retrain (full PIT pipeline)
#   python scripts/train_hybrid_model.py --bootstrap  # cold-start: train on multibaggers proxy
#   python scripts/train_hybrid_model.py --validate   # re-run WF validation only (no refit)
#   python scripts/train_hybrid_model.py --dry-run    # show status, do not train
#   python scripts/train_hybrid_model.py --status     # print last training metadata
#   python scripts/train_hybrid_model.py --importance # show feature importances

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from core.observability.logger import get_logger
    logger = get_logger("sovereign.scripts.train_ml")
except Exception:
    import logging
    logger = logging.getLogger("sovereign.scripts.train_ml")


def _print_json(obj: dict, label: str = "") -> None:
    if label:
        print(f"\n{label}")
    print(json.dumps(obj, indent=2, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Retrain Sovereign Hybrid XGBoost Meta-Model",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples
--------
  First-time setup (no PIT data yet):
    python scripts/train_hybrid_model.py --bootstrap

  Normal weekly retrain (triggered automatically by Celery beat):
    python scripts/train_hybrid_model.py --force

  Check what would happen without running:
    python scripts/train_hybrid_model.py --dry-run

  Inspect current model metrics:
    python scripts/train_hybrid_model.py --status
    python scripts/train_hybrid_model.py --importance
        """,
    )
    parser.add_argument("--force",      action="store_true", help="Force retraining regardless of data size")
    parser.add_argument("--bootstrap",  action="store_true", help="Cold-start: train on multibaggers proxy target (use when PIT data is empty)")
    parser.add_argument("--validate",   action="store_true", help="Re-run walk-forward validation only — no production refit")
    parser.add_argument("--optimize",   action="store_true", help="Run Optuna Bayesian hyperparameter search before training")
    parser.add_argument("--n-trials",   type=int, default=30, help="Number of Optuna trials (default: 30)")
    parser.add_argument("--dry-run",    action="store_true", help="Print status without training")
    parser.add_argument("--status",     action="store_true", help="Print last training metadata and walk-forward report")
    parser.add_argument("--importance", action="store_true", help="Print feature importances from trained model")
    parser.add_argument("--reconciled-db", type=Path, help="Use a reconciled review database for validation")
    parser.add_argument("--dataset-dir", type=Path, default=PROJECT_ROOT / "runtime" / "ml-validation",
                        help="Directory for rebuilt validation features, labels and report")
    args = parser.parse_args()
    if args.reconciled_db and not args.validate:
        parser.error("--reconciled-db requires --validate")

    # ── Ensure runtime/models dir exists ──────────────────────────────────────
    model_dir = PROJECT_ROOT / "runtime" / "models"
    model_dir.mkdir(parents=True, exist_ok=True)

    from modules.scoring.ml_score import (
        bootstrap_synthetic_model,
        get_feature_importance,
        model_is_trained,
    )
    from modules.scoring.walk_forward import (
        load_walk_forward_report,
        walk_forward_validate,
    )
    from modules.ml_ops import (
        check_retraining_trigger,
        get_last_training_info,
        initialize_ml_metadata,
        run_automated_training,
    )

    if not (args.validate or args.optimize):
        initialize_ml_metadata()

    # ── --status ──────────────────────────────────────────────────────────────
    if args.status:
        last = get_last_training_info()
        wf   = load_walk_forward_report()
        _print_json(last or {}, "Last Training Metadata")
        if wf:
            _print_json(wf, "Walk-Forward Report")
        else:
            print("\nNo walk-forward report found — model has never been trained.")
        sys.exit(0)

    # ── --importance ──────────────────────────────────────────────────────────
    if args.importance:
        if not model_is_trained():
            print("Model not trained yet.")
            print("Run: python scripts/train_hybrid_model.py --bootstrap")
            sys.exit(1)
        imp = get_feature_importance()
        _print_json(imp, "Feature Importances (gain-normalised)")
        sys.exit(0)

    # ── --dry-run ─────────────────────────────────────────────────────────────
    if args.dry_run:
        trained = model_is_trained()
        due     = check_retraining_trigger()
        last    = get_last_training_info()
        wf      = load_walk_forward_report()
        print(f"Model trained      : {trained}")
        print(f"Retraining due     : {due}")
        if trained:
            wf_status = (wf or {}).get("status", "unknown")
            print(f"WF report status   : {wf_status}")
        if last:
            print(f"Last trained at    : {last.get('trained_at')}")
            print(f"Record count       : {last.get('record_count')}")
            print(f"WF IC              : {last.get('spearman_ic')}")
        if not trained:
            print("\n⚠  No model file found.")
            print("   Quick start (cold-start):  python scripts/train_hybrid_model.py --bootstrap")
            print("   Full PIT training:         python scripts/train_hybrid_model.py --force")
        sys.exit(0)

    # ── --bootstrap ───────────────────────────────────────────────────────────
    if args.bootstrap:
        logger.info("Bootstrap mode: training on multibaggers proxy target…")
        ok = bootstrap_synthetic_model()
        if ok:
            print("✓ Bootstrap model saved to runtime/models/xgboost_meta_model.pkl")
            print("  This is a proxy model — replace it via --force when PIT data is available.")
        else:
            print("✗ Bootstrap failed — check that multibaggers table has ≥ 20 rows.")
            sys.exit(1)
        sys.exit(0)

    # ── --validate ────────────────────────────────────────────────────────────
    if args.validate:
        import duckdb

        from modules.scoring.ml_score import FEATURES, TARGET_HORIZON_MONTHS, _build_training_frame
        from modules.scoring.walk_forward import _save_walk_forward_report
        from modules.target_engineering import load_pit_with_features

        raw = (load_pit_with_features(str(args.reconciled_db.resolve()), reconciled=True)
               if args.reconciled_db else load_pit_with_features())
        labeled = _build_training_frame(raw)
        report = walk_forward_validate(labeled)
        report.update({
            "source": str(args.reconciled_db) if args.reconciled_db else "runtime/stocks.db",
            "source_rows": raw.attrs.get("source_rows", len(raw)),
            "eligible_snapshots": len(raw),
            "eligible_symbols": int(raw["symbol"].nunique()),
            "feature_non_null": {name: int(raw[name].notna().sum()) for name in FEATURES},
            "snapshot_exclusions": raw.attrs.get("snapshot_exclusions", {}),
            "snapshot_counts": {str(day.date()): int(count) for day, count in raw.groupby("as_of_date").size().items()},
            "labeled_rows": len(labeled),
            "horizon_months": TARGET_HORIZON_MONTHS,
            "model_promoted": False,
            "dataset_coverage": labeled.attrs.get("coverage", {}),
            "is_bootstrap": (load_walk_forward_report() or {}).get("is_bootstrap", False),
        })
        args.dataset_dir.mkdir(parents=True, exist_ok=True)
        # DuckDB is part of the application requirements and writes Parquet
        # directly, including empty datasets without an optional Arrow wheel.
        with duckdb.connect() as conn:
            for filename, frame in (
                ("verified_features.parquet", raw),
                ("labeled_returns.parquet", labeled),
            ):
                conn.register("validation_data", frame.assign(symbol=frame["symbol"].astype("string")))
                conn.execute("COPY validation_data TO ? (FORMAT PARQUET)", [str(args.dataset_dir / filename)])
        (args.dataset_dir / "walk_forward.json").write_text(
            json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        _save_walk_forward_report(report)
        _print_json(report, "Walk-Forward Validation Report")
        sys.exit(0)

    # ── Optuna optimization if requested ──────────────────────────────────────────
    if args.optimize:
        logger.info("Running Optuna hyperparameter optimization…")
        try:
            from modules.scoring.ml_score import _build_training_frame, optuna_optimize
            from modules.target_engineering import load_pit_with_features

            df = _build_training_frame(load_pit_with_features())
            if len(df) < 20:
                print(f"Not enough mature labeled rows for optimization ({len(df)} rows, need 20+).")
                sys.exit(1)

            best_params = optuna_optimize(
                df, n_trials=args.n_trials, cv_folds=3, timeout_seconds=600
            )

            # Save optimized params
            params_path = model_dir / "optuna_best_params.json"
            with open(params_path, "w") as fh:
                json.dump(best_params, fh, indent=2)
            print(f"\u2713 Best params saved to {params_path}")
            _print_json(best_params, "Optuna Best Parameters")

        except Exception as exc:
            print(f"Optuna optimization failed: {exc}")
            sys.exit(1)
        sys.exit(0)

    # ── Check trigger unless --force ────────────────────────────────────────────
    if not args.force:
        if not check_retraining_trigger():
            logger.info(
                "Not enough new PIT data to retrain. Use --force to override, "
                "or --bootstrap for a quick proxy model."
            )
            sys.exit(0)

    # ── Full train ────────────────────────────────────────────────────────────
    logger.info("Starting ML model retraining cycle…")
    success = run_automated_training()

    if success:
        wf = load_walk_forward_report() or {}
        logger.info(
            "ML retraining successful",
            path=str(model_dir / "xgboost_meta_model.pkl"),
            spearman_ic=wf.get("spearman_ic"),
            hit_rate=wf.get("hit_rate"),
            folds=wf.get("folds"),
            wf_status=wf.get("status"),
        )
        print(f"[OK] Model saved to {model_dir / 'xgboost_meta_model.pkl'}")
        if wf.get("status") == "BOOTSTRAP":
            print("  [!] Bootstrap model (proxy target) — will improve as PIT data accumulates.")
        elif wf.get("status") == "OK":
            print(f"  WF IC={wf.get('spearman_ic'):.4f}  hit_rate={wf.get('hit_rate'):.4f}  folds={wf.get('folds')}")
    else:
        logger.error("ML retraining failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
