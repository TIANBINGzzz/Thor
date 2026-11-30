"""第三方配置管理：校验后保存即生效，执行 JWT 不授予管理权限。"""
import asyncio
import json
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from runtime.auth import JWTError, _verify_signed_claims
from runtime.config_store import TABLES, config_store
from runtime.configuration import setting_value, validate_configuration
from runtime.config_fields import ConfigurationError, ConfigurationNotFound
from runtime.run_schemas import RUN_SCHEMA_FIELDS, RunSchemaError, parse_wire_float

router = APIRouter(prefix='/internal/config/v1')

async def authorize(request):
    if request.headers.get('origin'): raise HTTPException(403, 'configuration_origin_forbidden')
    try:
        row = await asyncio.to_thread(config_store().get, 'settings', 'security', public=False)
    except (RuntimeError, ConfigurationNotFound, SQLAlchemyError):
        raise HTTPException(503, 'configuration_unavailable') from None
    security = setting_value(row)
    secret = security.get('configurationJwtSecret')
    if not secret or secret in (security.get('runtimeJwtSecret'), security.get('observationJwtSecret')):
        raise HTTPException(503, 'configuration_auth_not_configured')
    authorization = request.headers.get('authorization', '')
    try:
        if not authorization.startswith('Bearer '): raise JWTError('missing_token')
        claims = _verify_signed_claims(authorization[7:], secret, audience='ccsdk-config',
            issuer=security.get('runtimeJwtIssuer', 'string-ai-center-service'),
            expected_scope='configuration.manage', required_claims=('sub',))
        if claims['exp'] - claims['iat'] > 300: raise JWTError('token_too_long')
        return claims
    except JWTError:
        raise HTTPException(401, 'configuration_auth_failed') from None

def resource_table(resource):
    if resource not in TABLES: raise HTTPException(404, 'configuration_resource_not_found')


class _WireNumber(str):
    """仅用于区分原始 JSON 的小数 token 和业务字符串。"""


def _check_schema_numbers(body, config, ref):
    # 仅复查这两个契约中的原始小数；其他业务配置继续使用原先的 JSON 解析语义。
    if not isinstance(config, dict) or not any(isinstance(config.get(key), dict) for key in RUN_SCHEMA_FIELDS):
        return
    raw_config = json.loads(body, parse_float=_WireNumber)['config']
    for key in RUN_SCHEMA_FIELDS:
        pending = [raw_config.get(key)]
        while pending:
            node = pending.pop()
            if isinstance(node, _WireNumber):
                try:
                    parse_wire_float(node)
                except RunSchemaError as error:
                    raise ConfigurationError('capabilities', ref, 'config.' + key, error.rule) from None
            elif isinstance(node, (list, dict)):
                pending.extend(node.values() if isinstance(node, dict) else node)


@router.get('/options')
async def options(request: Request):
    await authorize(request)
    def read():
        from runtime.tool_catalog import TOOL_CATALOG

        store = config_store()
        connections = {item['ref'] for item in store.list('model_connections', enabled=True)}
        result = {'models': [item for item in store.list('models', enabled=True) if item['connection_ref'] in connections]}
        declarations = TOOL_CATALOG.resolve_many(sorted(TOOL_CATALOG.refs))
        internal_services = {item.ref for item in declarations if item.implementation == 'capability-pack'}
        for resource in ('skills', 'mcp_servers', 'database_connections', 'knowledge_connections',
                         'knowledge_purposes', 'knowledge_libraries'):
            result[resource] = [{'ref':item['ref'], 'name':item['name']} for item in store.list(resource, enabled=True)
                                if resource != 'mcp_servers' or item['ref'] not in internal_services]
        result['tools'] = [{'ref':item.ref, 'name':item.ref, 'description':item.description}
                           for item in declarations
                           if item.transport != 'http' and item.implementation != 'capability-pack']
        return result
    return await asyncio.to_thread(read)

@router.get('/{resource}')
async def list_records(resource: str, request: Request, enabled: bool | None = None, connection_ref: str | None = None):
    await authorize(request)
    resource_table(resource)
    return await asyncio.to_thread(config_store().list, resource, enabled=enabled, connection_ref=connection_ref)

@router.get('/{resource}/{ref}')
async def get_record(resource: str, ref: str, request: Request):
    await authorize(request)
    resource_table(resource)
    try:
        return await asyncio.to_thread(config_store().get, resource, ref)
    except ConfigurationNotFound:
        raise HTTPException(404, 'configuration_not_found') from None

@router.put('/{resource}/{ref}')
@router.patch('/{resource}/{ref}')
async def save_record(resource: str, ref: str, request: Request):
    await authorize(request)
    resource_table(resource)
    body = await request.body()
    if len(body) > 2 * 1024 * 1024: raise HTTPException(413, 'configuration_too_large')
    try:
        value = json.loads(body)
        if resource == 'capabilities' and isinstance(value, dict):
            _check_schema_numbers(body, value.get('config'), ref)
        return await asyncio.to_thread(config_store().save, resource, ref, value, validate=validate_configuration,
                                       partial=request.method == 'PATCH')
    except ConfigurationError as error:
        raise HTTPException(400, error.detail) from None
    except ConfigurationNotFound:
        raise HTTPException(404, 'configuration_not_found') from None
    except (ValueError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
        raise HTTPException(400, 'configuration_invalid') from None

@router.delete('/{resource}/{ref}')
async def delete_record(resource: str, ref: str, request: Request):
    await authorize(request)
    resource_table(resource)
    if resource == 'settings' or resource == 'capabilities' and ref == 'conversation':
        raise HTTPException(400, 'configuration_required')
    try:
        await asyncio.to_thread(config_store().delete, resource, ref)
    except (ValueError, SQLAlchemyError):
        raise HTTPException(409, 'configuration_in_use') from None
    return {'deleted':True}
