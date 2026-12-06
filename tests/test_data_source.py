from datetime import date, timedelta

import pandas as pd
import pytest

from main import main
from src import config, data_source, database, scanner


def test_exchange_list_filters_scope_and_rejects_partial_lists(monkeypatch):
    def sh_list(symbol):
        codes = (
            ["600000", "600001", "600000", "920001"]
            if symbol == "主板A股"
            else ["688001"]
        )
        names = (
            ["浦发银行", "ST测试", "浦发银行", "北交所"]
            if symbol == "主板A股"
            else ["华兴源创"]
        )
        return pd.DataFrame({"证券代码": codes, "证券简称": names})

    monkeypatch.setattr(data_source.ak, "stock_info_sh_name_code", sh_list)
    monkeypatch.setattr(
        data_source.ak,
        "stock_info_sz_name_code",
        lambda symbol: pd.DataFrame(
            {
                "A股代码": ["000001", "300001", "000002"],
                "A股简称": ["平安银行", "特锐德", "退市测试"],
            }
        ),
    )
    stocks = data_source.get_stock_list("sina")
    assert stocks.symbol.tolist() == ["600000", "688001", "000001", "300001"]
    assert stocks.market.tolist() == ["沪市主板", "科创板", "深市主板", "创业板"]
    monkeypatch.setattr(
        data_source.ak, "stock_info_sz_name_code", lambda symbol: pd.DataFrame()
    )
    with pytest.raises(ValueError, match="交易所股票名单为空"):
        data_source.get_stock_list("sina")


def test_sina_pool_quotes_are_batched_and_metrics_are_estimated(monkeypatch):
    calls = []

    def batch(symbols):
        calls.append(symbols)
        return pd.DataFrame(
            {
                "symbol": symbols,
                "name": ["浦发银行"] * len(symbols),
                "previous_close": [10.0] * len(symbols),
                "price": [11.0] * len(symbols),
                "day_high": [12.0] * len(symbols),
                "day_low": [9.0] * len(symbols),
                "volume": [5000.0] * len(symbols),
                "amount": [100_000_000.0] * len(symbols),
                "quote_date": ["2026-09-15"] * len(symbols),
            }
        )

    monkeypatch.setattr(config, "SINA_QUOTE_BATCH_SIZE", 1)
    monkeypatch.setattr(data_source, "_get_sina_quote_batch", batch)
    baselines = pd.DataFrame(
        {
            "symbol": ["600000", "000001"],
            "avg_volume_20": [100.0, 100.0],
            "volume_per_turnover": [50.0, 50.0],
        }
    )
    now = pd.Timestamp("2026-09-15 10:30:00", tz=config.TIMEZONE).to_pydatetime()
    quotes = data_source.get_realtime_quotes(["600000", "000001"], baselines, now)
    assert sorted(calls) == [["000001"], ["600000"]]
    assert quotes.volume.tolist() == [50.0, 50.0]
    assert quotes.volume_ratio.tolist() == [2.0, 2.0]
    assert quotes.turnover.tolist() == [1.0, 1.0]
    assert quotes.change_pct.tolist() == pytest.approx([10.0, 10.0])


def test_sina_quote_request_keeps_batch_separator_and_parses_response(monkeypatch):
    payload = (
        'var hq_str_sh600000="浦发银行,10,10,11,12,9,0,0,5000,100000,'
        "0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,"
        '2026-09-15,10:30:00,00";\n'
    ).encode("gb18030")
    urls = []

    class Response:
        content = payload

        @staticmethod
        def raise_for_status():
            return None

    class FakeSession:
        @staticmethod
        def get(url, **_):
            urls.append(url)
            return Response()

    monkeypatch.setattr(data_source, "_quote_session", lambda: FakeSession())
    quotes = data_source._get_sina_quote_batch(["600000", "000001"])
    assert urls == [f"{data_source.SINA_QUOTE_URL}?list=sh600000,sz000001"]
    assert quotes.iloc[0].symbol == "600000"
    assert quotes.iloc[0]["name"] == "浦发银行"
    assert quotes.iloc[0].price == "11"


@pytest.mark.parametrize(
    "symbol,prefix",
    [("600000", "sh"), ("000001", "sz"), ("300001", "sz"), ("688001", "sh")],
)
def test_sina_daily_preserves_prices_and_converts_units(monkeypatch, symbol, prefix):
    calls = []

    def daily(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame(
            {
                "date": ["2026-09-10", "2026-09-11"],
                "open": [10.0, 10.0],
                "high": [12.0, 12.0],
                "low": [9.0, 9.0],
                "close": [11.0, 30.0],
                "volume": [10000.0, 20000.0],
                "amount": [110000.0, 220000.0],
                "turnover": [0.025, 0.05],
                "outstanding_share": [400000.0, 400000.0],
            }
        )

    monkeypatch.setattr(data_source.ak, "stock_zh_a_daily", daily)
    rows = data_source.get_daily_history(
        symbol, date(2026, 9, 10), date(2026, 9, 11), "sina"
    )
    assert calls == [
        {
            "symbol": prefix + symbol,
            "adjust": "qfq",
            "start_date": "20260910",
            "end_date": "20260911",
        }
    ]
    assert len(rows) == 1
    row = rows.iloc[0]
    assert row.symbol == symbol
    assert row.close == 11.0
    assert row.volume == 100.0
    assert row.amount == 110000.0
    assert row.turnover == 2.5


def test_source_is_persisted_reused_and_cannot_mix_prices(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    day = date(2026, 9, 11)
    monkeypatch.setattr(scanner, "last_completed_day", lambda _: day)
    monkeypatch.setattr(data_source, "get_trading_days", lambda: (day,))
    monkeypatch.setattr(data_source.time, "sleep", lambda _: None)
    sources = []

    def stocks(source):
        sources.append(source)
        return pd.DataFrame(
            [{"symbol": "600000", "name": "浦发银行", "market": "沪市主板"}]
        )

    monkeypatch.setattr(data_source, "get_stock_list", stocks)
    monkeypatch.setattr(
        data_source.ak,
        "stock_zh_a_daily",
        lambda **_: pd.DataFrame(
            {
                "date": [day],
                "open": [10.0],
                "high": [12.0],
                "low": [9.0],
                "close": [11.0],
                "volume": [10000.0],
                "amount": [110000.0],
                "turnover": [0.025],
            }
        ),
    )
    assert main(["init", "--source", "sina"]) == 0
    assert main(["update"]) == 0
    assert database.load_state()["history_source"] == "sina"
    assert sources == ["sina"]
    with database.connect() as connection:
        rows = database.load_daily(connection)
        assert len(rows) == 1 and rows.iloc[0].volume == 100.0
        with pytest.raises(ValueError, match="混合前复权"):
            data_source.update_history(connection, day, source="eastmoney")
    assert database.load_state()["history_source"] == "sina"
    assert sources == ["sina"]


def test_sina_snapshot_pagination_parses_turnover_and_settlement(monkeypatch):
    calls = []

    class FakeResponse:
        def __init__(self, text):
            self.text = text

        @staticmethod
        def raise_for_status():
            return None

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, url, params=None, timeout=None):
            calls.append((url, params))
            if "getHQNodeStockCount" in url:
                return FakeResponse('"81"')
            page = params["page"]
            if page == "1":
                return FakeResponse(
                    '[{"symbol":"sh600000","open":"10.0","high":"12.0",'
                    '"low":"9.0","trade":"11.0","settlement":"10.5",'
                    '"volume":"10000","amount":"110000","turnoverratio":"3.45"}]'
                )
            return FakeResponse(
                '[{symbol:"sz000001",open:"20.0",high:"21.0",'
                'low:"19.5",trade:"20.5",settlement:"20.0",'
                'volume:"20000",amount:"410000",turnoverratio:"1.25"}]'
            )

    monkeypatch.setattr(data_source.requests, "Session", FakeSession)
    rows = data_source.get_daily_snapshot(date(2026, 9, 11))
    assert len(calls) == 3
    rows = rows.set_index("symbol")
    assert rows.loc["600000", "volume"] == 100.0
    assert rows.loc["600000", "turnover"] == pytest.approx(3.45)
    assert rows.loc["600000", "settlement"] == pytest.approx(10.5)
    assert rows.loc["000001", "turnover"] == pytest.approx(1.25)


def test_update_appends_one_market_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    day = date(2026, 9, 11)
    previous = day - timedelta(days=1)
    monkeypatch.setattr(data_source, "get_trading_days", lambda: (previous, day))
    stocks = pd.DataFrame(
        [
            {"symbol": "600000", "name": "已完成", "market": "沪市主板"},
            {"symbol": "000001", "name": "待更新", "market": "深市主板"},
        ]
    )

    def row(symbol, row_day):
        return pd.DataFrame(
            {
                "symbol": [symbol],
                "date": [row_day],
                "open": [10.0],
                "high": [12.0],
                "low": [9.0],
                "close": [11.0],
                "volume": [100.0],
                "amount": [110000.0],
                "turnover": [2.5],
            }
        )

    snapshots = []

    def snapshot():
        snapshots.append(1)
        return pd.DataFrame(
            {
                "symbol": ["sz000001"],
                "open": [10.0],
                "high": [12.0],
                "low": [9.0],
                "trade": [11.0],
                "settlement": [11.0],
                "volume": [10000.0],
                "amount": [110000.0],
                "turnoverratio": [3.25],
            }
        )

    monkeypatch.setattr(data_source, "_fetch_sina_snapshot_raw", snapshot)
    with database.connect() as connection:
        database.save_daily(connection, row("600000", day))
        database.save_daily(connection, row("000001", previous))
        database.save_state(history_source="sina", stocks=stocks.to_dict("records"))
        result = data_source.update_history(connection, day)
        rows = database.load_daily(connection, "000001")

    assert snapshots == [1]
    assert rows.date.dt.date.tolist() == [previous, day]
    assert rows.iloc[-1].volume == 100.0
    assert rows.iloc[-1].turnover == pytest.approx(3.25)
    assert rows.iloc[-1].adj_factor == pytest.approx(1.0)
    assert result == {
        "date": day.isoformat(),
        "saved": 1,
        "adjusted": [],
        "failed": {},
        "skipped": 1,
    }


def test_update_handles_ex_rights_via_adj_factor_and_dynamic_qfq(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    day1 = date(2026, 9, 9)
    day2 = date(2026, 9, 10)
    day3 = date(2026, 9, 11)
    monkeypatch.setattr(data_source, "get_trading_days", lambda: (day1, day2, day3))
    stocks = [{"symbol": "000001", "name": "除权测试", "market": "深市主板"}]
    initial = pd.DataFrame(
        {
            "symbol": ["000001"],
            "date": [day1],
            "open": [10.0],
            "high": [12.0],
            "low": [9.0],
            "close": [10.0],
            "volume": [100.0],
            "amount": [100000.0],
            "turnover": [2.0],
        }
    )
    snapshots = {
        day2: pd.DataFrame(
            {
                "symbol": ["sz000001"],
                "open": [5.0],
                "high": [5.5],
                "low": [4.8],
                "trade": [5.2],
                "settlement": [5.0],
                "volume": [20000.0],
                "amount": [104000.0],
                "turnoverratio": [4.2],
            }
        ),
        day3: pd.DataFrame(
            {
                "symbol": ["sz000001"],
                "open": [5.0],
                "high": [5.3],
                "low": [4.9],
                "trade": [5.1],
                "settlement": [5.0],
                "volume": [18000.0],
                "amount": [91800.0],
                "turnoverratio": [2.8],
            }
        ),
    }
    current_day = {"value": day2}
    monkeypatch.setattr(
        data_source,
        "_fetch_sina_snapshot_raw",
        lambda: snapshots[current_day["value"]],
    )
    with database.connect() as connection:
        database.save_daily(connection, initial)
        database.save_state(history_source="sina", stocks=stocks)
        res2 = data_source.update_history(connection, day2)
        current_day["value"] = day3
        res3 = data_source.update_history(connection, day3)
        raw_rows = database.load_daily(connection, "000001", adjusted=False)
        qfq_day2 = database.load_daily(connection, "000001", end_date=day2)
        qfq_day3 = database.load_daily(connection, "000001")

    assert res2["adjusted"] == ["000001"]
    assert res3["adjusted"] == ["000001"]
    # 历史原始行不被覆盖，累计复权因子递增
    assert raw_rows["close"].tolist() == pytest.approx([10.0, 5.2, 5.1])
    assert raw_rows["adj_factor"].tolist() == pytest.approx([1.0, 2.0, 2.08])
    # 截至 day2 动态前复权：day1 折半为 5.0（与 day2 除权参考价一致）
    assert qfq_day2["close"].tolist() == pytest.approx([5.0, 5.2])
    assert qfq_day2["high"].tolist() == pytest.approx([6.0, 5.5])
    # 截至 day3 动态前复权：day2 变为 5.0（与 day3 除权参考价一致），day1 为 10 / 2.08
    assert qfq_day3["close"].tolist() == pytest.approx([10.0 / 2.08, 5.0, 5.1])
    assert qfq_day3["turnover"].tolist() == pytest.approx([2.0, 4.2, 2.8])


def test_update_rejects_missing_intermediate_trading_days(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    day1 = date(2026, 9, 9)
    day2 = date(2026, 9, 10)
    day3 = date(2026, 9, 11)
    monkeypatch.setattr(data_source, "get_trading_days", lambda: (day1, day2, day3))
    with database.connect() as connection:
        database.save_daily(
            connection,
            pd.DataFrame(
                {
                    "symbol": ["000001"],
                    "date": [day1],
                    "open": [10.0],
                    "high": [11.0],
                    "low": [9.5],
                    "close": [10.5],
                    "volume": [100.0],
                    "amount": [105000.0],
                    "turnover": [1.5],
                }
            ),
        )
        database.save_state(
            history_source="sina",
            stocks=[{"symbol": "000001", "name": "测试", "market": "深市主板"}],
        )
        with pytest.raises(ValueError, match="缺少中间交易日"):
            data_source.update_history(connection, day3)


def test_reinit_stitches_older_adj_factor_and_baselines_survive_nan_turnover(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    dates = pd.bdate_range("2025-01-01", periods=140)
    old = pd.DataFrame(
        {
            "symbol": "600000",
            "date": dates[:135],
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
            "amount": 100000.0,
            "turnover": [2.0] * 5 + [float("nan")] * 130,
        }
    )
    # 模拟重跑 init 下载最新 qfq 区间（假设中途 10 送 10，重叠日由 10.0 变为 5.0）
    refreshed = pd.DataFrame(
        {
            "symbol": "600000",
            "date": dates[130:],
            "open": 5.0,
            "high": 5.5,
            "low": 4.5,
            "close": 5.0,
            "volume": 100.0,
            "amount": 50000.0,
            "turnover": float("nan"),
        }
    )
    with database.connect() as connection:
        database.save_daily(connection, old)
        database.save_daily(connection, refreshed, stitch_qfq=True)
        qfq = database.load_daily(connection, "600000")
        baselines = database.load_quote_baselines(
            connection, ["600000"], dates[-1].date()
        )

    assert qfq["close"].tolist() == pytest.approx([5.0] * 140)
    assert baselines.iloc[0]["avg_volume_20"] == pytest.approx(100.0)
    assert baselines.iloc[0]["volume_per_turnover"] == pytest.approx(50.0)


def test_legacy_json_stocks_migrates_to_duckdb_and_shrinks_state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    with database.connect() as connection:
        database.save_state(
            history_source="sina",
            stocks=[{"symbol": "600000", "name": "浦发银行", "market": "沪市主板"}],
        )
        assert "stocks" in database.load_state()
        loaded = database.load_stocks(connection)
        assert loaded.symbol.tolist() == ["600000"]
        assert "stocks" not in database.load_state()
        assert database.stock_count(connection) == 1


@pytest.mark.parametrize(
    "symbol,code,raw_vol,expected_vol",
    [
        ("600000", "sh600000", "785263.00", 785263.0),
        ("000001", "sz000001", "2444036.00", 2444036.0),
        ("300001", "sz300001", "120000.00", 120000.0),
        ("688001", "sh688001", "9807780.00", 98077.8),
    ],
)
def test_tencent_daily_parses_units_and_filters_date_range(
    monkeypatch, symbol, code, raw_vol, expected_vol
):
    payload = {
        "code": 0,
        "data": {
            code: {
                "qfqday": [
                    [
                        "2026-09-09",
                        "10.0",
                        "10.5",
                        "11.0",
                        "9.8",
                        raw_vol,
                        {},
                        "1.25",
                        "8433.21",
                        "",
                    ],
                    [
                        "2026-09-10",
                        "10.8",
                        "10.75",
                        "10.86",
                        "10.64",
                        raw_vol,
                        {},
                        "2.08",
                        "30243.97",
                        "",
                    ],
                ]
            }
        },
    }

    class FakeResponse:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return payload

    class FakeSession:
        @staticmethod
        def get(url, **_):
            assert url == data_source.TENCENT_KLINE_URL
            return FakeResponse()

    monkeypatch.setattr(data_source, "_history_session", lambda: FakeSession())
    rows = data_source.get_daily_history(
        symbol, date(2026, 9, 10), date(2026, 9, 11), "tencent"
    )
    assert len(rows) == 1
    row = rows.iloc[0]
    assert row.symbol == symbol
    assert row.date.date() == date(2026, 9, 10)
    assert row.volume == pytest.approx(expected_vol)
    assert row.amount == pytest.approx(302_439_700.0)
    assert row.turnover == pytest.approx(2.08)


def test_replace_source_switches_cleanly_without_mixing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    day1 = date(2026, 9, 10)
    day2 = date(2026, 9, 11)
    monkeypatch.setattr(data_source, "get_trading_days", lambda: (day1, day2))
    stocks = pd.DataFrame(
        [{"symbol": "600000", "name": "浦发银行", "market": "沪市主板"}]
    )
    monkeypatch.setattr(data_source, "get_stock_list", lambda source: stocks)
    monkeypatch.setattr(
        data_source,
        "get_daily_history",
        lambda symbol, start, end, source: pd.DataFrame(
            {
                "symbol": [symbol],
                "date": [pd.Timestamp(day2)],
                "open": [20.0],
                "high": [21.0],
                "low": [19.5],
                "close": [20.5],
                "volume": [200.0],
                "amount": [410000.0],
                "turnover": [1.5],
            }
        ),
    )
    with database.connect() as connection:
        database.save_daily(
            connection,
            pd.DataFrame(
                {
                    "symbol": ["600000"],
                    "date": [day1],
                    "open": [10.0],
                    "high": [11.0],
                    "low": [9.5],
                    "close": [10.5],
                    "volume": [100.0],
                    "amount": [105000.0],
                    "turnover": [1.0],
                }
            ),
        )
        database.save_state(history_source="sina")
        with pytest.raises(ValueError, match="混合前复权"):
            data_source.update_history(
                connection, day2, initialize=True, source="tencent"
            )
        result = data_source.update_history(
            connection,
            day2,
            initialize=True,
            source="tencent",
            replace_source=True,
        )
        rows = database.load_daily(connection, "600000")

    assert result["saved"] == 1
    assert database.load_state()["history_source"] == "tencent"
    assert rows.date.dt.date.tolist() == [day2]
    assert rows.iloc[0].close == pytest.approx(20.5)


def test_eastmoney_list_failure_explains_initialization_stage(monkeypatch):
    def unavailable():
        raise ConnectionError("remote closed")

    monkeypatch.setattr(data_source.ak, "stock_zh_a_spot_em", unavailable)
    with pytest.raises(RuntimeError, match="尚未开始下载日线") as error:
        data_source.get_stock_list("eastmoney")
    assert isinstance(error.value.__cause__, ConnectionError)
