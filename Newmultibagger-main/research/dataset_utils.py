"""One source of validated PIT features and realized return labels for research."""

import pandas as pd

from modules.target_engineering import build_training_targets, load_pit_with_features
from modules.scoring.ml_score import TARGET_HORIZON_MONTHS


def load_evaluation_dataset(start_date: str = None, end_date: str = None) -> pd.DataFrame:
    """Load verified snapshots with the same adjusted-price labels as production training."""
    data = build_training_targets(load_pit_with_features(), horizon_months=TARGET_HORIZON_MONTHS)
    if start_date:
        data = data[data["as_of_date"] >= pd.Timestamp(start_date)]
    if end_date:
        data = data[(data["as_of_date"] <= pd.Timestamp(end_date)) &
                    (data["label_end_date"] <= pd.Timestamp(end_date))]
    return data
