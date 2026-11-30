"""数据库列到 Runtime 契约的固定映射；不提供配置默认值。"""

SETTING_SECTIONS = {'runtime': 'runtime', 'files': 'fileService', 'images': 'images', 'security': 'security'}
SETTING_SECRET_KEYS = {
    'images': {'apiKey'},
    'security': {'runtimeJwtSecret', 'observationJwtSecret', 'configurationJwtSecret'},
}


class ConfigurationError(ValueError):
    """只携带字段和错误码，避免秘密进入管理错误响应。"""
    def __init__(self, resource, ref, field, code):
        self.detail = {'resource': resource, 'ref': ref, 'field': field, 'code': code}
        super().__init__(code)


class ConfigurationNotFound(KeyError):
    """区分记录不存在和配置内容缺字段。"""


def knowledge_purpose_refs(capability_ref, config):
    """能力按用途声明知识范围；禁止重复项造成 required 语义歧义。"""
    bindings = config.get('knowledgePurposes', [])
    def invalid(code):
        raise ConfigurationError('capabilities', capability_ref, 'config.knowledgePurposes', code)
    if not isinstance(bindings, list):
        invalid('array_required')
    refs = []
    for item in bindings:
        if (not isinstance(item, dict) or set(item) != {'ref', 'required'}
                or not isinstance(item['ref'], str) or not item['ref'] or type(item['required']) is not bool):
            invalid('knowledge_binding_invalid')
        if item['ref'] in refs:
            invalid('duplicate_ref')
        refs.append(item['ref'])
    return refs
