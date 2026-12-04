"""部署命令仅在空配置库内创建一个可执行的普通会话。"""
from runtime.config_fields import SETTING_SECRET_KEYS
from runtime.config_store import TABLES
from runtime.configuration import validate_stored_configuration


def initialize_configuration(store, seed):
    """整笔写入并用正式校验器验收。已初始化的库只校验，保留客户修改。"""
    with store.engine.begin() as connection:
        rows = store._load(connection)
        if any(rows.values()):
            validate_stored_configuration(rows)
            return
        if seed is None:
            raise ValueError('initial_config_required')
        if not isinstance(seed, dict) or set(seed) != {'model', 'security'}:
            raise ValueError('initial_config_fields_invalid')
        model, security = seed['model'], seed['security']
        if not isinstance(model, dict) or set(model) != {'name', 'baseUrl', 'apiKey'}:
            raise ValueError('initial_model_fields_invalid')
        keys = SETTING_SECRET_KEYS['security']
        required = {'runtimeJwtSecret', 'configurationJwtSecret'}
        if (not isinstance(security, dict) or not required <= security.keys()
                or security.keys() - keys - {'runtimeJwtIssuer', 'runtimeJwtAudience'}
                or any(k in security and (not isinstance(security[k], str) or not security[k].strip())
                       for k in keys)):
            raise ValueError('initial_security_fields_invalid')

        connection.execute(TABLES['model_connections'].insert().values(
            ref='primary', name='客户模型服务', base_url=model['baseUrl'], api_key=store._encrypt(model['apiKey']),
            parameters={}, enabled=True))
        connection.execute(TABLES['models'].insert().values(
            ref='default', name=model['name'], model_name=model['name'], connection_ref='primary', enabled=True,
            sort_order=0, thinking_modes=None, effort_options=None))
        connection.execute(TABLES['capabilities'].insert().values(
            ref='conversation', name='普通会话', description='日常问答', enabled=True, supports_attachments=False,
            prompt='根据用户的问题作答。', model_ref='default',
            config={'runtime': {'timeout_ms': 3600000, 'tool_timeout_ms': 30000, 'max_turns': 200}}))
        runtime = {
            'timeouts': {'client-queue-ms': 180000, 'client-idle-ms': 300000, 'worker-start-ms': 60000,
                         'worker-send-ms': 5000, 'worker-close-ms': 20000, 'worker-control-ms': 5000,
                         'document-render-ms': 180000, 'document-start-ms': 30000, 'image-ms': 600000,
                         'web-search-ms': 90000},
            'limits': {'sdk-buffer-bytes': 16777216, 'http-body-bytes': 2097152, 'prompt-bytes': 32768,
                       'pending-runs': 32},
            'sse-heartbeat-ms': 15000,
            'worker-pool': {'max-idle': 0, 'max-starting': 2, 'min-available-memory-mib': 1024},
            'observability': {'enabled': False, 'storage': '.scribe-runs/observation.sqlite',
                              'max-records': 20000, 'retention-seconds': 86400, 'queue-size': 2048},
        }
        connection.execute(TABLES['settings'].insert(), [
            {'ref': 'runtime', 'value': runtime, 'secrets': None},
            {'ref': 'files', 'value': {}, 'secrets': None},
            {'ref': 'images', 'value': {'enabled': False}, 'secrets': None},
            {'ref': 'security', 'value': {k: v for k, v in security.items() if k not in keys},
             'secrets': store._encrypt({k: security[k] for k in keys if k in security})},
        ])
        validate_stored_configuration(store._load(connection))
