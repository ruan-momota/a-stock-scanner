"""获取和整理行情数据，不包含选股规则。"""

import csv
import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from functools import lru_cache

import akshare as ak
import numpy as np
import pandas as pd
import requests

from src import config

logger = logging.getLogger(__name__)

REALTIME_COLUMNS = [
    "symbol",
    "name",
    "price",
    "change_pct",
    "volume",
    "amount",
    "day_high",
    "day_low",
    "volume_ratio",
    "turnover",
]
DAILY_COLUMNS = {
    "股票代码": "symbol",
    "日期": "date",
    "开盘": "open",
    "最高": "high",
    "最低": "low",
    "收盘": "close",
    "成交量": "volume",
    "成交额": "amount",
    "换手率": "turnover",
}
SINA_QUOTE_URL = "https://hq.sinajs.cn/"
SINA_QUOTE_HEADERS = {
    "Referer": "https://finance.sina.com.cn/",
    "User-Agent": "Mozilla/5.0",
}
SINA_SNAPSHOT_COUNT_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
    "json_v2.php/Market_Center.getHQNodeStockCount"
)
SINA_SNAPSHOT_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
    "json_v2.php/Market_Center.getHQNodeData"
)
SINA_SNAPSHOT_PAGE_SIZE = 80
SINA_SNAPSHOT_HEADERS = {
    "Referer": "https://vip.stock.finance.sina.com.cn/",
    "User-Agent": "Mozilla/5.0",
}
TENCENT_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
TENCENT_KLINE_HEADERS = {
    "Referer": "https://gu.qq.com/",
    "User-Agent": "Mozilla/5.0",
}
HISTORY_SOURCES = ("tencent", "sina", "eastmoney")
EX_RIGHTS_PRICE_TOLERANCE = 0.005
_THREAD_LOCAL = threading.local()


def _quote_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "quote_session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(SINA_QUOTE_HEADERS)
        _THREAD_LOCAL.quote_session = session
    return session


def _history_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "history_session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(TENCENT_KLINE_HEADERS)
        _THREAD_LOCAL.history_session = session
    return session


def request(function, **kwargs):
    for attempt in range(config.REQUEST_RETRIES + 1):
        try:
            return function(**kwargs)
        except Exception as exc:
            if attempt == config.REQUEST_RETRIES:
                raise
            logger.warning(
                "%s 请求失败（%s），重试 %s/%s",
                function.__name__,
                exc,
                attempt + 1,
                config.REQUEST_RETRIES,
            )
            time.sleep(1)


def _parse_sina_quotes(text: str) -> pd.DataFrame:
    rows = []
    for code, payload in re.findall(r'var hq_str_(\w+)="(.*?)";', text):
        values = next(csv.reader([payload]))
        if len(values) < 32 or not values[0]:
            continue
        rows.append(
            {
                "symbol": code[-6:],
                "name": values[0],
                "previous_close": values[2],
                "price": values[3],
                "day_high": values[4],
                "day_low": values[5],
                "volume": values[8],
                "amount": values[9],
                "quote_date": values[30],
            }
        )
    return pd.DataFrame(rows)


def _get_sina_quote_batch(symbols: list[str]) -> pd.DataFrame:
    codes = [("sh" if symbol.startswith("6") else "sz") + symbol for symbol in symbols]

    def download():
        response = _quote_session().get(
            f"{SINA_QUOTE_URL}?list={','.join(codes)}",
            headers=SINA_QUOTE_HEADERS,
            timeout=config.REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.content.decode("gb18030", errors="replace")

    quotes = _parse_sina_quotes(request(download))
    if quotes.empty:
        raise ValueError("新浪本批实时行情为空，请稍后重试。")
    return quotes


def _trading_fraction(now: datetime) -> float:
    minutes = now.hour * 60 + now.minute + now.second / 60
    morning = min(max(minutes - 570, 0), 120)
    afternoon = min(max(minutes - 780, 0), 120)
    return max((morning + afternoon) / 240, 1 / 240)


def get_realtime_quotes(
    symbols: list[str], baselines: pd.DataFrame, now: datetime
) -> pd.DataFrame:
    """只获取股票池的新浪报价，并补充盘中估算指标。"""
    symbols = list(dict.fromkeys(str(symbol).zfill(6) for symbol in symbols))
    if not symbols:
        return pd.DataFrame(columns=REALTIME_COLUMNS)
    batches = [
        symbols[index : index + config.SINA_QUOTE_BATCH_SIZE]
        for index in range(0, len(symbols), config.SINA_QUOTE_BATCH_SIZE)
    ]
    workers = min(config.QUOTE_WORKERS, len(batches))
    if workers <= 1:
        frames = [_get_sina_quote_batch(batch) for batch in batches]
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            frames = list(executor.map(_get_sina_quote_batch, batches))
    quotes = pd.concat(frames, ignore_index=True)
    if quotes.empty:
        raise ValueError("新浪实时行情为空，请稍后重试。")
    quote_days = pd.to_datetime(quotes["quote_date"], errors="coerce").dt.date
    quotes = quotes.loc[quote_days == now.date()].copy()
    if quotes.empty:
        raise ValueError("新浪未返回当天实时行情，请稍后重试。")
    numeric = [
        "previous_close",
        "price",
        "day_high",
        "day_low",
        "volume",
        "amount",
    ]
    quotes[numeric] = quotes[numeric].apply(pd.to_numeric, errors="coerce")
    quotes["volume"] /= 100
    quotes["change_pct"] = (
        quotes["price"] / quotes["previous_close"].where(quotes.previous_close > 0) - 1
    ) * 100
    quotes = quotes.merge(baselines, on="symbol", how="left")
    quotes["volume_ratio"] = quotes["volume"] / (
        quotes["avg_volume_20"].where(quotes.avg_volume_20 > 0) * _trading_fraction(now)
    )
    quotes["turnover"] = quotes["volume"] / quotes["volume_per_turnover"].where(
        quotes.volume_per_turnover > 0
    )
    quotes = quotes.reindex(columns=REALTIME_COLUMNS)
    logger.info(
        "新浪批量行情获取成功，请求股票池 %s 只，返回 %s 只",
        len(symbols),
        len(quotes),
    )
    return quotes.drop_duplicates("symbol")


def eligible_stocks(quotes: pd.DataFrame) -> pd.DataFrame:
    symbols = quotes["symbol"]
    allowed = symbols.str.fullmatch(r"(?:60\d{4}|688\d{3}|00\d{4}|30[01]\d{3})")
    excluded = quotes["name"].str.contains("ST|退", case=False, na=True)
    stocks = quotes.loc[allowed & ~excluded].copy()
    stocks["market"] = np.select(
        [
            stocks.symbol.str.startswith("688"),
            stocks.symbol.str.startswith("30"),
            stocks.symbol.str.startswith("60"),
        ],
        ["科创板", "创业板", "沪市主板"],
        default="深市主板",
    )
    return stocks


def get_stock_list(source: str = "sina") -> pd.DataFrame:
    if source in ("sina", "tencent"):
        frames = []
        for function, board, code_column, name_column in (
            (ak.stock_info_sh_name_code, "主板A股", "证券代码", "证券简称"),
            (ak.stock_info_sh_name_code, "科创板", "证券代码", "证券简称"),
            (ak.stock_info_sz_name_code, "A股列表", "A股代码", "A股简称"),
        ):
            raw = request(function, symbol=board)
            if raw.empty or not {code_column, name_column}.issubset(raw.columns):
                raise ValueError(f"交易所股票名单为空或缺少代码、名称：{board}")
            frames.append(
                raw[[code_column, name_column]].rename(
                    columns={code_column: "symbol", name_column: "name"}
                )
            )
        stocks = pd.concat(frames, ignore_index=True)
        stocks["symbol"] = stocks["symbol"].astype(str).str.zfill(6)
    elif source == "eastmoney":
        try:
            raw = request(ak.stock_zh_a_spot_em)
            if raw.empty or not {"代码", "名称"}.issubset(raw.columns):
                raise ValueError("股票名单为空或缺少代码、名称。")
            stocks = raw.rename(columns={"代码": "symbol", "名称": "name"})[
                ["symbol", "name"]
            ]
            stocks["symbol"] = stocks["symbol"].astype(str).str.zfill(6)
        except Exception as exc:
            raise RuntimeError(
                "东方财富股票名单获取失败，尚未开始下载日线。"
                "可尝试切换为 tencent 或 sina 初始化。"
            ) from exc
    else:
        raise ValueError(f"未知历史数据源：{source}")
    return eligible_stocks(stocks)[["symbol", "name", "market"]].drop_duplicates(
        "symbol"
    )


def _get_tencent_daily_history(symbol: str, start: date, end: date) -> pd.DataFrame:
    code = ("sh" if symbol.startswith("6") else "sz") + symbol
    count = max(config.HISTORY_DAYS + 60, 320)

    def download():
        response = _history_session().get(
            TENCENT_KLINE_URL,
            params={
                "param": f"{code},day,{start.isoformat()},{end.isoformat()},{count},qfq"
            },
            headers=TENCENT_KLINE_HEADERS,
            timeout=config.REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()

    payload = request(download)
    stock_data = (payload.get("data") or {}).get(code) or {}
    raw_rows = stock_data.get("qfqday") or stock_data.get("day") or []
    if not raw_rows:
        return pd.DataFrame(columns=DAILY_COLUMNS.values())
    records = [
        {
            "symbol": symbol,
            "date": item[0],
            "open": item[1],
            "close": item[2],
            "high": item[3],
            "low": item[4],
            "volume": item[5],
            "turnover": item[7],
            "amount": item[8],
        }
        for item in raw_rows
        if len(item) >= 9
    ]
    if not records:
        return pd.DataFrame(columns=DAILY_COLUMNS.values())
    raw = pd.DataFrame(records)
    volume = pd.to_numeric(raw["volume"], errors="coerce")
    if symbol.startswith("688"):
        volume = volume / 100
    raw["volume"] = volume
    raw["amount"] = pd.to_numeric(raw["amount"], errors="coerce") * 10000
    raw["turnover"] = pd.to_numeric(raw["turnover"], errors="coerce")
    daily = clean_daily(raw)
    return daily.loc[
        (daily["date"] >= pd.Timestamp(start)) & (daily["date"] <= pd.Timestamp(end))
    ]


def get_daily_history(
    symbol: str, start: date, end: date, source: str = "sina"
) -> pd.DataFrame:
    if source == "tencent":
        return _get_tencent_daily_history(symbol, start, end)
    dates = {"start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d")}
    if source == "sina":
        raw = request(
            ak.stock_zh_a_daily,
            symbol=("sh" if symbol.startswith("6") else "sz") + symbol,
            adjust="qfq",
            **dates,
        ).copy()
        if not raw.empty:
            raw["symbol"] = symbol
            raw["volume"] = pd.to_numeric(raw["volume"], errors="coerce") / 100
            raw["turnover"] = pd.to_numeric(raw["turnover"], errors="coerce") * 100
    elif source == "eastmoney":
        raw = request(
            ak.stock_zh_a_hist,
            symbol=symbol,
            period="daily",
            adjust="qfq",
            timeout=config.REQUEST_TIMEOUT_SECONDS,
            **dates,
        )
    else:
        raise ValueError(f"未知历史数据源：{source}")
    if raw.empty:
        return pd.DataFrame(columns=DAILY_COLUMNS.values())
    daily = raw.rename(columns=DAILY_COLUMNS)[list(DAILY_COLUMNS.values())].copy()
    daily["symbol"] = symbol
    return clean_daily(daily)


def clean_daily(
    daily: pd.DataFrame, *, keep_columns: tuple[str, ...] = ()
) -> pd.DataFrame:
    columns = [*DAILY_COLUMNS.values(), *keep_columns]
    daily = daily[columns].copy()
    daily["date"] = pd.to_datetime(daily["date"], errors="coerce")
    numeric = daily.columns.difference(["symbol", "date"])
    daily[numeric] = daily[numeric].apply(pd.to_numeric, errors="coerce")
    required = ["open", "high", "low", "close", "volume", "amount"]
    daily = daily.replace([np.inf, -np.inf], np.nan).dropna(subset=["date", *required])
    valid = (daily[["open", "high", "low", "close"]] > 0).all(axis=1)
    valid &= daily["close"].between(daily["low"], daily["high"])
    valid &= daily["open"].between(daily["low"], daily["high"])
    valid &= (daily[["volume", "amount"]] >= 0).all(axis=1)
    valid &= daily["turnover"].isna() | (daily["turnover"] >= 0)
    return daily.loc[valid].drop_duplicates(["symbol", "date"]).sort_values("date")


def _decode_sina_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        from akshare.utils import demjson

        return demjson.decode(text)


def _fetch_sina_snapshot_raw(progress=None) -> pd.DataFrame:
    with requests.Session() as session:
        session.headers.update(SINA_SNAPSHOT_HEADERS)

        def fetch_count():
            response = session.get(
                SINA_SNAPSHOT_COUNT_URL,
                params={"node": "hs_a"},
                timeout=config.REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            matches = re.findall(r"\d+", response.text)
            if not matches:
                raise ValueError("新浪全市场股票总数解析失败。")
            return int(matches[0])

        total = request(fetch_count)
        pages = math.ceil(total / SINA_SNAPSHOT_PAGE_SIZE)
        frames = []
        for page in range(1, pages + 1):

            def fetch_page(page_num=page):
                response = session.get(
                    SINA_SNAPSHOT_URL,
                    params={
                        "page": str(page_num),
                        "num": str(SINA_SNAPSHOT_PAGE_SIZE),
                        "sort": "symbol",
                        "asc": "1",
                        "node": "hs_a",
                        "symbol": "",
                        "_s_r_a": "page",
                    },
                    timeout=config.REQUEST_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                payload = _decode_sina_json(response.text)
                return pd.DataFrame(payload)

            frame = request(fetch_page)
            if not frame.empty:
                frames.append(frame)
            if progress is not None:
                progress(page, pages, f"正在拉取全市场快照（{page}/{pages} 页）")
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def get_daily_snapshot(day: date, *, progress=None) -> pd.DataFrame:
    raw = (
        _fetch_sina_snapshot_raw(progress=progress)
        if progress is not None
        else _fetch_sina_snapshot_raw()
    )
    required = {
        "symbol",
        "open",
        "high",
        "low",
        "trade",
        "volume",
        "amount",
        "settlement",
        "turnoverratio",
    }
    if raw.empty or not required.issubset(raw.columns):
        raise ValueError("新浪全市场快照为空或缺少关键字段，请稍后重试。")
    daily = raw.rename(
        columns={
            "trade": "close",
            "turnoverratio": "turnover",
        }
    ).copy()
    daily["symbol"] = daily["symbol"].astype(str).str[-6:]
    daily["volume"] = pd.to_numeric(daily["volume"], errors="coerce") / 100
    daily["date"] = pd.Timestamp(day)
    return clean_daily(daily, keep_columns=("settlement",))


@lru_cache(maxsize=1)
def get_trading_days() -> tuple[date, ...]:
    calendar = request(ak.tool_trade_date_hist_sina)
    days = tuple(sorted(pd.to_datetime(calendar["trade_date"]).dt.date.unique()))
    if not days:
        raise ValueError("未能获取交易日历。")
    return days


def trading_days_through(day: date) -> list[date]:
    days = get_trading_days()
    if day > days[-1]:
        raise ValueError(f"交易日历只覆盖到 {days[-1]}，请更新 AKShare 后重试。")
    return [item for item in days if item <= day]


def update_history(
    connection,
    end: date,
    *,
    initialize: bool = False,
    source: str | None = None,
    replace_source: bool = False,
    progress=None,
) -> dict:
    """初始化历史数据，或用新浪全市场快照追加一个交易日。"""
    from src import database

    state = database.load_state()
    previous_source = state.get("history_source", "sina")
    source = source or previous_source
    if source not in HISTORY_SOURCES:
        raise ValueError(f"未知历史数据源：{source}")
    has_prices = connection.execute(
        "SELECT EXISTS(SELECT 1 FROM daily_prices)"
    ).fetchone()[0]
    switching_source = source != previous_source and has_prices
    if switching_source and not (initialize and replace_source):
        raise ValueError(
            "数据库已有其他来源的日线，请使用独立数据目录或启用切换数据源重刷，避免混合前复权口径。"
        )

    if not initialize:
        stocks = database.load_stocks(connection)
        if stocks.empty or not has_prices:
            raise ValueError("还没有历史数据，请先运行 init。")
        symbols = set(stocks["symbol"])
        current = {
            row[0]
            for row in connection.execute(
                "SELECT symbol FROM daily_prices WHERE date = ?", [end]
            ).fetchall()
        }
        pending = symbols - current
        adjusted_symbols = []
        if pending:
            days = trading_days_through(end)
            previous_days = [item for item in days if item < end]
            previous_day = previous_days[-1] if previous_days else None
            latest_before_end = connection.execute(
                "SELECT max(date) FROM daily_prices WHERE date < ?", [end]
            ).fetchone()[0]
            if (
                previous_day is not None
                and latest_before_end is not None
                and latest_before_end < previous_day
            ):
                raise ValueError(
                    f"数据库最新日线为 {latest_before_end}，距离 {end} 缺少中间交易日"
                    f"（上一交易日为 {previous_day}），快照无法补齐缺口，请先运行 init 补齐日线。"
                )
            daily = get_daily_snapshot(end, progress=progress)
            daily = daily.loc[daily.symbol.isin(pending)].copy()
            if not daily.empty:
                anchors = database.load_latest_price_anchors(connection, end)
                daily = daily.merge(anchors, on="symbol", how="left")
                daily["prev_adj_factor"] = daily["prev_adj_factor"].fillna(1.0)
                ex_rights = (
                    daily["prev_close"].gt(0)
                    & daily["settlement"].gt(0)
                    & (
                        (daily["settlement"] - daily["prev_close"]).abs()
                        >= EX_RIGHTS_PRICE_TOLERANCE
                    )
                )
                daily["adj_factor"] = np.where(
                    ex_rights,
                    daily["prev_adj_factor"]
                    * (daily["prev_close"] / daily["settlement"]),
                    daily["prev_adj_factor"],
                )
                adjusted_symbols = sorted(daily.loc[ex_rights, "symbol"].tolist())
                for row in daily.loc[ex_rights].itertuples(index=False):
                    logger.info(
                        "检测到除权除息 %s：上日收盘 %.4f -> 除权参考价 %.4f，累计复权因子 %.6f -> %.6f",
                        row.symbol,
                        row.prev_close,
                        row.settlement,
                        row.prev_adj_factor,
                        row.adj_factor,
                    )
                database.save_daily(connection, daily)
        else:
            daily = pd.DataFrame()
        saved_symbols = set(daily.symbol) if not daily.empty else set()
        failures = {
            symbol: "全市场快照未返回有效行情"
            for symbol in sorted(pending - saved_symbols)
        }
        result = {
            "date": end.isoformat(),
            "saved": len(saved_symbols),
            "adjusted": adjusted_symbols,
            "failed": failures,
            "skipped": len(current & symbols),
        }
        database.save_state(update=result)
        logger.info(
            "快照更新完成：新增 %s，除权复权 %s，缺失 %s，已存在 %s",
            result["saved"],
            len(adjusted_symbols),
            len(failures),
            result["skipped"],
        )
        return result

    logger.info("获取股票名单，历史数据源：%s", source)
    stocks = get_stock_list(source)
    days = trading_days_through(end)
    start = days[max(0, len(days) - config.HISTORY_DAYS)]
    if switching_source:
        logger.info(
            "切换历史数据源：%s -> %s，清空旧日线并重新拉取", previous_source, source
        )
        with connection.cursor() as cursor:
            cursor.begin()
            cursor.execute("DELETE FROM daily_prices")
            cursor.execute("DELETE FROM stock_pool")
            cursor.commit()
        database.save_state(pool_date=None)
    ranges = connection.execute(
        "SELECT symbol, max(date) FROM daily_prices GROUP BY symbol"
    ).fetchall()
    latest = dict(ranges)
    symbols = [
        symbol
        for symbol in stocks.symbol
        if symbol not in latest or latest[symbol] < end
    ]
    skipped = len(stocks) - len(symbols)
    logger.info(
        "目标股票 %s，只需下载 %s，已跳过 %s",
        len(stocks),
        len(symbols),
        skipped,
    )
    database.save_stocks(connection, stocks)
    database.save_state(history_source=source)
    failures = {}
    saved = 0
    completed = 0
    pending_frames = []

    def flush_frames():
        if not pending_frames:
            return
        database.save_daily(
            connection, pd.concat(pending_frames, ignore_index=True), stitch_qfq=True
        )
        pending_frames.clear()

    def download(symbol):
        try:
            history = get_daily_history(symbol, start, end, source)
        finally:
            if source == "sina":
                time.sleep(1)
        history = history.tail(config.HISTORY_DAYS)
        if history.empty:
            raise ValueError("未返回有效日线")
        return history

    if source == "tencent":
        workers = config.TENCENT_DOWNLOAD_WORKERS
    elif source == "sina":
        workers = config.SINA_DOWNLOAD_WORKERS
    else:
        workers = config.DOWNLOAD_WORKERS
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(download, symbol): symbol for symbol in symbols}
        for future in as_completed(futures):
            symbol = futures[future]
            completed += 1
            try:
                history = future.result()
            except Exception as exc:
                failures[symbol] = str(exc)
                logger.warning("%s 日线下载失败：%s", symbol, exc, exc_info=True)
            else:
                pending_frames.append(history)
                saved += 1
                if len(pending_frames) >= config.HISTORY_SAVE_BATCH_SIZE:
                    flush_frames()
                if saved % 100 == 0:
                    logger.info("已保存 %s/%s 只股票日线", saved, len(symbols))
            if progress is not None and symbols:
                progress(
                    completed,
                    len(symbols),
                    f"已处理 {completed}/{len(symbols)} 只股票（成功 {saved}，失败 {len(failures)}）",
                )
    flush_frames()
    result = {
        "date": end.isoformat(),
        "saved": saved,
        "failed": failures,
        "skipped": skipped,
    }
    database.save_state(update=result)
    logger.info(
        "日线更新完成：成功 %s，失败 %s，跳过 %s",
        saved,
        len(failures),
        skipped,
    )
    if symbols and not saved:
        raise ValueError("本轮没有成功下载日线，请检查行情接口后重试。")
    return result
