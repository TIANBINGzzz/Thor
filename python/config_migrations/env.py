"""复用维护入口已鉴权并取得迁移锁的连接，凭据无需写入 Alembic 配置。"""
from alembic import context

from runtime.config_schema import VERSION_TABLE

context.configure(connection=context.config.attributes['connection'], version_table=VERSION_TABLE)
with context.begin_transaction():
    context.run_migrations()
