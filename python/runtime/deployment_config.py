"""部署配置统一取值和引用注入；业务代码不负责连接配置中心。"""

import copy
import re
from urllib.parse import urlsplit

from contextvars import ContextVar
from contextlib import contextmanager

_CURRENT = ContextVar("run_configuration", default=None)
from runtime.application_config import is_placeholder

_PATH = re.compile(r'[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*')
_DEPLOYMENT = None
_WORKER = False
WORKER_CONFIGURATION_ENV = 'CCSDK_WORKER_CONFIG_SECRET'


def application_document():
    """运行配置只来自已校验的 数据库配置，初始化前不读取本地补值。"""
    if _DEPLOYMENT is None:
        raise ValueError('deployment_config_not_initialized')
    return copy.deepcopy(_CURRENT.get() or _DEPLOYMENT)


def deployment_section(name, default=None):
    """仅返回所需客户节点的副本；未初始化不读取旧环境或数据库文件。"""
    return copy.deepcopy((_CURRENT.get() or _DEPLOYMENT or {}).get(name, default))


@contextmanager
def configuration_scope(document):
    """同一 Run 的异步任务和线程使用独立配置，退出后不污染其他请求。"""
    token = _CURRENT.set(document if document is not None else _CURRENT.get())
    try:
        yield
    finally:
        _CURRENT.reset(token)


def _text(section, field, *, secret=False):
    value = section.get(field)
    if not isinstance(value, str) or not value.strip() or (not secret and value != value.strip()):
        raise ValueError('deployment_config_invalid')
    return value


def _endpoint(section, field, *, allow_http=False):
    value = _text(section, field)
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ({'http', 'https'} if allow_http else {'https'})
                or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.port == 0 or any(c.isspace() for c in value)):
            raise ValueError()
    except ValueError:
        raise ValueError('deployment_config_invalid') from None


def validate_database_access(access):
    """来源范围必须显式登记；self 是业务 Token 租户的占位符。"""
    tenants = access.get('tenantIds') if isinstance(access, dict) else None
    if (not isinstance(access, dict) or set(access) - {'tenantIds', 'testTenantId'}
            or not isinstance(tenants, list) or not tenants
            or any(not isinstance(t, str) or not t or t != t.strip()
                   or t in {'*', 'default'} for t in tenants)
            or len(tenants) != len(set(tenants))):
        raise ValueError('deployment_config_invalid')
    fixed = access.get('testTenantId')
    if fixed is not None and (fixed == 'self' or fixed not in tenants):
        raise ValueError('test_tenant_id_invalid')


def _validated(document, *, worker=False):
    """校验启动必需项和可选秘密，错误不包含配置值。"""
    try:
        if not isinstance(document, dict):
            raise ValueError()
        document = copy.deepcopy(document)
        images = document.get('images')
        if isinstance(images, dict) and 'enabled' in images:
            if type(images['enabled']) is not bool:
                raise ValueError()
            if not images['enabled']:
                del document['images']
        def check_placeholders(value):
            if isinstance(value, dict):
                for item in value.values():
                    check_placeholders(item)
            elif isinstance(value, list):
                for item in value:
                    check_placeholders(item)
            elif is_placeholder(value):
                raise ValueError()
        check_placeholders(document)
        _endpoint(document['model'], 'baseUrl')
        _text(document['model'], 'apiKey', secret=True)
        if not worker:
            security = document['security']
            secret = _text(security, 'runtimeJwtSecret', secret=True)
            for field in ('runtimeJwtIssuer', 'runtimeJwtAudience'):
                if field in security:
                    _text(security, field)
            selected = [secret]
            if security.get('observationJwtSecret'):
                selected.append(_text(security, 'observationJwtSecret', secret=True))
            if len(selected) != len(set(selected)):
                raise ValueError()
        if 'images' in document:
            _endpoint(document['images'], 'baseUrl')
            _text(document['images'], 'apiKey', secret=True)
            _text(document['images'], 'model')
        if 'operationConnection' in document:
            _endpoint(document['operationConnection'], 'baseUrl')
            _text(document['operationConnection'], 'apiKey', secret=True)
        knowledge = document.get('knowledge')
        if knowledge is not None:
            from knowledge.providers import PROVIDERS

            if not isinstance(knowledge, dict) or set(knowledge) != {'purposes', 'connections', 'libraries'}:
                raise ValueError()
            purposes = knowledge['purposes']
            connections = knowledge['connections']
            libraries = knowledge['libraries']
            if not isinstance(purposes, list) or not isinstance(connections, dict) or not isinstance(libraries, list):
                raise ValueError()
            purpose_refs = set()
            for purpose in purposes:
                if not isinstance(purpose, dict) or set(purpose) != {'ref', 'name', 'description'}:
                    raise ValueError()
                ref = purpose['ref']
                if not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,95}', ref) or ref in purpose_refs:
                    raise ValueError()
                purpose_refs.add(ref)
                _text(purpose, 'name')
                _text(purpose, 'description')
            for ref, connection in connections.items():
                if (not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,95}', ref)
                        or not isinstance(connection, dict)
                        or set(connection) != {'provider', 'baseUrl', 'credentials', 'config', 'timeoutSeconds', 'maxResults'}
                        or connection['provider'] not in PROVIDERS):
                    raise ValueError()
                _endpoint(connection, 'baseUrl', allow_http=True)
                PROVIDERS[connection['provider']].validate(connection, None)
                for field, maximum in (('timeoutSeconds', 120), ('maxResults', 100)):
                    if type(connection[field]) is not int or not 1 <= connection[field] <= maximum:
                        raise ValueError()
            library_refs = set()
            for library in libraries:
                if (not isinstance(library, dict)
                        or set(library) != {'ref', 'purposeRef', 'name', 'connectionRef', 'externalId', 'config'}
                        or library['purposeRef'] not in purpose_refs
                        or library['connectionRef'] not in connections
                        or not isinstance(library['externalId'], str) or not library['externalId']
                        or not isinstance(library['config'], dict) or set(library['config']) - {'tag_ids'}):
                    raise ValueError()
                if (not isinstance(library['ref'], str)
                        or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,95}', library['ref'])
                        or library['ref'] in library_refs):
                    raise ValueError()
                if 'tag_ids' in library['config'] and (not isinstance(library['config']['tag_ids'], list)
                        or any(not isinstance(tag, str) or not tag for tag in library['config']['tag_ids'])):
                    raise ValueError()
                _text(library, 'name')
                connection = connections[library['connectionRef']]
                PROVIDERS[connection['provider']].validate(connection, library)
                library_refs.add(library['ref'])
        if not worker and 'fileService' in document:
            from runtime.file_service import validate_file_service_config
            validate_file_service_config(document['fileService'])
        databases = document.get('databases', {})
        if not isinstance(databases, dict):
            raise ValueError()
        for ref, entry in databases.items():
            if (not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,95}', ref)
                    or not isinstance(entry, dict) or set(entry) - {'connection', 'access', 'query'}):
                raise ValueError()
            validate_database_access(entry.get('access'))
            connection = entry['connection']
            allowed = {'driver', 'host', 'port', 'database', 'username', 'password', 'tls'}
            if not isinstance(connection, dict) or set(connection) - allowed:
                raise ValueError()
            if connection.get('driver') not in {'mysql+pymysql', 'sqlite'}:
                raise ValueError()
            _text(connection, 'database')
            if connection['driver'] == 'mysql+pymysql':
                for field in ('host', 'username', 'password'):
                    _text(connection, field, secret=field == 'password')
                port = connection.get('port', 3306)
                if type(port) is not int or not 1 <= port <= 65535:
                    raise ValueError()
                tls = connection.get('tls', {})
                if not isinstance(tls, dict) or set(tls) - {'mode', 'ca_file', 'verify_identity'}:
                    raise ValueError()
                mode = tls.get('mode', 'verify_identity')
                if mode not in {'verify_identity', 'disabled'}:
                    raise ValueError()
                if mode == 'verify_identity':
                    _text(tls, 'ca_file')
                    if tls.get('verify_identity') is not True:
                        raise ValueError()
            query = entry.get('query', {})
            if not isinstance(query, dict) or set(query) - {'timeout_seconds', 'max_rows', 'dynamic_sql_enabled'}:
                raise ValueError()
            for field, maximum in (('timeout_seconds', 120), ('max_rows', 100000)):
                if field in query and (type(query[field]) is not int or not 1 <= query[field] <= maximum):
                    raise ValueError()
            if 'dynamic_sql_enabled' in query and type(query['dynamic_sql_enabled']) is not bool:
                raise ValueError()
        return document
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('deployment_config_invalid') from None


def initialize_deployment(*, document=None):
    """启动时读取 MySQL，校验完成后才原子发布；故障不回退旧秘密或地址。"""
    global _DEPLOYMENT, _WORKER
    if document is None:
        from runtime.configuration import read_configuration, deployment_document
        document = deployment_document(read_configuration('conversation', include_security=True), allow_disabled=True)
    document = _validated(document)
    settings = _runtime_configuration(document)
    _DEPLOYMENT, _WORKER = document, False
    from runtime import runtime_settings
    runtime_settings._SETTINGS = settings
    return copy.deepcopy(document)


def _runtime_configuration(document):
    """父进程和 Worker 共用完整预算校验，不合并宿主 YAML。"""
    runtime = document.get('runtime')
    if not isinstance(runtime, dict) or set(runtime) - {'timeouts', 'limits', 'sse-heartbeat-ms',
                                                      'models', 'worker-pool', 'observability'}:
        raise ValueError('deployment_config_invalid')
    observation = runtime.get('observability', {})
    if (not isinstance(observation, dict) or set(observation) - {'enabled', 'max-records',
            'retention-seconds', 'queue-size'} or type(observation.get('enabled')) is not bool
            or any(type(observation.get(field)) is not int or observation[field] <= 0
                   for field in ('max-records', 'retention-seconds', 'queue-size'))):
        raise ValueError('deployment_config_invalid')
    from runtime import runtime_settings
    settings = runtime_settings.load_runtime_settings(document=document)
    runtime_settings.load_model_settings(document=document)
    runtime_settings.load_worker_pool_settings(document=document)
    return settings


def worker_configuration():
    """本轮最小私有配置；不传配置库连接、根密钥或控制面密钥。"""
    document = _CURRENT.get() or _DEPLOYMENT
    if document is None:
        return None
    return {key:copy.deepcopy(document[key]) for key in
            ('runtime','model','images','databases','_mcp_catalog','knowledge','operationConnection') if key in document}


def install_worker_configuration(document):
    """Worker 导入 SDK 前安装父进程快照，后续由每轮命令刷新，不连接配置库。"""
    global _DEPLOYMENT, _WORKER
    if not isinstance(document, dict) or set(document) - {'runtime', 'model', 'images', 'databases', '_mcp_catalog', 'knowledge', 'operationConnection'}:
        raise ValueError('worker_config_invalid')
    document = _validated(document, worker=True)
    settings = _runtime_configuration(document)
    _DEPLOYMENT = document
    _WORKER = True
    from runtime import runtime_settings
    runtime_settings._SETTINGS = settings


class ConfigReferenceError(ValueError):
    def __init__(self, code):
        """保存配置引用错误码，避免暴露配置内容。"""
        self.code = code
        super().__init__(code)


class ConfigSnapshot:
    """按需解析本轮配置；Worker 只使用父进程传入的引用值。"""

    def __init__(self, *, values=None):
        self._offline = values is not None
        self._values = copy.deepcopy(values) if values is not None else {}
        self._document = copy.deepcopy(_CURRENT.get() or _DEPLOYMENT)

    def get(self, path):
        """按点分路径取值并返回副本；只记录实际使用项，不导出整份远端配置。"""
        if not isinstance(path, str) or not _PATH.fullmatch(path):
            raise ConfigReferenceError('config_reference_invalid')
        if path not in self._values:
            if self._offline:
                raise ConfigReferenceError('config_reference_missing')
            if self._document is None:
                raise ConfigReferenceError('config_reference_missing')
            value = self._document
            for key in path.split('.'):
                if not isinstance(value, dict) or key not in value:
                    raise ConfigReferenceError('config_reference_missing')
                value = value[key]
            if value is None:
                raise ConfigReferenceError('config_reference_missing')
            self._values[path] = copy.deepcopy(value)
        if self._values[path] is None:
            raise ConfigReferenceError('config_reference_missing')
        return copy.deepcopy(self._values[path])

    def resolve(self, asset):
        """仅解析可信资产里的完整 ${path} 值；保留原类型，不求值或递归展开远端内容。"""
        if isinstance(asset, dict):
            return {key: self.resolve(value) for key, value in asset.items()}
        if isinstance(asset, list):
            return [self.resolve(value) for value in asset]
        if isinstance(asset, str) and '${' in asset:
            if not asset.startswith('${') or not asset.endswith('}'):
                raise ConfigReferenceError('config_reference_invalid')
            return self.get(asset[2:-1])
        return copy.deepcopy(asset)

    def export(self):
        """导出已选配置项的独立副本，不包含整份远端配置。"""
        return copy.deepcopy(self._values)
