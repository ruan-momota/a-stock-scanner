# AGENTS.md

本文件面向后续接手或协作开发本仓库的 Agent 与开发者，汇总项目架构、核心业务规则、数据口径、常用命令及修改约束。

## 1. 项目概览

**A 股低位放量扫描工具（`a-stock-scanner`）**：个人选股辅助工具。

- **核心定位**：收盘后基于日线筛选“低位股票池”，交易时段按量比与成交额扫描放量候选并计算查看优先级评分，全量落盘以便复盘。
- **重要边界**：`priority_score` 仅用于决定人工看盘顺序，**不是收益预测**；历史回测基于收盘日线近似，不等同于盘中实时成交效果。

## 2. 技术栈与常用命令

- **环境**：Python 3.12+，使用 `uv` 管理依赖（配置见 `pyproject.toml`）。
- **核心依赖**：`akshare`、`requests`、`duckdb`、`pandas`、`numpy`、`streamlit`、`plotly`；开发工具：`pytest`、`ruff`。

```bash
# 安装依赖
uv sync

# 初始化历史日线（默认新浪前复权，最近 250 个交易日，支持断线重跑跳过已完成股票）
uv run python main.py init

# 每日收盘后：单次新浪全市场快照追加最新日线 + 生成低位股票池
uv run python main.py update
uv run python main.py pool

# 盘中手动扫描（命令行模式）
uv run python main.py scan

# 启动 Streamlit 看板（按需手动扫描）
uv run streamlit run app.py

# 历史日线近似回测（结果覆盖写入 data/backtest/）
uv run python main.py backtest
uv run python main.py backtest --clv-min 0.6 --turnover-min 5 --position-max 0.2

# 质量检查（改动代码后务必运行）
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

## 3. 目录与模块职责

| 路径 | 职责说明 |
| :--- | :--- |
| `main.py` | CLI 入口，解析 `init` / `update` / `pool` / `scan` / `backtest` 子命令与参数校验 |
| `app.py` | Streamlit 实时看板：按需手动扫描、历史扫描批次切换、四维显示过滤（不改库）、个股 120 日 K 线/MA20/MA60/当日实时 K 线与 120 日参考线、关注笔记（`signals`）与“关注复盘”标签页、侧边栏数据维护（带进度条）及历史回测标签页 |
| `src/config.py` | 策略阈值、并发线程数、超时重试、回测窗口及上海时区等全部常量 |
| `src/data_source.py` | 股票范围过滤、历史日线拉取与清洗、全市场快照增量更新、新浪 100 只/批实时行情拉取及盘中量比/换手率估算 |
| `src/database.py` | DuckDB 建表与读写接口，以及同目录状态文件 `data/market.json` 的原子读写 |
| `src/features.py` | 低位特征、CLV、低位池筛选掩码与优先级评分公式（日线回测与盘中扫描共用） |
| `src/scanner.py` | 交易时段判定、最近完整交易日计算、`build_pool`、`scan_once` |
| `src/backtest.py` | 日线近似回测：计算 5/10/20/60 日未来收益及次日起 20 日 MFE/MAE 统计 |
| `tests/` | `test_data_source.py`、`test_features.py`、`test_workflow.py`（含 Streamlit `AppTest`） |
| `data/` | 运行时本地数据：`market.duckdb`、`market.json`、`backtest/` 导出结果（请勿提交大体积本地数据） |

## 4. 核心业务逻辑与公式

1. **标的准入（`src/data_source.py:eligible_stocks`）**
   - 仅保留沪市主板 `60xxxx`、科创板 `688xxx`、深市主板 `00xxxx`、创业板 `300xxx` / `301xxx`（排除北交所）。
   - 剔除名称包含 `ST` 或 `退` 的股票。

2. **盘后低位股票池（`src/features.py:low_position_mask`）**
   - 有效日线不足 120 条不入池；需同时满足（阈值定义在 `src/config.py`）：
     - 120 日价格区间位置：`0 <= position_120 <= 0.30`
     - 相对 120 日高点回撤：`drawdown_120 <= -0.20`
     - 距 60 日低点涨幅：`0 <= distance_low_60 <= 0.15`
   - 底部得分：`bottom_score = clip((0.30 - position_120) / 0.30, 0, 1)`。

3. **盘中扫描与指标估算（`src/scanner.py:scan_once` & `src/data_source.py:get_realtime_quotes`）**
   - 仅在交易时段执行，且强校验存在上一交易日的 `stock_pool`；按 100 只/批请求 `hq.sinajs.cn`，不拉全市场。
   - **估算量比**：`累计成交量(手) / (过去20日均量 × 当日已交易时间比例)`（全天按 240 分钟计，最低 `1/240`）。
   - **估算换手率**：`累计成交量(手) / 近120日有效日线 median(volume / turnover)`。
   - **盘中门槛**：`amount >= 50,000,000`（5000 万元）且 `volume_ratio >= 1.8`。

4. **查看优先级评分（`src/features.py:calculate_scores`，0–100 分）**
   - `CLV = (price - day_low) / (day_high - day_low)`（需满足 `day_high > day_low` 且价格位于区间内）
   - `volume_score = clip((volume_ratio - 1) / 3, 0, 1)`
   - `turnover_score = clip(turnover / 5, 0, 1)`
   - `priority_score = (bottom_score * 0.35 + volume_score * 0.35 + clv * 0.20 + turnover_score * 0.10) * 100`

5. **历史回测（`src/backtest.py`）**
   - 条件：`low_position_mask` 且 `volume_ratio_daily >= 1.8`（可选叠加 `--clv-min`、`--turnover-min`、`--position-max`）。
   - `volume_ratio_daily` 使用 `shift(1).rolling(20).mean()`，严格排除信号当天成交量以防未来函数；MFE/MAE 从次日起算 20 个交易日，未来数据不足的样本按期限排除。

## 5. 存储结构与关键约束（开发必读）

- **DuckDB 五张表（`src/database.py`）**：
  - `stocks (symbol, name, market)`，主键 `symbol`；保存合格股票名单（老库如仍在 `market.json` 中会自动迁移并清理 JSON）。
  - `daily_prices (symbol, date, open, high, low, close, volume, amount, turnover, adj_factor)`，主键 `(symbol, date)`；`adj_factor` 默认 `1.0`（老库打开时自动 `ALTER TABLE` 迁移），`load_daily(..., end_date=..., tail_days=..., adjusted=True)` 支持按截止日与最近窗口截断并动态计算前复权价格。
  - `stock_pool (date, symbol, name, close, position_120, drawdown_120, distance_low_60, bottom_score)`，主键 `(date, symbol)`
  - `scan_results (timestamp, symbol, name, price, change_pct, amount, volume_ratio, turnover, day_high, day_low, clv, bottom_score, priority_score)`，主键 `(timestamp, symbol)`
  - `signals (timestamp, symbol, name, priority_score, note)`：人工关注与复盘笔记表，已在 `app.py` 个股详情与“关注复盘”标签页提供增删改查及后续复权涨跌幅追踪。
- **状态旁路文件 `data/market.json`**：通过写临时文件再 `replace` 原子更新，仅保存轻量元信息 `history_source`、`update`、`pool_date`、`scan`（不再存放 5000+ 股票大列表）。
- **单进程访问限制**：DuckDB 不允许并发写入/冲突锁定，`app.py`、命令行 `scan`、`update`、`pool`、`backtest` **不要同时运行**。
- **数据源与单位口径**：
  - 历史初始化/补齐支持 `tencent`（推荐，直连腾讯前复权 JSON，10 线程 + 每 50 只批量落盘，全市场约 1-2 分钟）、`sina`、`eastmoney`，均可在网页侧边栏“历史日线接口”下拉框选择；默认禁止混用不同前复权口径，显式传入 `replace_source=True`（网页切换源自动触发，CLI 通过 `--replace-source`）时会清空旧 `daily_prices`/`stock_pool` 并重拉（保留 `scan_results` 与 `signals`）。
  - 成交量统一存为**手**（新浪日线/快照/实时接口原始单位为股，均需 `/ 100`；腾讯日线沪深主板/创业板本身为手、仅科创板 `688xxx` 为股需 `/ 100`，成交额为万元需 `* 10000`）；换手率统一存为**百分比数值**（新浪日线原始为小数，需 `* 100`；腾讯日线及新浪全市场快照 `turnoverratio` 本身已是百分比数值，直接入库）。
  - **除权除息与断更保护**：每日 `update` 校验不存在缺失的中间交易日，并对比快照官方昨收 `settlement` 与库中上日收盘价 `prev_close`；若差值 `>= 0.005`，自动更新累计复权因子 `adj_factor = prev_adj_factor * (prev_close / settlement)`，不修改历史行。重跑 `init` 写入新前复权区间时，通过 `save_daily(..., stitch_qfq=True)` 自动衔接更早历史行的 `adj_factor`。`load_quote_baselines` 取最近 120 条有效 `turnover > 0` 记录，避免历史缺失值导致估算失效。
- **时区与非交易时段行为**：
  - 统一使用 `ZoneInfo("Asia/Shanghai")` 与新浪交易日历 `ak.tool_trade_date_hist_sina`（带 `lru_cache`）。
  - 非交易时段（盘前/午休/已收盘/非交易日）调用 `scan_once` 只回显上次结果，不写新记录；页面筛选条件只作用于展示，不影响 `scan_results` 落盘。
- **测试规范**：
  - 所有单元测试通过 `monkeypatch` 隔离 `config.DB_PATH`（使用 `tmp_path`）并 mock `akshare` / `requests`；新增测试禁止依赖外网或读写项目真实 `data/market.duckdb`。
- **变更记录约定**：
  - 涉及技术选型、架构调整、策略规则、核心逻辑或重要 Bug 优化的代码改动，完成后应同步将要点追加记录到 `docs/memory.md`。
- **已知小瑕疵（如顺手清理可留意）**：
  - `README.md` 顶部链接的 `docs/plan-v1.md` 所在 `docs/` 目录已加入 `.gitignore`。
