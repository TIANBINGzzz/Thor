"""首次纳管的配置库结构。历史 revision 固定此时的 DDL，后续变更单列新 revision。"""
from alembic import op
from sqlalchemy import (Boolean, Column, ForeignKey, Index, Integer, JSON, MetaData,
                        String, Table, Text, UniqueConstraint, select)

revision = '0001_runtime_config'
down_revision = None

schema = MetaData()


def _resource(name, *columns_and_constraints, comment):
    return Table(name, schema,
                 Column('ref', String(96), primary_key=True, comment='稳定引用标识'),
                 *columns_and_constraints, comment=comment)


_resource(
    'runtime_model_connection',
    Column('name', String(160), nullable=False, comment='模型连接显示名称'),
    Column('base_url', String(1024), nullable=False, comment='模型服务基础地址'),
    Column('api_key', Text, nullable=False, comment='模型 API Key 的加密密文'),
    Column('parameters', JSON, nullable=False, comment='模型协议扩展参数（JSON 对象）'),
    Column('enabled', Boolean, nullable=False, comment='是否启用模型连接'),
    comment='SDK 模型服务连接',
)

_resource(
    'runtime_model',
    Column('name', String(160), nullable=False, comment='模型显示名称'),
    Column('connection_ref', String(96), ForeignKey('runtime_model_connection.ref'), nullable=False,
           comment='模型服务连接引用'),
    Column('model_name', String(160), nullable=False, comment='供应商模型标识；同连接内唯一'),
    Column('enabled', Boolean, nullable=False, comment='是否启用模型'),
    Column('sort_order', Integer, nullable=False, comment='模型展示顺序；数值越小越靠前'),
    Column('thinking_modes', JSON, comment='支持的思考模式；NULL 未声明，空数组不接受显式设置'),
    Column('effort_options', JSON, comment='支持的推理强度；NULL 未声明，空数组不接受显式设置'),
    UniqueConstraint('connection_ref', 'model_name'),
    comment='SDK 模型目录及支持的推理选项',
)

_resource(
    'runtime_skill',
    Column('name', String(160), nullable=False, comment='Skill 显示名称'),
    Column('description', Text, nullable=False, comment='Skill 用途及适用条件'),
    Column('content', Text, nullable=False, comment='Skill 指令正文'),
    Column('tool_refs', JSON, nullable=False, comment='Skill 依赖的工具引用列表'),
    Column('resources', JSON, nullable=False, comment='Skill 相对文件路径到文本内容的映射'),
    Column('enabled', Boolean, nullable=False, comment='是否启用 Skill'),
    comment='SDK 可复用 Skill 指令与文本资源',
)

_resource(
    'runtime_database_connection',
    Column('name', String(160), nullable=False, comment='数据源连接显示名称'),
    Column('driver', String(48), nullable=False, comment='数据库驱动：mysql+pymysql 或 sqlite'),
    Column('host', String(255), nullable=False, comment='数据库主机地址'),
    Column('port', Integer, nullable=False, comment='数据库连接端口'),
    Column('database', String(255), nullable=False, comment='数据库名称或 SQLite 文件路径'),
    Column('username', String(255), nullable=False, comment='数据库连接用户名'),
    Column('password', Text, nullable=False, comment='数据库连接密码的加密密文'),
    Column('tls_mode', String(32), nullable=False, comment='TLS 模式：verify_identity 或 disabled'),
    Column('tls_ca_file', String(1024), comment='TLS CA 文件路径；相对路径以 config 目录为基准'),
    Column('tenant_ids', JSON, nullable=False, comment='允许访问的租户范围；self 从本轮业务 Token 解析'),
    Column('query_timeout_seconds', Integer, nullable=False, comment='单次查询超时（秒）'),
    Column('query_max_rows', Integer, nullable=False, comment='单次查询返回行数上限'),
    Column('dynamic_sql_enabled', Boolean, nullable=False, comment='是否允许受控动态 SQL 查询'),
    Column('enabled', Boolean, nullable=False, comment='是否启用数据源连接'),
    comment='SDK 业务数据源连接、访问范围与查询限制',
)

_resource(
    'runtime_mcp_server',
    Column('name', String(160), nullable=False, comment='MCP 服务显示名称'),
    Column('url', String(1024), nullable=False, comment='MCP 服务端点地址'),
    Column('headers', Text, nullable=False, comment='静态请求头 JSON 的加密密文'),
    Column('config', JSON, nullable=False, comment='扩展参数和业务 Token 注入规则'),
    Column('enabled', Boolean, nullable=False, comment='是否启用 MCP 服务'),
    comment='SDK MCP 服务连接与业务凭据注入规则',
)

_resource(
    'runtime_knowledge_connection',
    Column('name', String(160), nullable=False, comment='知识库连接显示名称'),
    Column('provider', String(48), nullable=False, comment='知识库供应商适配器标识'),
    Column('base_url', String(1024), nullable=False, comment='知识库服务地址'),
    Column('tenant_id', String(96), nullable=False, comment='可使用该连接的业务租户；* 表示共享'),
    Column('credentials', Text, nullable=False, comment='供应商只读凭据的加密 JSON'),
    Column('config', JSON, nullable=False, comment='供应商连接参数 JSON'),
    Column('timeout_seconds', Integer, nullable=False, comment='单次请求超时秒数'),
    Column('max_results', Integer, nullable=False, comment='单库检索结果上限'),
    Column('enabled', Boolean, nullable=False, comment='是否启用知识库连接'),
    Index('idx_runtime_knowledge_connection_tenant_enabled', 'tenant_id', 'enabled'),
    comment='Runtime 知识库供应商连接及租户边界',
)

_resource(
    'runtime_knowledge_purpose',
    Column('name', String(160), nullable=False, comment='知识用途显示名称'),
    Column('description', Text, nullable=False, comment='知识用途说明'),
    comment='知识库用途词表',
)

_resource(
    'runtime_knowledge_library',
    Column('name', String(160), nullable=False, comment='知识库显示名称'),
    Column('connection_ref', String(96), ForeignKey('runtime_knowledge_connection.ref', ondelete='RESTRICT'), nullable=False,
           comment='所属隔离连接'),
    Column('purpose_ref', String(96), ForeignKey('runtime_knowledge_purpose.ref', ondelete='RESTRICT'), nullable=False,
           comment='知识库用途'),
    Column('external_id', String(255), nullable=False, comment='供应商侧知识库标识'),
    Column('config', JSON, nullable=False, comment='库级供应商参数 JSON'),
    Column('enabled', Boolean, nullable=False, comment='是否启用知识库'),
    UniqueConstraint('connection_ref', 'external_id'),
    Index('idx_runtime_knowledge_library_connection_purpose_enabled', 'connection_ref', 'purpose_ref', 'enabled'),
    comment='供应商知识库目录及用途映射',
)

_resource(
    'runtime_setting',
    Column('value', JSON, nullable=False, comment='按 runtime、files、images、security 分组的配置'),
    Column('secrets', Text, comment='本组秘密的加密密文'),
    comment='SDK 系统设置，每个配置组一行',
)

_resource(
    'runtime_capability',
    Column('name', String(160), nullable=False, comment='业务能力显示名称'),
    Column('description', Text, nullable=False, comment='业务能力用途说明'),
    Column('enabled', Boolean, nullable=False, comment='是否启用业务能力'),
    Column('prompt', Text, nullable=False, comment='能力主提示词正文'),
    Column('supports_attachments', Boolean, nullable=False, comment='是否支持输入附件'),
    Column('model_ref', String(96), ForeignKey('runtime_model.ref'), nullable=False, comment='执行模型目录引用'),
    Column('config', JSON, nullable=False, comment='能力执行策略、模板名单和专属参数'),
    comment='SDK 业务能力、提示词、模型及单 Run 执行预算',
)

Table(
    'runtime_capability_skill', schema,
    Column('capability_ref', String(96), ForeignKey('runtime_capability.ref', ondelete='RESTRICT'), primary_key=True,
           comment='所属业务能力引用'),
    Column('ref', String(96), ForeignKey('runtime_skill.ref', ondelete='RESTRICT'), primary_key=True,
           comment='Skill引用'),
    Column('required', Boolean, nullable=False, comment='是否必载 Skill 正文'),
    Column('sort_order', Integer, nullable=False, comment='Skill 加载顺序；数值越小越靠前'),
    comment='SDK 业务能力与Skill的关联',
)

Table(
    'runtime_capability_database', schema,
    Column('capability_ref', String(96), ForeignKey('runtime_capability.ref', ondelete='RESTRICT'), primary_key=True,
           comment='所属业务能力引用'),
    Column('ref', String(96), ForeignKey('runtime_database_connection.ref', ondelete='RESTRICT'), primary_key=True,
           comment='数据源连接引用'),
    Column('required', Boolean, nullable=False, comment='是否必需数据源；停用时拒绝执行'),
    comment='SDK 业务能力与数据源连接的关联',
)

Table(
    'runtime_capability_mcp', schema,
    Column('capability_ref', String(96), ForeignKey('runtime_capability.ref', ondelete='RESTRICT'), primary_key=True,
           comment='所属业务能力引用'),
    Column('ref', String(96), ForeignKey('runtime_mcp_server.ref', ondelete='RESTRICT'), primary_key=True,
           comment='MCP 服务引用'),
    Column('allowed_tools', JSON, nullable=False, comment='允许的 MCP 操作名列表；空数组不授权，* 表示全部'),
    comment='SDK 业务能力与MCP 服务的关联',
)


def upgrade():
    schema.create_all(op.get_bind(), checkfirst=False)


def check_unversioned_data(db, decrypt):
    """跨版本直接升级时先核对 v1 的 JSON 形状、必需路径和密文，再由新版本验收转换结果。"""
    arrays = {'thinking_modes', 'effort_options', 'tool_refs', 'tenant_ids', 'allowed_tools'}
    secret_types = {'api_key': str, 'password': str, 'headers': dict, 'credentials': dict, 'secrets': dict}
    groups = set()
    has_rows = has_conversation = False
    for table in schema.tables.values():
        fields = [col for col in table.c if isinstance(col.type, JSON) or col.name in secret_types]
        for row in db.execute(select(table.c.ref, *fields)).mappings():
            has_rows = True
            for col in fields:
                value = row[col.name]
                if value is None and col.nullable:
                    continue
                if col.name in secret_types:
                    value = decrypt(value)
                    expected = secret_types[col.name]
                else:
                    expected = list if col.name in arrays else dict
                if not isinstance(value, expected):
                    raise ValueError('baseline_field_type_invalid')
            if table.name == 'runtime_setting':
                groups.add(row['ref'])
                if row['ref'] == 'runtime' and any(not isinstance(row['value'].get(key), dict)
                                                   for key in ('timeouts', 'limits')):
                    raise ValueError('baseline_runtime_settings_invalid')
            if table.name == 'runtime_capability':
                has_conversation |= row['ref'] == 'conversation'
                runtime = row['config'].get('runtime', {})
                if not isinstance(runtime, dict) or any(type(runtime.get(key)) is not int or runtime[key] <= 0
                                                        for key in ('timeout_ms', 'tool_timeout_ms', 'max_turns')):
                    raise ValueError('baseline_capability_runtime_invalid')
    if has_rows and (not has_conversation or groups != {'runtime', 'files', 'images', 'security'}):
        raise ValueError('baseline_configuration_incomplete')


def downgrade():
    raise RuntimeError('config_schema_restore_backup_required')
