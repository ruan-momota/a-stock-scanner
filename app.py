"""个人使用的实时扫描、关注复盘、数据维护及历史回测页面。"""

import json
import logging
from datetime import datetime

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

from src import backtest, config, data_source, database, scanner

logger = logging.getLogger(__name__)

st.set_page_config(page_title="A 股低位放量扫描", layout="wide")
st.title("A 股低位放量扫描")
st.caption("低位、放量与日内价格位置帮助确定查看顺序，评分不代表收益预测。")


def show_maintenance_notice():
    notice = st.session_state.pop("maintenance_notice", None)
    if not notice:
        return
    level, message = notice
    if level == "success":
        st.success(message)
    elif level == "warning":
        st.warning(message)
    else:
        st.error(message)


def _append_intraday_bar(
    history: pd.DataFrame, row, scan_timestamp: str | None
) -> tuple[pd.DataFrame, bool]:
    if not scan_timestamp or history.empty:
        return history, False
    scan_day = pd.Timestamp(scan_timestamp).normalize()
    latest_day = pd.to_datetime(history["date"]).max().normalize()
    if scan_day <= latest_day:
        return history, False
    price = float(row.price)
    day_high = float(row.day_high)
    day_low = float(row.day_low)
    if not (price > 0 and day_high > 0 and day_low > 0 and day_high >= day_low):
        return history, False
    change_pct = row.change_pct
    if pd.notna(change_pct) and change_pct > -100:
        prev_close = price / (1 + float(change_pct) / 100)
    else:
        prev_close = float(history.iloc[-1]["close"])
    intraday_open = min(max(prev_close, day_low), day_high)
    intraday_volume = float(row.amount) / price / 100.0 if row.amount > 0 else 0.0
    intraday = pd.DataFrame(
        [
            {
                "symbol": row.symbol,
                "date": scan_day,
                "open": intraday_open,
                "high": day_high,
                "low": day_low,
                "close": price,
                "volume": intraday_volume,
                "amount": float(row.amount),
                "turnover": float(row.turnover) if pd.notna(row.turnover) else 0.0,
                "adj_factor": float(history.iloc[-1].get("adj_factor", 1.0)),
            }
        ]
    )
    return pd.concat([history, intraday], ignore_index=True), True


def _render_kline_chart(
    connection, symbol: str, *, intraday_row=None, scan_timestamp: str | None = None
):
    history = database.load_daily(connection, symbol, tail_days=180)
    if history.empty:
        st.info("暂无历史日线。")
        return
    base_120 = history.tail(120)
    high_120 = float(base_120["high"].max())
    low_120 = float(base_120["low"].min())
    threshold_30 = low_120 + (high_120 - low_120) * config.BOTTOM_POSITION_MAX
    has_intraday = False
    if intraday_row is not None:
        history, has_intraday = _append_intraday_bar(
            history, intraday_row, scan_timestamp
        )
    for window in (20, 60):
        history[f"MA{window}"] = history.close.rolling(window).mean()
    history = history.tail(121 if has_intraday else 120).reset_index(drop=True)
    figure = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        row_heights=[0.75, 0.25],
        vertical_spacing=0.04,
    )
    figure.add_trace(
        go.Candlestick(
            x=history.date,
            open=history.open,
            high=history.high,
            low=history.low,
            close=history.close,
            name="前复权日线",
            increasing_line_color="#d64b4b",
            decreasing_line_color="#249867",
        ),
        row=1,
        col=1,
    )
    for window in (20, 60):
        figure.add_trace(
            go.Scatter(x=history.date, y=history[f"MA{window}"], name=f"MA{window}"),
            row=1,
            col=1,
        )
    if high_120 > low_120 > 0:
        figure.add_hline(
            y=high_120,
            line_dash="dash",
            line_color="#94a3b8",
            annotation_text=f"120日高 {high_120:.2f}",
            annotation_position="top left",
            row=1,
            col=1,
        )
        figure.add_hline(
            y=threshold_30,
            line_dash="dot",
            line_color="#f59e0b",
            annotation_text=f"30%低位线 {threshold_30:.2f}",
            annotation_position="top left",
            row=1,
            col=1,
        )
        figure.add_hline(
            y=low_120,
            line_dash="dash",
            line_color="#22c55e",
            annotation_text=f"120日低 {low_120:.2f}",
            annotation_position="bottom left",
            row=1,
            col=1,
        )
    bar_colors = ["#64748b"] * len(history)
    if has_intraday and bar_colors:
        bar_colors[-1] = "#f59e0b"
    figure.add_trace(
        go.Bar(
            x=history.date,
            y=history.volume,
            name="成交量（手）",
            marker_color=bar_colors,
        ),
        row=2,
        col=1,
    )
    figure.update_layout(
        height=650,
        xaxis_rangeslider_visible=False,
        margin={"l": 10, "r": 10, "t": 20, "b": 10},
    )
    st.plotly_chart(figure, width="stretch")
    if has_intraday:
        st.caption(
            "注：最右侧橙色量柱对应当日盘中实时 K 线（开盘价按昨收近似、成交量按成交额/最新价估算）。"
        )


def show_detail(connection, row, *, scan_timestamp: str | None = None):
    st.subheader(f"{row.symbol} · {row['name']}")
    columns = st.columns(6)
    for column, label, value in zip(
        columns,
        ["最新价", "涨跌幅", "量比", "换手率", "成交额", "CLV"],
        [
            f"{row.price:.2f}",
            f"{row.change_pct:.2f}%",
            f"{row.volume_ratio:.2f}",
            f"{row.turnover:.2f}%",
            f"{row.amount / 1e8:.2f} 亿元",
            f"{row.clv:.2f}",
        ],
    ):
        column.metric(label, value)
    if pd.notna(row.position_120):
        st.write(
            f"位于 120 日价格区间底部 {row.position_120:.1%}；"
            f"比 120 日高点低 {-row.drawdown_120:.1%}；"
            f"距 60 日低点上涨 {row.distance_low_60:.1%}；量比 {row.volume_ratio:.2f}。"
        )

    if scan_timestamp:
        existing_note = ""
        saved_signals = database.load_signals(connection)
        if not saved_signals.empty:
            matched = saved_signals.loc[
                (saved_signals["symbol"] == row.symbol)
                & (
                    pd.to_datetime(saved_signals["timestamp"])
                    == pd.Timestamp(scan_timestamp)
                )
            ]
            if not matched.empty and pd.notna(matched.iloc[0]["note"]):
                existing_note = str(matched.iloc[0]["note"])
        note_col, btn_col = st.columns([4, 1])
        note = note_col.text_input(
            "复盘笔记（选填）",
            value=existing_note,
            placeholder="记录关注理由，例如：低位放量反包、突破MA20...",
            key=f"signal_note_{scan_timestamp}_{row.symbol}",
        )
        btn_col.write("")
        btn_col.write("")
        if btn_col.button(
            "加入关注",
            use_container_width=True,
            key="btn_save_signal",
        ):
            database.save_signal(
                connection,
                scan_timestamp,
                row.symbol,
                row["name"],
                float(row.priority_score),
                note,
            )
            st.success(f"已将 {row.symbol} · {row['name']} 保存到“关注复盘”。")

    _render_kline_chart(
        connection, row.symbol, intraday_row=row, scan_timestamp=scan_timestamp
    )


def dashboard():
    bar_scan, bar_history = st.columns([1, 3])
    clicked = bar_scan.button("扫描一次", key="btn_scan_once")
    try:
        with database.connect() as connection:
            phase = "手动待命"
            if clicked:
                st.session_state.scan_history_select = None
                try:
                    now = datetime.now(config.TIMEZONE)
                    phase = scanner.market_phase(now)
                    scan_meta, _ = scanner.scan_once(connection, now)
                    st.session_state.scan_error = None
                    st.session_state.phase = phase
                    if phase != "交易中":
                        st.session_state.scan_notice = (
                            "info",
                            (
                                f"当前处于【{phase}】，仅在交易时段（交易日 09:30–11:30、13:00–15:00）"
                                "可执行盘中扫描；下方继续展示上次扫描结果，也可切换到“低位股票池”预览最新池子。"
                            ),
                        )
                    else:
                        st.session_state.scan_notice = (
                            "success",
                            (
                                f"扫描完成：共扫描股票池 {scan_meta.get('pool_size', 0)} 只，"
                                f"命中放量候选 {scan_meta.get('candidate_count', 0)} 只。"
                            ),
                        )
                except Exception as exc:
                    logger.exception("页面扫描失败")
                    st.session_state.scan_error = str(exc)
                    st.session_state.scan_notice = None
            if st.session_state.get("scan_error"):
                st.error(
                    f"本轮扫描失败：{st.session_state.scan_error}。保留上次成功结果。"
                )
            elif st.session_state.get("scan_notice"):
                level, message = st.session_state.scan_notice
                if level == "success":
                    st.success(message)
                else:
                    st.info(message)
            timestamps = database.list_scan_timestamps(connection)
            history_options = [None, *timestamps]
            selected_ts = bar_history.selectbox(
                "查看扫描批次",
                history_options,
                format_func=lambda value: (
                    "最新扫描"
                    if value is None
                    else pd.Timestamp(value).strftime("%Y-%m-%d %H:%M:%S")
                ),
                key="scan_history_select",
                label_visibility="collapsed",
            )
            if selected_ts is None:
                metadata, rows = database.load_latest_scan(connection)
            else:
                metadata, rows = database.load_scan_by_timestamp(
                    connection, selected_ts
                )
                st.info(
                    f"正在回看历史扫描批次：{pd.Timestamp(selected_ts).strftime('%Y-%m-%d %H:%M:%S')}（选回“最新扫描”可恢复最新视图）。"
                )
            st.caption(
                f"状态：{st.session_state.get('phase', phase)} · "
                f"当前展示扫描：{metadata.get('timestamp', '尚未扫描')}（上海时间）"
            )
            if not database.load_state().get("pool_date"):
                st.info("还没有低位股票池，可在左侧“数据维护”点击更新并建池。")
            filters = st.columns(4)
            ratio = filters[0].number_input(
                "最低量比",
                min_value=config.VOLUME_RATIO_MIN,
                value=config.VOLUME_RATIO_MIN,
                step=0.1,
            )
            amount = filters[1].number_input(
                "最低成交额（万元）",
                min_value=config.MIN_AMOUNT / 10000,
                value=config.MIN_AMOUNT / 10000,
                step=1000.0,
            )
            position = filters[2].number_input(
                "最大120日价格位置",
                min_value=0.0,
                max_value=config.BOTTOM_POSITION_MAX,
                value=config.BOTTOM_POSITION_MAX,
                step=0.01,
            )
            score = filters[3].number_input(
                "最低评分", min_value=0.0, max_value=100.0, value=0.0
            )
            position_ok = rows.position_120.isna() | (rows.position_120 <= position)
            shown = rows.loc[
                (rows.volume_ratio >= ratio)
                & (rows.amount >= amount * 10000)
                & position_ok
                & (rows.priority_score >= score)
            ]
            metrics = st.columns(3)
            current_pool_date = database.load_state().get("pool_date")
            if selected_ts is None and current_pool_date:
                pool_size = len(database.load_pool(connection, current_pool_date))
                pool_label = f"最新低位股票池（{current_pool_date}）"
            else:
                pool_size = metadata.get(
                    "pool_size", len(database.load_pool(connection))
                )
                pool_label = "低位股票池"
            metrics[0].metric(pool_label, pool_size)
            metrics[1].metric("扫描候选", metadata.get("candidate_count", 0))
            metrics[2].metric("显示条件内候选", len(shown))
            count = st.radio("显示数量", [50, 20], horizontal=True)
            shown = shown.head(count).reset_index(drop=True)
            if shown.empty:
                st.info("暂无符合显示条件的候选。")
                return
            columns = [
                "symbol",
                "name",
                "price",
                "change_pct",
                "volume_ratio",
                "amount",
                "turnover",
                "position_120",
                "clv",
                "priority_score",
            ]
            labels = [
                "代码",
                "名称",
                "最新价",
                "涨跌幅(%)",
                "量比",
                "成交额(元)",
                "换手率(%)",
                "120日价格位置",
                "CLV",
                "查看优先级评分",
            ]
            event = st.dataframe(
                shown[columns],
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                column_config=dict(zip(columns, labels)),
                key=f"results_{metadata.get('timestamp')}",
            )
            if event.selection.rows:
                st.session_state.detail_symbol = shown.iloc[
                    event.selection.rows[0]
                ].symbol
            symbols = rows.symbol.tolist()
            selected = st.session_state.get("detail_symbol")
            options = [None, *symbols]
            symbol = st.selectbox(
                "个股详情",
                options,
                index=options.index(selected) if selected in symbols else 0,
                format_func=lambda value: (
                    "选择股票或点击上方表格" if value is None else value
                ),
                key="detail_symbol_select",
            )
            if symbol is not None:
                show_detail(
                    connection,
                    rows.loc[rows.symbol == symbol].iloc[0],
                    scan_timestamp=metadata.get("timestamp"),
                )
    except Exception as exc:
        logger.exception("页面读取失败")
        st.error(f"无法读取数据：{exc}。请关闭其他命令行或页面进程后重试。")


def render_signals_tab():
    st.caption(
        "记录人工关注的候选股票及复盘笔记，自动结合最新前复权收盘价追踪后续表现。"
    )
    try:
        with database.connect() as connection:
            signals = database.load_signals(connection)
            if signals.empty:
                st.info(
                    "暂无关注记录。在“实时扫描”页点选个股后，可点击“加入关注”并写下复盘笔记。"
                )
                return
            valid_returns = signals["return_since"].dropna()
            stats = st.columns(4)
            stats[0].metric("累计关注", len(signals))
            stats[1].metric("已有后续行情", len(valid_returns))
            stats[2].metric(
                "平均后续涨跌幅",
                f"{valid_returns.mean():.2%}" if not valid_returns.empty else "—",
            )
            stats[3].metric(
                "上涨占比",
                f"{(valid_returns > 0).mean():.1%}" if not valid_returns.empty else "—",
            )
            display = signals.copy()
            display["timestamp"] = pd.to_datetime(display["timestamp"]).dt.strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            display["latest_date"] = display["latest_date"].map(
                lambda value: (
                    "—" if pd.isna(value) else pd.Timestamp(value).strftime("%Y-%m-%d")
                )
            )
            display["return_since"] = display["return_since"].map(
                lambda value: "—" if pd.isna(value) else f"{value:.2%}"
            )
            columns = [
                "timestamp",
                "symbol",
                "name",
                "priority_score",
                "signal_price",
                "latest_date",
                "latest_close",
                "return_since",
                "note",
            ]
            labels = [
                "关注时间",
                "代码",
                "名称",
                "当时评分",
                "关注价",
                "最新日线",
                "最新收盘价",
                "关注以来涨跌幅",
                "复盘笔记",
            ]
            st.dataframe(
                display[columns],
                hide_index=True,
                column_config=dict(zip(columns, labels)),
                width="stretch",
            )
            st.divider()
            options = list(range(len(signals)))
            idx = st.selectbox(
                "管理关注记录",
                options,
                format_func=lambda i: (
                    f"{pd.Timestamp(signals.iloc[i]['timestamp']).strftime('%Y-%m-%d %H:%M:%S')} · "
                    f"{signals.iloc[i]['symbol']} {signals.iloc[i]['name']}"
                ),
                key="manage_signal_select",
            )
            target = signals.iloc[idx]
            edit_col, save_col, del_col = st.columns([4, 1, 1])
            new_note = edit_col.text_input(
                "更新复盘笔记",
                value="" if pd.isna(target["note"]) else str(target["note"]),
                key=f"edit_signal_note_{target['timestamp']}_{target['symbol']}",
            )
            save_col.write("")
            save_col.write("")
            if save_col.button(
                "更新笔记",
                use_container_width=True,
                key="btn_update_signal_note",
            ):
                database.save_signal(
                    connection,
                    target["timestamp"],
                    target["symbol"],
                    target["name"],
                    float(target["priority_score"]),
                    new_note,
                )
                st.session_state.maintenance_notice = (
                    "success",
                    f"已更新 {target['symbol']} · {target['name']} 的复盘笔记。",
                )
                st.rerun()
            del_col.write("")
            del_col.write("")
            if del_col.button(
                "删除记录",
                use_container_width=True,
                key="btn_delete_signal",
            ):
                database.delete_signal(
                    connection, target["timestamp"], target["symbol"]
                )
                st.session_state.maintenance_notice = (
                    "success",
                    f"已删除 {target['symbol']} · {target['name']} 的关注记录。",
                )
                st.rerun()
    except Exception as exc:
        logger.exception("读取关注记录失败")
        st.error(f"无法读取关注记录：{exc}")


def _read_text_compat(path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _load_saved_backtest():
    output = config.DB_PATH.parent / "backtest"
    summary_path = output / "summary.csv"
    excursions_path = output / "excursions.json"
    if not summary_path.exists() or not excursions_path.exists():
        return None
    try:
        try:
            summary = pd.read_csv(summary_path, encoding="utf-8")
        except UnicodeDecodeError:
            summary = pd.read_csv(summary_path, encoding="gb18030")
        excursions = json.loads(_read_text_compat(excursions_path))
    except Exception:
        logger.exception("读取本地回测缓存失败")
        return None
    return summary, excursions


def render_backtest_tab():
    st.caption("基于收盘日线近似统计历史收益分布，不等同于盘中实时成交效果。")
    controls = st.columns(3)
    clv_min = controls[0].selectbox(
        "CLV 下限",
        [None, 0.6, 0.8],
        format_func=lambda value: "不限" if value is None else f"> {value}",
        key="bt_clv_min",
    )
    turnover_min = controls[1].number_input(
        "最低换手率（%，0 表示不限）",
        min_value=0.0,
        value=0.0,
        step=0.5,
        key="bt_turnover_min",
    )
    position_max = controls[2].number_input(
        "最大120日价格位置",
        min_value=0.01,
        max_value=1.0,
        value=config.BOTTOM_POSITION_MAX,
        step=0.05,
        key="bt_position_max",
    )
    run_clicked = st.button("运行历史回测", key="btn_run_backtest")
    if run_clicked:
        try:
            with (
                st.spinner("正在计算历史日线回测..."),
                database.connect() as connection,
            ):
                summary, excursions, output = backtest.run_and_export(
                    connection,
                    clv_min=clv_min,
                    turnover_min=turnover_min if turnover_min > 0 else None,
                    position_max=position_max,
                )
            st.session_state.backtest_result = (summary, excursions)
            st.success(f"回测完成，结果已导出至 {output}。")
        except Exception as exc:
            logger.exception("页面回测失败")
            st.error(f"回测失败：{exc}")
    cached = st.session_state.get("backtest_result") or _load_saved_backtest()
    if cached is None:
        st.info("暂无回测结果，点击上方“运行历史回测”即可生成。")
        return
    summary, excursions = cached
    stats = st.columns(4)
    stats[0].metric("信号总数", excursions.get("信号数", 0))
    stats[1].metric("完整20日样本", excursions.get("完整20日样本数", 0))
    mfe = excursions.get("平均MFE")
    mae = excursions.get("平均MAE")
    stats[2].metric(
        "未来20日平均 MFE",
        f"{mfe:.2%}" if mfe is not None and not pd.isna(mfe) else "—",
    )
    stats[3].metric(
        "未来20日平均 MAE",
        f"{mae:.2%}" if mae is not None and not pd.isna(mae) else "—",
    )
    display = summary.copy()
    for column in ("平均收益", "收益中位数", "上涨比例", "下跌比例"):
        if column in display.columns:
            display[column] = display[column].map(
                lambda value: "—" if pd.isna(value) else f"{value:.2%}"
            )
    st.dataframe(display, hide_index=True, width="stretch")


def _format_update_summary(result: dict, *, pool_size: int | None = None) -> str:
    parts = [
        f"日期 {result['date']}",
        f"新增 {result['saved']} 只",
        f"跳过 {result['skipped']} 只",
    ]
    adjusted = result.get("adjusted") or []
    if adjusted:
        parts.append(f"除权复权 {len(adjusted)} 只")
    failed = result.get("failed") or {}
    if failed:
        parts.append(f"缺失/失败 {len(failed)} 只")
    if pool_size is not None:
        parts.append(f"低位池 {pool_size} 只")
    return "，".join(parts)


SOURCE_LABELS = {
    "tencent": "腾讯前复权（推荐，约 1-2 分钟）",
    "sina": "新浪前复权（较慢，约 30 分钟）",
    "eastmoney": "东方财富前复权（约 2-3 分钟，部分网络易限流）",
}


def render_maintenance_sidebar():
    st.sidebar.subheader("数据维护")
    state = database.load_state()
    total_stocks = 0
    try:
        with database.connect() as connection:
            total_stocks = database.stock_count(connection)
    except Exception as exc:
        logger.exception("侧边栏读取状态失败")
        st.sidebar.error(f"读取状态失败：{exc}")
    update_info = state.get("update", {})
    current_source = state.get("history_source")
    st.sidebar.caption(
        f"标的：{total_stocks} 只 · "
        f"历史源：{current_source or '未初始化'} · "
        f"最近更新：{update_info.get('date', '尚未更新')} · "
        f"股票池：{state.get('pool_date', '尚未生成')}"
    )

    update_and_pool = st.sidebar.button(
        "一键更新并建池",
        type="primary",
        use_container_width=True,
        key="btn_update_and_pool",
    )
    col_update, col_pool = st.sidebar.columns(2)
    update_only = col_update.button(
        "更新日线",
        use_container_width=True,
        key="btn_update_only",
    )
    pool_only = col_pool.button(
        "生成股票池",
        use_container_width=True,
        key="btn_build_pool",
    )
    with st.sidebar.expander("初始化 / 补齐历史日线（接口配置）", expanded=True):
        source_options = list(data_source.HISTORY_SOURCES)
        default_source = (
            current_source if current_source in source_options else "tencent"
        )
        selected_source = st.selectbox(
            "历史日线接口",
            source_options,
            index=source_options.index(default_source),
            format_func=lambda value: SOURCE_LABELS.get(value, value),
            key="init_history_source",
        )
        if current_source and selected_source != current_source:
            st.info(
                f"当前库历史源为 {current_source}，切换为 {selected_source} 将清空旧日线并按新接口全量重拉近 250 日（历史扫描与关注记录保留）。"
            )
        st.caption(
            "首次使用、切换接口或漏更超过 1 个交易日时使用；支持断点续传。每日收盘更新与盘中扫描继续使用新浪批量接口。"
        )
        auto_pool = st.checkbox(
            "完成后自动生成股票池", value=True, key="chk_init_auto_pool"
        )
        init_clicked = st.button(
            "初始化 / 补齐近 250 日日线",
            use_container_width=True,
            key="btn_init_history",
        )

    if not (update_and_pool or update_only or pool_only or init_clicked):
        return

    progress_bar = st.sidebar.progress(0.0, text="正在准备执行...")

    def on_progress(done: int, total: int, message: str):
        ratio = min(max(done / max(total, 1), 0.0), 1.0)
        progress_bar.progress(ratio, text=message)

    try:
        day = scanner.last_completed_day(datetime.now(config.TIMEZONE))
        with database.connect() as connection:
            if update_and_pool or update_only:
                result = data_source.update_history(
                    connection, day, initialize=False, progress=on_progress
                )
                pool_size = None
                if update_and_pool:
                    progress_bar.progress(0.95, text="正在生成低位股票池...")
                    pool = scanner.build_pool(connection, day)
                    pool_size = len(pool)
                level = "warning" if result.get("failed") else "success"
                prefix = "一键更新并建池完成" if update_and_pool else "日线快照更新完成"
                st.session_state.maintenance_notice = (
                    level,
                    f"{prefix}：{_format_update_summary(result, pool_size=pool_size)}。",
                )
            elif pool_only:
                progress_bar.progress(0.5, text=f"正在生成 {day} 低位股票池...")
                pool = scanner.build_pool(connection, day)
                st.session_state.maintenance_notice = (
                    "success",
                    f"已生成 {day} 低位股票池，共 {len(pool)} 只。",
                )
            elif init_clicked:
                result = data_source.update_history(
                    connection,
                    day,
                    initialize=True,
                    source=selected_source,
                    replace_source=bool(
                        current_source and selected_source != current_source
                    ),
                    progress=on_progress,
                )
                pool_size = None
                if auto_pool:
                    progress_bar.progress(0.98, text="正在生成低位股票池...")
                    pool = scanner.build_pool(connection, day)
                    pool_size = len(pool)
                level = "warning" if result.get("failed") else "success"
                st.session_state.maintenance_notice = (
                    level,
                    f"历史日线初始化/补齐完成（{selected_source}）：{_format_update_summary(result, pool_size=pool_size)}。",
                )
    except Exception as exc:
        logger.exception("页面数据维护失败")
        st.session_state.maintenance_notice = ("error", f"执行失败：{exc}")
    finally:
        progress_bar.empty()
    st.rerun()


def render_pool_tab():
    state = database.load_state()
    pool_date = state.get("pool_date")
    if not pool_date:
        st.info("暂无低位股票池，请先在左侧“数据维护”点击初始化/更新并建池。")
        return
    try:
        with database.connect() as connection:
            pool = database.load_pool(connection, pool_date)
            if pool.empty:
                st.info(f"{pool_date} 暂无符合低位条件的股票。")
                return
            st.caption(
                f"低位股票池日期：{pool_date} · 共 {len(pool)} 只（按底部得分从高到低排列；盘中扫描仅监控该池内标的）。"
            )
            keyword = st.text_input(
                "搜索代码或名称",
                placeholder="输入 6 位代码或股票简称过滤，例如 600000 / 银行",
                key="pool_search_keyword",
            ).strip()
            filtered = pool
            if keyword:
                mask = filtered["symbol"].str.contains(
                    keyword, case=False, na=False
                ) | filtered["name"].str.contains(keyword, case=False, na=False)
                filtered = filtered.loc[mask]
            display = filtered.copy()
            for column in ("position_120", "drawdown_120", "distance_low_60"):
                display[column] = display[column].map(
                    lambda value: "—" if pd.isna(value) else f"{value:.1%}"
                )
            display["bottom_score"] = display["bottom_score"].map(
                lambda value: "—" if pd.isna(value) else f"{value:.3f}"
            )
            columns = [
                "symbol",
                "name",
                "close",
                "position_120",
                "drawdown_120",
                "distance_low_60",
                "bottom_score",
            ]
            labels = [
                "代码",
                "名称",
                "最新收盘价",
                "120日价格位置",
                "120日回撤",
                "距60日低点涨幅",
                "底部得分",
            ]
            st.dataframe(
                display[columns].head(200),
                hide_index=True,
                column_config=dict(zip(columns, labels)),
                width="stretch",
            )
            if len(filtered) > 200:
                st.caption(
                    f"当前匹配 {len(filtered)} 只，表格仅展示前 200 只；可通过上方搜索框精准定位。"
                )
            symbols = filtered["symbol"].tolist()
            if not symbols:
                st.info("未匹配到符合搜索条件的股票。")
                return
            name_map = dict(zip(filtered["symbol"], filtered["name"]))
            selected = st.selectbox(
                "查看池内个股 K 线",
                [None, *symbols[:200]],
                format_func=lambda value: (
                    "选择股票查看 120 日前复权 K 线"
                    if value is None
                    else f"{value} · {name_map.get(value, '')}"
                ),
                key="pool_detail_symbol_select",
            )
            if selected is not None:
                row = filtered.loc[filtered["symbol"] == selected].iloc[0]
                st.subheader(f"{row.symbol} · {row['name']}")
                st.write(
                    f"收盘价 {row.close:.2f}；120 日位置 {row.position_120:.1%}；"
                    f"120 日回撤 {row.drawdown_120:.1%}；距 60 日低点 +{row.distance_low_60:.1%}；"
                    f"底部得分 {row.bottom_score:.3f}。"
                )
                _render_kline_chart(connection, selected)
    except Exception as exc:
        logger.exception("读取低位股票池失败")
        st.error(f"无法读取低位股票池：{exc}")


show_maintenance_notice()
tab_scan, tab_pool, tab_signals, tab_backtest = st.tabs(
    ["实时扫描", "低位股票池", "关注复盘", "历史回测"]
)
with tab_scan:
    dashboard()
with tab_pool:
    render_pool_tab()
with tab_signals:
    render_signals_tab()
with tab_backtest:
    render_backtest_tab()
render_maintenance_sidebar()
