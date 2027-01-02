"""Add usage statistics for existing installations."""

from maica.maica_utils import DatabaseUtils, MaicaDbWarning, SqlUsageStatistics
from .base import register_migration

target_version = "1.3.007.rc1"


async def migrate():
    try:
        async with DatabaseUtils.engine_data.begin() as conn:
            await conn.run_sync(SqlUsageStatistics.__table__.create, checkfirst=True)
    except Exception as exc:
        raise MaicaDbWarning(f"Couldn't create usage_statistics table: {exc}") from exc


register_migration(target_version, migrate)
