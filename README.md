# A 股低位放量扫描

个人选股辅助工具：收盘日线生成低位股票池，盘中按量比、成交额筛选并评分，保存所有候选。规则和范围见 [第一版计划](docs/plan-v1.md)。

## 安装与首次运行

需要 Python 3.12 和 uv：

```bash
uv sync
uv run python main.py init
uv run python main.py pool
uv run streamlit run app.py
```

首次初始化通过新浪下载最近 250 个交易日，使用 3 个下载线程，数据统一由主线程保存。下载失败的股票会记录到日志及 `data/market.json`；部分失败命令返回非零，可直接重跑。已有目标日期数据的股票会自动跳过。有效日线不足 120 条的股票不入池。

## 数据来源

历史日线初始化/补齐支持在网页侧边栏自由选择数据源：
- **腾讯前复权（`tencent`，推荐）**：直连 `proxy.finance.qq.com` 单次 JSON 返回近 250 日前复权 OHLC/成交量/成交额/换手率，10 线程并发 + 每 50 只批量落盘，全市场约 1～2 分钟完成；
- **新浪前复权（`sina`）**：`ak.stock_zh_a_daily`，3 线程 + 间隔限速，全市场约 30 分钟；
- **东方财富前复权（`eastmoney`）**：`ak.stock_zh_a_hist`，约 2～3 分钟（部分网络可能限流）。

切换历史数据源时会自动清空旧日线并按新接口重拉，避免混合不同前复权口径（历史扫描与关注复盘记录保留）。每日更新直接请求新浪全市场快照（`Market_Center.getHQNodeData`），成交量从股转换为手，同时直接入库当日换手率（`turnoverratio`）并利用官方昨收（`settlement`）与本地上日收盘价自动检测除权除息、维护累计复权因子 `adj_factor`（查询时按最新因子动态前复权，不覆写历史行）。若距离上次更新缺失中间交易日，`update` 会提示先运行初始化/补齐。盘中扫描也使用新浪，只按批次请求本地低位股票池，不重复下载全市场行情。字段单位依据 [AKShare 股票数据文档](https://akshare.akfamily.xyz/data/stock/stock.html)。

## 每日使用

日常操作已全部集成到 Streamlit 网页中（无需再到命令行敲命令）：

- 启动页面后，在左侧 **“数据维护”** 面板可直接点击 **“一键更新并建池”**、**“更新日线”**、**“生成股票池”**，以及折叠区内的 **“初始化 / 补齐近 250 日日线”**（均带实时进度条）。
- 在 **“实时扫描”** 页点击 **“扫描一次”** 按需扫描，顶部下拉框可随时切换回看任意历史扫描批次；点选个股后 K 线图会自动拼接当日盘中实时 K 线并标出 120 日高/低点与 30% 低位参考线，可直接写复盘笔记并点击 **“加入关注”**。
- 在 **“关注复盘”** 标签页可集中管理收藏标的与笔记，系统按最新前复权收盘价自动追踪关注以来的涨跌幅。
- 在页面顶部切换到 **“历史回测”** 标签页，可直接配置参数并运行日线回测、查看统计结果。

如果偏好命令行，关闭页面和其他扫描程序后也可执行：

```bash
uv run python main.py update
uv run python main.py pool
uv run python main.py scan
```

更新只请求一次新浪全市场快照，再批量追加目标交易日尚未保存的数据。同一天重跑时已有数据自动跳过。快照缺失或停牌的股票不参与当日股票池。

页面采用按需手动扫描，点击“扫描一次”触发；非交易时段显示已有结果，不新增盘中信号。显示过滤不改变已保存记录。所有交易时间按 Asia/Shanghai。数据库采用单进程访问，页面、命令行扫描、更新及回测不要同时运行。

新浪批量报价不直接提供量比和换手率。盘中量比按“当前累计成交量 / 过去 20 日均量 / 当日已交易时间比例”估算；换手率根据最近 120 日有效成交量与换手率反推流通盘后估算。因此页面中的这两个盘中指标是筛选近似值，不是交易所原始字段。

## 历史验证

```bash
uv run python main.py backtest
uv run python main.py backtest --clv-min 0.6
uv run python main.py backtest --clv-min 0.8
uv run python main.py backtest --turnover-min 5
uv run python main.py backtest --position-max 0.2
```

输出 5/10/20/60 个交易日的样本数、均值、中位数、上涨和下跌比例，以及未来完整 20 日的平均 MFE/MAE。未来数据不足的样本按期限排除。结果保存在 `data/backtest/`，每次运行覆盖上次导出，比较时请另行保存。

日线量比使用此前 20 日均量，不包含信号当天；MFE/MAE 从次日起计算。该验证用收盘条件近似，不还原盘中量比，不代表实际交易收益。当前股票范围和短历史存在样本局限。真实盘中候选从首次扫描起持续存入 `scan_results`，几个月后的实际跟踪效果仍需积累数据后分析。

## 检查

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

主要文件：`main.py` 命令行，`app.py` 页面，`src/data_source.py` 行情与日线更新，`database.py` 存储，`features.py` 指标，`scanner.py` 扫描，`backtest.py` 历史统计，`config.py` 参数。四张表保存在 `data/market.duckdb`，旁边 JSON 保存股票名单、股票池日期和最近扫描状态。`signals` 预留人工关注记录，第一版不增加关注按钮。
