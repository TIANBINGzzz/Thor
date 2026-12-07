"""为已登记的双高报告能力添加简报模板，保留各环境其余配置。"""
from alembic import op
import sqlalchemy as sa

revision = '0004_doublehigh_brief'
down_revision = '0003_test_school'
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    capabilities = sa.table('runtime_capability', sa.column('ref', sa.String), sa.column('config', sa.JSON))
    selected = capabilities.c.ref == 'doublehigh-report'
    config = db.scalar(sa.select(capabilities.c.config).where(selected))
    if config is not None and 'doublehigh-brief' not in config.get('templates', []):
        templates = [*config.get('templates', []), 'doublehigh-brief']
        db.execute(capabilities.update().where(selected).values(config={**config, 'templates': templates}))


def downgrade():
    raise RuntimeError('config_schema_restore_backup_required')
