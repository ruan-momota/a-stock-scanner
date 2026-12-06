"""日线近似验证，统计价格变化而非实际交易收益。"""

import json
import math
from pathlib import Path

import pandas as pd

from src import config, database, features


def historical_signals(history, *, clv_min=None, turnover_min=None, position_max=None):
    daily = features.calculate_daily_features(history)
    grouped = daily.groupby("symbol", sort=False)
    for horizon in config.RETURN_DAYS:
        daily[f"return_{horizon}d"] = grouped.close.shift(-horizon) / daily.close - 1
    for column, output, method in [
        ("high", "mfe_20d", "max"),
        ("low", "mae_20d", "min"),
    ]:
        future = grouped[column].transform(
            lambda values, method=method: getattr(
                values.iloc[::-1].shift(1).rolling(20), method
            )().iloc[::-1]
        )
        daily[output] = future / daily.close - 1
    mask = features.low_position_mask(daily, position_max)
    mask &= daily.volume_ratio_daily >= config.VOLUME_RATIO_MIN
    if clv_min is not None:
        mask &= daily.clv > clv_min
    if turnover_min is not None:
        mask &= daily.turnover >= turnover_min
    return daily.loc[mask].reset_index(drop=True)


def summarize(signals):
    rows = []
    for horizon in config.RETURN_DAYS:
        values = signals[f"return_{horizon}d"].dropna()
        rows.append(
            {
                "交易日": horizon,
                "样本数": len(values),
                "平均收益": values.mean(),
                "收益中位数": values.median(),
                "上涨比例": (values > 0).mean(),
                "下跌比例": (values < 0).mean(),
            }
        )
    excursions = signals[["mfe_20d", "mae_20d"]].dropna()
    return pd.DataFrame(rows), {
        "信号数": len(signals),
        "完整20日样本数": len(excursions),
        "平均MFE": excursions.mfe_20d.mean(),
        "平均MAE": excursions.mae_20d.mean(),
    }


def run_and_export(
    connection,
    *,
    clv_min: float | None = None,
    turnover_min: float | None = None,
    position_max: float | None = None,
) -> tuple[pd.DataFrame, dict, Path]:
    history = database.load_daily(connection)
    if history.empty:
        raise ValueError("还没有日线数据，请先运行 init。")
    stocks = database.load_stocks(connection)
    history = history.loc[history.symbol.isin(stocks["symbol"])]
    signals = historical_signals(
        history,
        clv_min=clv_min,
        turnover_min=turnover_min,
        position_max=position_max,
    )
    summary, excursions = summarize(signals)
    output = config.DB_PATH.parent / "backtest"
    output.mkdir(exist_ok=True)
    signals.to_csv(output / "signals.csv", index=False)
    summary.to_csv(output / "summary.csv", index=False)
    (output / "excursions.json").write_text(
        json.dumps(
            {
                key: None if isinstance(value, float) and math.isnan(value) else value
                for key, value in excursions.items()
            },
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ),
        encoding="utf-8",
    )
    return summary, excursions, output
