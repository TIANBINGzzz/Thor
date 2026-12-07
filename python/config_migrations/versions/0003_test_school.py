"""给数据源增加可清空的固定测试学校，现有连接默认关闭。"""
from alembic import op
import sqlalchemy as sa

revision = '0003_test_school'
down_revision = '0002_media_observation'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('runtime_database_connection', sa.Column(
        'test_tenant_id', sa.String(255), nullable=True, comment='固定取数的已授权测试学校；NULL 表示关闭'))


def downgrade():
    raise RuntimeError('config_schema_restore_backup_required')
