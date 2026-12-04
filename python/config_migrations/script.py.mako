"""${message}"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}
revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
# 本步骤删除或改名的旧表必须参与升级前备份。
retired_tables = ()


def upgrade():
    ${upgrades if upgrades else "pass"}


def downgrade():
    raise RuntimeError('config_schema_restore_backup_required')
