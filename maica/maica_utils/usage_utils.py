"""Accumulate request-local counters and merge them in one short transaction."""

import datetime
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from math import ceil

import orjson
from sqlalchemy import select
from sqlalchemy.dialects import mysql, sqlite

from .database_models import SqlUsageStatistics
from .database_utils import DatabaseUtils
from .maica_utils import MsgType, sync_messenger


type UsageCounts = Counter[tuple[datetime.date, str, str, str]]
_counts: ContextVar[UsageCounts | None] = ContextVar("usage_counts", default=None)


def record_usage(source: str, name: str, **metrics: int):
    """Charge the current request on the server day of each event."""
    counts = _counts.get()
    if counts is None:
        return

    day = datetime.date.today()
    for metric, amount in metrics.items():
        if amount > 0:
            counts[day, source, name, metric] += amount


async def track_call[T](source: str, name: str, call: Awaitable[T], success: Callable[[T], bool] = bool) -> T:
    """Count the final result of a logical operation, including empty results and exceptions."""
    succeeded = False
    try:
        result = await call
        succeeded = success(result)
        return result
    finally:
        record_usage(source, name, success=int(succeeded), failure=int(not succeeded))


def get_value(item, key, default=None):
    """Responses may contain both SDK objects and plain dictionaries."""
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def _tokens(item, *keys: str) -> int | None:
    for key in keys:
        value = get_value(item, key)
        if isinstance(value, int) and value >= 0:
            return value
    return None


def record_model_usage(conn, response, *, input_only=False, interrupted_request=None, output_bytes=0):
    """Split cached input out of input. Reasoning is a subset of output."""
    if _counts.get() is None:
        return

    model = get_value(response, "model")
    if not isinstance(model, str) or not model:
        model = conn.model_actual
    usage = get_value(response, "usage")
    inputs = _tokens(usage, "input_tokens", "prompt_tokens")
    outputs = _tokens(usage, "output_tokens", "completion_tokens")
    total = _tokens(usage, "total_tokens")
    input_details = get_value(usage, "input_tokens_details") or get_value(usage, "prompt_tokens_details")
    output_details = get_value(usage, "output_tokens_details") or get_value(usage, "completion_tokens_details")
    cached = _tokens(input_details, "cached_tokens")
    if cached is None:
        cached = _tokens(usage, "prompt_cache_hit_tokens", "cached_input_tokens", "cached_tokens") or 0
    if inputs is None and (misses := _tokens(usage, "prompt_cache_miss_tokens")) is not None:
        inputs = misses + cached

    if input_only and inputs is None:
        inputs = total
    elif total is not None:
        if inputs is None and outputs is None:
            record_usage(conn.name, model, unclassified_tokens=total)
            return
        if inputs is None:
            inputs = max(0, total - outputs)
        if outputs is None and not input_only:
            outputs = max(0, total - inputs)

    # Use the same bytes / 3 heuristic as chat session cropping only for
    # interrupted streams. Keep estimates separate from provider counts.
    estimates = {}
    if interrupted_request is not None:
        if inputs is None:
            payload = [
                interrupted_request[k] for k in ("instructions", "input", "tools", "text") if k in interrupted_request
            ]
            if payload:
                estimated = ceil(len(orjson.dumps(payload, default=str)) / 3)
                estimates["estimated_input_tokens"] = max(0, estimated - cached)
        if outputs is None:
            estimates["estimated_output_tokens"] = ceil(output_bytes / 3)

    record_usage(
        conn.name, model,
        input_tokens=max(0, (inputs or 0) - cached),
        cached_input_tokens=cached,
        output_tokens=outputs or 0,
        reasoning_tokens=_tokens(output_details, "reasoning_tokens") or 0,
        missing_usage=int(inputs is None and outputs is None),
        **estimates,
    )


async def _write_usage(user_id: int, counts: UsageCounts):
    # Take locks in a consistent order even when parallel tools finish out of order.
    rows = [
        dict(user_id=user_id, day=day, source=source, name=name, metric=metric, amount=amount)
        for (day, source, name, metric), amount in sorted(counts.items())
    ]
    async with DatabaseUtils.SessionData.begin() as dbs:
        if dbs.get_bind().dialect.name == "sqlite":
            stmt = sqlite.insert(SqlUsageStatistics).values(rows)
            stmt = stmt.on_conflict_do_update(
                set_={"amount": SqlUsageStatistics.amount + stmt.excluded.amount},
            )
        else:
            stmt = mysql.insert(SqlUsageStatistics).values(rows)
            stmt = stmt.on_duplicate_key_update(amount=SqlUsageStatistics.amount + stmt.inserted.amount)
        await dbs.execute(stmt)


@asynccontextmanager
async def usage_scope(user_id: int):
    """Share counters with child tasks, keeping SQL sessions out of model and tool calls."""
    counts = Counter()
    token = _counts.set(counts)
    try:
        yield
    finally:
        _counts.reset(token)
        if counts:
            try:
                await _write_usage(user_id, counts)
            except Exception as exc:
                sync_messenger(info=f"Failed to save usage for user {user_id}: {exc}", type=MsgType.WARN)


async def read_usage(user_id: int, day: datetime.date | None = None) -> dict[tuple[str, str, str], int]:
    """Return one user's daily counters keyed by (source, name, metric)."""
    stmt = select(SqlUsageStatistics).where(
        SqlUsageStatistics.user_id == user_id,
        SqlUsageStatistics.day == (day or datetime.date.today()),
    )
    async with DatabaseUtils.SessionData() as dbs:
        rows = await dbs.scalars(stmt)
        return {(row.source, row.name, row.metric): row.amount for row in rows}
