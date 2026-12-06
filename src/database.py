"""业务表存储；旁边的 JSON 仅保存轻量运行状态。"""

import json
from datetime import date, datetime

import duckdb
import pandas as pd

from src import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS stocks (
    symbol VARCHAR PRIMARY KEY, name VARCHAR, market VARCHAR
);
CREATE TABLE IF NOT EXISTS daily_prices (
    symbol VARCHAR, date DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    volume DOUBLE, amount DOUBLE, turnover DOUBLE, adj_factor DOUBLE DEFAULT 1.0,
    PRIMARY KEY (symbol, date)
);
CREATE TABLE IF NOT EXISTS stock_pool (
    date DATE, symbol VARCHAR, name VARCHAR, close DOUBLE, position_120 DOUBLE,
    drawdown_120 DOUBLE, distance_low_60 DOUBLE, bottom_score DOUBLE,
    PRIMARY KEY (date, symbol)
);
CREATE TABLE IF NOT EXISTS scan_results (
    timestamp TIMESTAMP, symbol VARCHAR, name VARCHAR, price DOUBLE, change_pct DOUBLE,
    amount DOUBLE, volume_ratio DOUBLE, turnover DOUBLE, day_high DOUBLE, day_low DOUBLE,
    clv DOUBLE, bottom_score DOUBLE, priority_score DOUBLE, PRIMARY KEY (timestamp, symbol)
);
CREATE TABLE IF NOT EXISTS signals (
    timestamp TIMESTAMP, symbol VARCHAR, name VARCHAR, priority_score DOUBLE, note VARCHAR
);
"""
STOCK_COLUMNS = ["symbol", "name", "market"]
DAILY_COLUMNS = [
    "symbol",
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "turnover",
    "adj_factor",
]
POOL_COLUMNS = [
    "date",
    "symbol",
    "name",
    "close",
    "position_120",
    "drawdown_120",
    "distance_low_60",
    "bottom_score",
]
SCAN_COLUMNS = [
    "timestamp",
    "symbol",
    "name",
    "price",
    "change_pct",
    "amount",
    "volume_ratio",
    "turnover",
    "day_high",
    "day_low",
    "clv",
    "bottom_score",
    "priority_score",
]


def connect():
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(str(config.DB_PATH))
    connection.execute(SCHEMA)
    connection.execute(
        "ALTER TABLE daily_prices ADD COLUMN IF NOT EXISTS adj_factor DOUBLE DEFAULT 1.0"
    )
    return connection


def load_state() -> dict:
    path = config.DB_PATH.with_suffix(".json")
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_state(**changes):
    state = load_state()
    for key, value in changes.items():
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value
    path = config.DB_PATH.with_suffix(".json")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    temporary.replace(path)


def save_stocks(connection, stocks: pd.DataFrame | list[dict]):
    frame = stocks.copy() if isinstance(stocks, pd.DataFrame) else pd.DataFrame(stocks)
    if frame.empty:
        frame = pd.DataFrame(columns=STOCK_COLUMNS)
    else:
        for column in STOCK_COLUMNS:
            if column not in frame.columns:
                frame[column] = ""
        frame = frame[STOCK_COLUMNS].drop_duplicates("symbol")
    with connection.cursor() as cursor:
        cursor.begin()
        cursor.execute("DELETE FROM stocks")
        if not frame.empty:
            cursor.register("incoming", frame)
            cursor.execute("INSERT INTO stocks BY NAME SELECT * FROM incoming")
        cursor.commit()
    if "stocks" in load_state():
        save_state(stocks=None)


def load_stocks(connection) -> pd.DataFrame:
    rows = connection.execute(
        "SELECT symbol, name, market FROM stocks ORDER BY symbol"
    ).df()
    if not rows.empty:
        return rows
    legacy = load_state().get("stocks")
    if legacy:
        save_stocks(connection, legacy)
        return connection.execute(
            "SELECT symbol, name, market FROM stocks ORDER BY symbol"
        ).df()
    return rows


def stock_count(connection) -> int:
    count = connection.execute("SELECT count(*) FROM stocks").fetchone()[0]
    if count > 0:
        return int(count)
    return len(load_stocks(connection))


def save_daily(connection, daily: pd.DataFrame, *, stitch_qfq: bool = False):
    if daily.empty:
        return
    rows = daily.copy()
    if "adj_factor" not in rows.columns:
        rows["adj_factor"] = 1.0
    else:
        rows["adj_factor"] = pd.to_numeric(rows["adj_factor"], errors="coerce").fillna(
            1.0
        )
    rows = rows[DAILY_COLUMNS]
    with connection.cursor() as cursor:
        cursor.begin()
        if stitch_qfq:
            for symbol, group in rows.groupby("symbol", sort=False):
                first = group.sort_values("date").iloc[0]
                first_date = first["date"]
                new_close = float(first["close"])
                anchor = cursor.execute(
                    """SELECT close,
                              CASE WHEN adj_factor > 0 THEN adj_factor ELSE 1.0 END
                       FROM daily_prices
                       WHERE symbol = ? AND date = ?""",
                    [symbol, first_date],
                ).fetchone()
                if anchor and anchor[0] > 0 and anchor[1] > 0 and new_close > 0:
                    ratio = new_close / (anchor[0] * anchor[1])
                    if abs(ratio - 1.0) > 1e-6:
                        cursor.execute(
                            """UPDATE daily_prices
                               SET adj_factor = (
                                   CASE WHEN adj_factor > 0 THEN adj_factor ELSE 1.0 END
                               ) * ?
                               WHERE symbol = ? AND date < ?""",
                            [ratio, symbol, first_date],
                        )
        cursor.register("incoming", rows)
        cursor.execute(
            "INSERT OR REPLACE INTO daily_prices BY NAME SELECT * FROM incoming"
        )
        cursor.commit()


def load_daily(
    connection,
    symbol: str | None = None,
    *,
    end_date: date | None = None,
    tail_days: int | None = None,
    adjusted: bool = True,
) -> pd.DataFrame:
    conditions = []
    params = []
    if symbol is not None:
        conditions.append("symbol = ?")
        params.append(symbol)
    if end_date is not None:
        conditions.append("date <= ?")
        params.append(end_date)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    tail_clause = ""
    if tail_days is not None:
        tail_clause = "WHERE recency <= ?"
        params.append(tail_days)
    if not adjusted:
        return connection.execute(
            f"""WITH scoped AS (
                    SELECT symbol, date, open, high, low, close, volume, amount,
                           turnover,
                           CASE WHEN adj_factor > 0 THEN adj_factor ELSE 1.0 END
                               AS adj_factor,
                           row_number() OVER (
                               PARTITION BY symbol ORDER BY date DESC
                           ) AS recency
                    FROM daily_prices {where}
                )
                SELECT symbol, date, open, high, low, close, volume, amount,
                       turnover, adj_factor
                FROM scoped
                {tail_clause}
                ORDER BY symbol, date""",
            params,
        ).df()
    return connection.execute(
        f"""WITH scoped AS (
                SELECT symbol, date, open, high, low, close, volume, amount, turnover,
                       CASE WHEN adj_factor > 0 THEN adj_factor ELSE 1.0 END AS eff_factor
                FROM daily_prices {where}
            ),
            anchored AS (
                SELECT *,
                       first_value(eff_factor) OVER (
                           PARTITION BY symbol ORDER BY date DESC
                       ) AS latest_factor,
                       row_number() OVER (
                           PARTITION BY symbol ORDER BY date DESC
                       ) AS recency
                FROM scoped
            )
            SELECT symbol,
                   date,
                   open * (eff_factor / latest_factor) AS open,
                   high * (eff_factor / latest_factor) AS high,
                   low * (eff_factor / latest_factor) AS low,
                   close * (eff_factor / latest_factor) AS close,
                   volume,
                   amount,
                   turnover,
                   eff_factor AS adj_factor
            FROM anchored
            {tail_clause}
            ORDER BY symbol, date""",
        params,
    ).df()


def load_latest_price_anchors(connection, before_date: date) -> pd.DataFrame:
    """读取每个标的在指定日期之前的最近收盘价及累计复权因子。"""
    return connection.execute(
        """SELECT symbol,
                  max(date) AS prev_date,
                  arg_max(close, date) AS prev_close,
                  arg_max(
                      CASE WHEN adj_factor > 0 THEN adj_factor ELSE 1.0 END,
                      date
                  ) AS prev_adj_factor
           FROM daily_prices
           WHERE date < ?
           GROUP BY symbol""",
        [before_date],
    ).df()


def save_pool(connection, pool: pd.DataFrame, day: date):
    with connection.cursor() as cursor:
        cursor.begin()
        cursor.execute("DELETE FROM stock_pool WHERE date = ?", [day])
        if not pool.empty:
            cursor.register("incoming", pool[POOL_COLUMNS])
            cursor.execute("INSERT INTO stock_pool BY NAME SELECT * FROM incoming")
        cursor.commit()
    save_state(pool_date=day.isoformat())


def load_pool(connection, day: date | str | None = None) -> pd.DataFrame:
    day = day or load_state().get("pool_date")
    return connection.execute(
        "SELECT * FROM stock_pool WHERE date = ? ORDER BY bottom_score DESC", [day]
    ).df()


def load_quote_baselines(connection, symbols: list[str], day: date) -> pd.DataFrame:
    """读取新浪盘中指标需要的本地成交量基线。"""
    if not symbols:
        return pd.DataFrame(columns=["symbol", "avg_volume_20", "volume_per_turnover"])
    selected = pd.DataFrame({"symbol": symbols})
    with connection.cursor() as cursor:
        cursor.register("selected_symbols", selected)
        return cursor.execute(
            """WITH volume_ranked AS (
                   SELECT d.symbol, d.volume,
                          row_number() OVER (
                              PARTITION BY d.symbol ORDER BY d.date DESC
                          ) AS recency
                   FROM daily_prices d
                   JOIN selected_symbols s USING (symbol)
                   WHERE d.date <= ?
               ),
               turnover_ranked AS (
                   SELECT d.symbol, d.volume / d.turnover AS ratio,
                          row_number() OVER (
                              PARTITION BY d.symbol ORDER BY d.date DESC
                          ) AS recency
                   FROM daily_prices d
                   JOIN selected_symbols s USING (symbol)
                   WHERE d.date <= ? AND d.turnover > 0
               ),
               avg_vol AS (
                   SELECT symbol, avg(volume) AS avg_volume_20
                   FROM volume_ranked
                   WHERE recency <= 20
                   GROUP BY symbol
               ),
               vpt AS (
                   SELECT symbol, median(ratio) AS volume_per_turnover
                   FROM turnover_ranked
                   WHERE recency <= 120
                   GROUP BY symbol
               )
               SELECT s.symbol, a.avg_volume_20, v.volume_per_turnover
               FROM selected_symbols s
               LEFT JOIN avg_vol a USING (symbol)
               LEFT JOIN vpt v USING (symbol)""",
            [day, day],
        ).df()


def save_scan(
    connection,
    candidates: pd.DataFrame,
    timestamp: datetime,
    pool_date: date,
    pool_size: int,
) -> dict:
    if not candidates.empty:
        rows = candidates.assign(timestamp=timestamp)[SCAN_COLUMNS]
        with connection.cursor() as cursor:
            cursor.register("incoming", rows)
            cursor.execute("INSERT INTO scan_results BY NAME SELECT * FROM incoming")
    metadata = {
        "timestamp": timestamp.isoformat(),
        "pool_date": pool_date.isoformat(),
        "pool_size": pool_size,
        "candidate_count": len(candidates),
    }
    save_state(scan=metadata)
    return metadata


def load_latest_scan(connection) -> tuple[dict, pd.DataFrame]:
    metadata = load_state().get("scan", {})
    rows = connection.execute(
        """SELECT r.*, p.position_120, p.drawdown_120, p.distance_low_60
           FROM scan_results r LEFT JOIN stock_pool p
             ON r.symbol = p.symbol AND p.date = ?
           WHERE r.timestamp = ? ORDER BY r.priority_score DESC""",
        [metadata.get("pool_date"), metadata.get("timestamp")],
    ).df()
    return metadata, rows


def list_scan_timestamps(connection, limit: int = 100) -> list[datetime]:
    rows = connection.execute(
        """SELECT DISTINCT timestamp
           FROM scan_results
           ORDER BY timestamp DESC
           LIMIT ?""",
        [limit],
    ).fetchall()
    return [row[0] for row in rows]


def load_scan_by_timestamp(
    connection, timestamp: datetime | str
) -> tuple[dict, pd.DataFrame]:
    ts = pd.Timestamp(timestamp).to_pydatetime()
    pool_row = connection.execute(
        "SELECT max(date) FROM stock_pool WHERE date < ?",
        [ts.date()],
    ).fetchone()
    pool_date = pool_row[0] if pool_row and pool_row[0] is not None else None
    pool_size = (
        connection.execute(
            "SELECT count(*) FROM stock_pool WHERE date = ?", [pool_date]
        ).fetchone()[0]
        if pool_date is not None
        else 0
    )
    rows = connection.execute(
        """SELECT r.*, p.position_120, p.drawdown_120, p.distance_low_60
           FROM scan_results r LEFT JOIN stock_pool p
             ON r.symbol = p.symbol AND p.date = ?
           WHERE r.timestamp = ? ORDER BY r.priority_score DESC""",
        [pool_date, ts],
    ).df()
    metadata = {
        "timestamp": ts.isoformat(),
        "pool_date": pool_date.isoformat() if pool_date is not None else None,
        "pool_size": int(pool_size),
        "candidate_count": len(rows),
    }
    return metadata, rows


def save_signal(
    connection,
    timestamp: datetime | str,
    symbol: str,
    name: str,
    priority_score: float,
    note: str = "",
):
    ts = pd.Timestamp(timestamp).to_pydatetime()
    with connection.cursor() as cursor:
        cursor.begin()
        cursor.execute(
            "DELETE FROM signals WHERE timestamp = ? AND symbol = ?",
            [ts, symbol],
        )
        cursor.execute(
            """INSERT INTO signals (timestamp, symbol, name, priority_score, note)
               VALUES (?, ?, ?, ?, ?)""",
            [ts, symbol, name, float(priority_score), note.strip()],
        )
        cursor.commit()


def delete_signal(connection, timestamp: datetime | str, symbol: str):
    ts = pd.Timestamp(timestamp).to_pydatetime()
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM signals WHERE timestamp = ? AND symbol = ?",
            [ts, symbol],
        )


def load_signals(connection) -> pd.DataFrame:
    return connection.execute(
        """WITH latest_daily AS (
               SELECT symbol,
                      max(date) AS latest_date,
                      arg_max(close, date) AS latest_close,
                      arg_max(
                          CASE WHEN adj_factor > 0 THEN adj_factor ELSE 1.0 END,
                          date
                      ) AS latest_factor
               FROM daily_prices
               GROUP BY symbol
           ),
           signal_factors AS (
               SELECT s.timestamp,
                      s.symbol,
                      arg_max(
                          CASE WHEN d.adj_factor > 0 THEN d.adj_factor ELSE 1.0 END,
                          d.date
                      ) AS signal_factor
               FROM signals s
               JOIN daily_prices d
                 ON d.symbol = s.symbol AND d.date <= CAST(s.timestamp AS DATE)
               GROUP BY s.timestamp, s.symbol
           )
           SELECT s.timestamp,
                  s.symbol,
                  s.name,
                  s.priority_score,
                  s.note,
                  r.price AS signal_price,
                  l.latest_date,
                  l.latest_close,
                  CASE
                      WHEN r.price > 0 AND l.latest_close > 0
                      THEN l.latest_close / (
                          r.price * (
                              COALESCE(f.signal_factor, l.latest_factor, 1.0)
                              / COALESCE(l.latest_factor, 1.0)
                          )
                      ) - 1
                      ELSE NULL
                  END AS return_since
           FROM signals s
           LEFT JOIN scan_results r
             ON s.timestamp = r.timestamp AND s.symbol = r.symbol
           LEFT JOIN latest_daily l
             ON s.symbol = l.symbol
           LEFT JOIN signal_factors f
             ON s.timestamp = f.timestamp AND s.symbol = f.symbol
           ORDER BY s.timestamp DESC, s.priority_score DESC"""
    ).df()
