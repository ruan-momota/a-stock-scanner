"""命令行入口，运行前关闭页面及其他扫描进程。"""

import argparse
import logging
from datetime import datetime

from src import backtest, config, data_source, database, scanner

logger = logging.getLogger(__name__)


def main(argv=None):
    parser = argparse.ArgumentParser(description="A 股低位放量扫描工具")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="下载最近250个交易日前复权日线")
    init.add_argument(
        "--source",
        choices=list(data_source.HISTORY_SOURCES),
        help="初始化历史数据源（tencent / sina / eastmoney）；已有数据库默认沿用原来源",
    )
    init.add_argument(
        "--replace-source",
        action="store_true",
        help="允许切换历史数据源并清空旧日线重拉，避免混合前复权口径",
    )
    commands.add_parser("update", help="使用新浪全市场快照追加最新日线")
    commands.add_parser("pool", help="生成最近收盘日低位股票池")
    commands.add_parser("scan", help="执行一次盘中扫描")
    test = commands.add_parser("backtest", help="日线信号与后续收益统计")
    test.add_argument("--clv-min", type=float, choices=[0.6, 0.8])
    test.add_argument("--turnover-min", type=float)
    test.add_argument("--position-max", type=float, default=config.BOTTOM_POSITION_MAX)
    args = parser.parse_args(argv)
    if args.command == "backtest" and (
        not 0 < args.position_max <= 1
        or (args.turnover_min is not None and args.turnover_min < 0)
    ):
        parser.error("价格位置必须在 (0, 1]，换手率必须非负")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        with database.connect() as connection:
            if args.command in ("init", "update"):
                day = scanner.last_completed_day(datetime.now(config.TIMEZONE))
                result = data_source.update_history(
                    connection,
                    day,
                    initialize=args.command == "init",
                    source=args.source if args.command == "init" else None,
                    replace_source=bool(args.command == "init" and args.replace_source),
                )
                return 1 if result["failed"] else 0
            if args.command == "pool":
                print(scanner.build_pool(connection).to_string(index=False))
            elif args.command == "scan":
                metadata, rows = scanner.scan_once(connection)
                print(metadata)
                print(rows.to_string(index=False))
            elif args.command == "backtest":
                summary, excursions, output = backtest.run_and_export(
                    connection,
                    clv_min=args.clv_min,
                    turnover_min=args.turnover_min,
                    position_max=args.position_max,
                )
                print(summary.to_string(index=False))
                print(excursions)
                print(
                    f"结果保存至 {output}；0.05 表示 5%。日线近似验证不等同盘中效果。"
                )
    except KeyboardInterrupt:
        logger.info("已停止扫描")
    except Exception:
        logger.exception("执行失败")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
