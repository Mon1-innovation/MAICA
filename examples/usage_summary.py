"""Show daily usage by model or feature across all users and sources."""

import argparse
import asyncio
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import func, select

from maica.maica_starter import check_params
from maica.maica_utils import (
    DatabaseUtils, G, SqlUsageStatistics, dispose_database_engines, get_inner_path,
    is_data_sqlite, pkg_init_database_utils, pkg_init_gvars,
)


async def print_summary(today: date, days: int) -> None:
    first = today - timedelta(days=days - 1)
    usage = SqlUsageStatistics
    keys = usage.day, usage.name, usage.metric
    stmt = (
        select(*keys, func.sum(usage.amount))
        .where(usage.day.between(first, today))
        .group_by(*keys)
        .order_by(*keys)
    )
    async with DatabaseUtils.SessionData() as dbs:
        rows = await dbs.execute(stmt)

    summary = {}
    for day, name, metric, amount in rows:
        summary.setdefault(day, {}).setdefault(name, []).append(f"{metric}={amount:,}")

    for offset in range(days):
        day = first + timedelta(days=offset)
        print(day)
        entries = summary.get(day, {})
        if not entries:
            print("  (no usage)")
        for name, metrics in entries.items():
            print(f"  {name}", *metrics, sep="  ")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-d", "--days", type=int, default=3, help="calendar days including today (default 3)")
    parser.add_argument("-e", "--envdir", help="path to the server's .env file")
    args = parser.parse_args()
    today = date.today()
    if not 1 <= args.days <= today.toordinal():
        parser.error(f"--days must be between 1 and {today.toordinal()}")
    if args.envdir and not Path(args.envdir).is_file():
        parser.error(f"Configuration file not found: {args.envdir}")

    # Load server settings without running initialization or migrations.
    check_params(envdir=args.envdir, parse_cli=False, silent=True)
    pkg_init_gvars()
    if not G.A.DB_ADDR or not G.A.DATA_DB:
        parser.error("configure MAICA_DB_ADDR and MAICA_DATA_DB in the environment or .env")
    if is_data_sqlite() and not Path(get_inner_path(G.A.DATA_DB)).is_file():
        parser.error(f"SQLite database not found: {get_inner_path(G.A.DATA_DB)}")

    pkg_init_database_utils()
    try:
        await print_summary(today, args.days)
    finally:
        await dispose_database_engines()


if __name__ == "__main__":
    asyncio.run(main())
