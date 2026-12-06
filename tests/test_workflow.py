from datetime import datetime, timedelta

import pandas as pd
import pytest
from test_features import history

from main import main
from src import config, data_source, database, scanner


def test_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    daily = history(180)
    daily.loc[119, "volume"] = 200.0
    day = daily.date.iloc[-1].date()
    now = datetime.combine(day + timedelta(days=1), datetime.min.time()).replace(
        hour=10, tzinfo=config.TIMEZONE
    )
    monkeypatch.setattr(scanner, "last_completed_day", lambda _: day)
    monkeypatch.setattr(
        data_source, "get_trading_days", lambda: (*daily.date.dt.date, now.date())
    )
    stocks = pd.DataFrame(
        [{"symbol": "600000", "name": "测试股票", "market": "沪市主板"}]
    )
    monkeypatch.setattr(data_source, "get_stock_list", lambda source: stocks)
    downloads = []

    def download(symbol, start, end, source):
        downloads.append((symbol, start, end))
        return daily.copy()

    monkeypatch.setattr(data_source, "get_daily_history", download)
    assert main(["init"]) == 0
    assert main(["update"]) == 0
    assert len(downloads) == 1
    assert downloads[-1][1] == daily.date.iloc[0].date()
    assert main(["pool"]) == 0
    assert main(["backtest"]) == 0
    assert (tmp_path / "backtest" / "summary.csv").exists()
    quotes = pd.DataFrame(
        [
            {
                "symbol": "600000",
                "name": "测试股票",
                "price": 11.0,
                "change_pct": 0.0,
                "amount": 1e8,
                "volume_ratio": 2.0,
                "turnover": 2.0,
                "day_high": 12.0,
                "day_low": 10.0,
            }
        ]
    )
    calls = []

    def realtime(*_):
        calls.append(1)
        return quotes.copy()

    monkeypatch.setattr(data_source, "get_realtime_quotes", realtime)
    with database.connect() as connection:
        assert len(database.load_daily(connection)) == 180
        metadata, candidates = scanner.scan_once(connection, now)
        assert len(candidates) == 1
        saved, rows = database.load_latest_scan(connection)
        assert saved == metadata
        assert rows.iloc[0].position_120 == candidates.iloc[0].position_120
        assert scanner.scan_once(connection, now.replace(hour=12))[0] == metadata
        assert len(calls) == 1

        def unavailable(*_):
            raise ConnectionError("行情接口不可用")

        monkeypatch.setattr(data_source, "get_realtime_quotes", unavailable)
        with pytest.raises(ConnectionError):
            scanner.scan_once(connection, now + timedelta(seconds=30))
        assert database.load_latest_scan(connection)[0] == metadata
        monkeypatch.setattr(data_source, "get_realtime_quotes", realtime)
        quotes.loc[0, "volume_ratio"] = 1.0
        empty_meta, empty = scanner.scan_once(connection, now + timedelta(minutes=1))
        assert empty.empty and empty_meta["candidate_count"] == 0
        assert database.load_latest_scan(connection)[1].empty
        assert (
            connection.execute("SELECT count(*) FROM scan_results").fetchone()[0] == 1
        )
        phases = iter(["交易中", "已收盘"])
        monkeypatch.setattr(scanner, "market_phase", lambda _: next(phases))
        scans = []
        monkeypatch.setattr(scanner, "scan_once", lambda *_: scans.append(1))
        monkeypatch.setattr(scanner.time, "sleep", lambda _: None)
        scanner.run_auto_scan(connection)
        assert scans == [1]


def test_page_manual_does_not_request_quotes(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")

    def forbidden(*_):
        raise AssertionError("手动打开页面不应请求行情")

    monkeypatch.setattr(data_source, "get_realtime_quotes", forbidden)
    app = AppTest.from_file(str(config.ROOT / "app.py")).run(timeout=15)
    assert not app.exception
    assert not app.error
    assert app.sidebar.radio[0].value == "手动"
    app.number_input[0].set_value(2.0).run()
    assert not app.exception
    assert not app.error


def test_page_scan_detail_and_mode_switch(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    daily = history()
    day = daily.date.iloc[-1].date()
    with database.connect() as connection:
        database.save_daily(connection, daily)
        database.save_state(stocks=[{"symbol": "600000", "name": "测试股票"}])
        pool = scanner.build_pool(connection, day)
    calls = []

    def scan(connection, now):
        calls.append(now)
        rows = pool.assign(
            price=11.0,
            change_pct=1.0,
            volume_ratio=2.0,
            amount=1e8,
            turnover=2.0,
            day_high=12.0,
            day_low=10.0,
            clv=0.5,
            priority_score=60.0,
        )
        metadata = database.save_scan(
            connection, rows, now.replace(tzinfo=None), day, 1
        )
        return metadata, rows

    monkeypatch.setattr(scanner, "market_phase", lambda _: "交易中")
    monkeypatch.setattr(scanner, "scan_once", scan)
    app = AppTest.from_file(str(config.ROOT / "app.py")).run(timeout=15)
    app.button[0].click().run()
    assert len(calls) == 1
    assert not app.error and not app.exception
    app.selectbox(key="detail_symbol_select").select("600000").run()
    assert len(app.get("plotly_chart")) == 1
    assert len(calls) == 1
    app.sidebar.radio[0].set_value("自动").run()
    assert len(calls) == 2
    app.session_state.next_scan = 0
    app.run()
    assert len(calls) == 3
    assert len(app.get("plotly_chart")) == 1
    app.sidebar.radio[0].set_value("手动").run()
    app.number_input[0].set_value(2.1).run()
    assert len(calls) == 3
    assert not app.error and not app.exception


def test_page_maintenance_buttons_and_backtest_tab(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    daily = history(180)
    daily.loc[119, "volume"] = 200.0
    day = daily.date.iloc[-1].date()
    monkeypatch.setattr(scanner, "last_completed_day", lambda _: day)
    updates = []

    def fake_update(connection, end, *, initialize=False, source=None, progress=None):
        updates.append((end, initialize))
        if progress is not None:
            progress(1, 1, "完成")
        result = {
            "date": end.isoformat(),
            "saved": 1,
            "adjusted": [],
            "failed": {},
            "skipped": 0,
        }
        database.save_state(update=result)
        return result

    monkeypatch.setattr(data_source, "update_history", fake_update)
    with database.connect() as connection:
        database.save_daily(connection, daily)
        database.save_stocks(
            connection, [{"symbol": "600000", "name": "测试股票", "market": "沪市主板"}]
        )

    app = AppTest.from_file(str(config.ROOT / "app.py")).run(timeout=15)
    assert not app.exception
    app.button(key="btn_update_and_pool").click().run(timeout=15)
    assert updates == [(day, False)]
    assert database.load_state().get("pool_date") == day.isoformat()
    assert not app.error and not app.exception

    app.button(key="btn_run_backtest").click().run(timeout=15)
    assert (tmp_path / "backtest" / "summary.csv").exists()
    assert not app.error and not app.exception

    app.sidebar.radio[0].set_value("自动").run(timeout=15)
    assert app.button(key="btn_update_and_pool").disabled
    assert app.button(key="btn_init_history").disabled
    assert app.button(key="btn_run_backtest").disabled


def test_history_scan_selector_and_signals_review_with_ex_rights(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "market.duckdb")
    daily = history(180)
    day = daily.date.iloc[-1].date()
    ts1 = datetime.combine(day + timedelta(days=1), datetime.min.time()).replace(
        hour=10
    )
    ts2 = ts1 + timedelta(minutes=30)
    with database.connect() as connection:
        database.save_daily(connection, daily)
        database.save_stocks(
            connection, [{"symbol": "600000", "name": "测试股票", "market": "沪市主板"}]
        )
        pool = scanner.build_pool(connection, day)
        row1 = pool.assign(
            price=11.0,
            change_pct=0.0,
            volume_ratio=2.0,
            amount=1e8,
            turnover=2.0,
            day_high=12.0,
            day_low=10.0,
            clv=0.5,
            priority_score=60.0,
        )
        row2 = row1.assign(price=11.5, priority_score=72.0)
        database.save_scan(connection, row1, ts1, day, 1)
        database.save_scan(connection, row2, ts2, day, 1)
        assert database.list_scan_timestamps(connection) == [ts2, ts1]
        hist_meta, hist_rows = database.load_scan_by_timestamp(connection, ts1)
        assert hist_meta["candidate_count"] == 1
        assert hist_rows.iloc[0].price == pytest.approx(11.0)

    app = AppTest.from_file(str(config.ROOT / "app.py")).run(timeout=15)
    assert not app.exception
    # 切换到历史扫描 ts1，点选个股查看（含当日盘中实时K线）并加入关注
    app.selectbox(key="scan_history_select").select(ts1).run(timeout=15)
    app.selectbox(key="detail_symbol_select").select("600000").run(timeout=15)
    assert len(app.get("plotly_chart")) == 1
    app.text_input(key=f"signal_note_{ts1.isoformat()}_600000").set_value(
        "首日放量突破"
    ).run(timeout=15)
    app.button(key="btn_save_signal").click().run(timeout=15)
    assert not app.error and not app.exception

    # 模拟后续发生 10 送 10 除权（收盘 6.6，adj_factor=2.0，相当于除权前 13.2，相对关注价 11.0 上涨 20%）
    next_day = ts1.date() + timedelta(days=1)
    with database.connect() as connection:
        database.save_daily(
            connection,
            pd.DataFrame(
                {
                    "symbol": ["600000"],
                    "date": [next_day],
                    "open": [6.0],
                    "high": [6.8],
                    "low": [5.9],
                    "close": [6.6],
                    "volume": [200.0],
                    "amount": [132000.0],
                    "turnover": [3.0],
                    "adj_factor": [2.0],
                }
            ),
        )
        saved = database.load_signals(connection)
        assert len(saved) == 1
        assert saved.iloc[0]["note"] == "首日放量突破"
        assert saved.iloc[0]["return_since"] == pytest.approx(0.20)

    # 在“关注复盘”标签页更新笔记并删除记录
    app = AppTest.from_file(str(config.ROOT / "app.py")).run(timeout=15)
    app.button(key="btn_delete_signal").click().run(timeout=15)
    with database.connect() as connection:
        assert database.load_signals(connection).empty
