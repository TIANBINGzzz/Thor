"""Run 输入和输出的可信契约；错误只携带可公开的字段路径和规则。"""
from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
from typing import Any
from urllib.parse import unquote

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable


RUN_SCHEMA_FIELDS = ('inputSchema', 'outputSchema')
_MAX_BYTES = 32 * 1024
_MAX_DEPTH = 16
_LOCAL_REGISTRY = Registry()  # 无远端资源获取器。
_DIALECT = 'https://json-schema.org/draft/2020-12/schema'


class RunSchemaError(ValueError):
    """path 为 JSON Pointer（空串表示根）；rule 不包含请求正文或候选值。"""
    def __init__(self, path: str, rule: str):
        self.path, self.rule = path, rule
        super().__init__(f'{path}: {rule}' if path else rule)


def parse_wire_float(token: str) -> float:
    """供 JSON parse_float 使用：只能接受经 JSON/JSONL/结果库仍表示同一十进制值的数字。"""
    try:
        value = float(token)
        if math.isfinite(value) and Decimal(repr(value)) == Decimal(token):
            return value
    except (InvalidOperation, ValueError, OverflowError):
        pass
    raise RunSchemaError('', 'numberPrecision')


def _wire_integer(token: str) -> int:
    try:
        return int(token)
    except ValueError:
        # 遵守当前解释器的十进制整数长度上限，不用浮点或修改全局限制绕过结果库。
        raise RunSchemaError('', 'numberPrecision') from None


def _exact_numbers(value):
    # Fraction 只供校验：按实际 JSON 十进制文本做取模、比较和相等判断，不受 Decimal 上下文精度限制。
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RunSchemaError('', 'json')
        number = Fraction(Decimal(repr(value)))
        return number.numerator if number.denominator == 1 else number
    if isinstance(value, dict):
        return {key: _exact_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_exact_numbers(item) for item in value]
    return value


def _check_bytes(text: str) -> None:
    if not isinstance(text, str):
        raise RunSchemaError('', 'json')
    try:
        too_large = len(text) > _MAX_BYTES or len(text.encode('utf-8')) > _MAX_BYTES
    except UnicodeEncodeError:
        raise RunSchemaError('', 'json') from None
    if too_large:
        raise RunSchemaError('', 'maxBytes')


def _check_shape(value: Any, depth: int = 0) -> None:
    if type(value) not in (dict, list):
        if value is not None and type(value) not in (str, int, float, bool):
            raise RunSchemaError('', 'json')
        if isinstance(value, float) and not math.isfinite(value):
            raise RunSchemaError('', 'json')
        return
    if depth >= _MAX_DEPTH:
        raise RunSchemaError('', 'maxDepth')
    if isinstance(value, dict) and any(type(key) is not str for key in value):
        raise RunSchemaError('', 'json')
    for item in (value.values() if isinstance(value, dict) else value):
        _check_shape(item, depth + 1)


def _check_bounded_json(value: Any) -> None:
    _check_shape(value)
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    except ValueError:
        # 已过滤非法类型、非有限数及循环嵌套，剩余的值错误是整数无法转为 JSON 文本。
        raise RunSchemaError('', 'numberPrecision') from None
    _check_bytes(text)


def _pointer(parts) -> str:
    return ''.join('/' + str(part).replace('~', '~0').replace('/', '~1') for part in parts)


def schema_children(node):
    """只枚举 Draft 子 Schema 的位置；const/default/examples 及普通属性名是业务数据。"""
    if not isinstance(node, dict):
        return
    for key in ('properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas'):
        value = node.get(key)
        if isinstance(value, dict):
            for name, child in value.items():
                yield (key, name), child
    for key in ('allOf', 'anyOf', 'oneOf', 'prefixItems'):
        value = node.get(key)
        if isinstance(value, list):
            for idx, child in enumerate(value):
                yield (key, idx), child
    for key in ('additionalProperties', 'unevaluatedProperties', 'propertyNames', 'items',
                'unevaluatedItems', 'contains', 'not', 'if', 'then', 'else', 'contentSchema'):
        if key in node:
            yield (key,), node[key]


def _check_references(schema: dict) -> None:
    locations, anchors, refs = set(), {}, []
    same_value = TopologicalSorter()
    pending = [('', schema)]
    while pending:
        path, node = pending.pop()
        locations.add(path)
        if isinstance(node, bool):
            continue
        if node.get('$schema', _DIALECT) not in (_DIALECT, _DIALECT + '#'):
            raise RunSchemaError('', 'schemaDialect')
        if '$id' in node:
            raise RunSchemaError('', 'localRef')
        for key in ('$anchor', '$dynamicAnchor'):
            if key in node and anchors.setdefault(node[key], path) != path:
                raise RunSchemaError('', 'localRef')
        refs.extend((path, node[key]) for key in ('$ref', '$dynamicRef') if key in node)
        for parts, child in schema_children(node):
            child_path = path + _pointer(parts)
            pending.append((child_path, child))
            # 同值递归会让校验永不收敛；properties、items 等对子值的递归则合法。
            if parts[0] in ('allOf', 'anyOf', 'oneOf', 'dependentSchemas', 'not', 'if', 'then', 'else'):
                same_value.add(path, child_path)
    for path, ref in refs:
        if not ref.startswith('#'):
            raise RunSchemaError('', 'localRef')
        try:
            target = unquote(ref[1:], errors='strict') if ref == '#' or ref.startswith('#/') else anchors.get(ref[1:])
        except UnicodeDecodeError:
            raise RunSchemaError('', 'localRef') from None
        if target not in locations:
            raise RunSchemaError('', 'localRef')
        same_value.add(path, target)
    try:
        same_value.prepare()
    except CycleError:
        raise RunSchemaError('', 'localRefCycle') from None


def compile_schema(schema: dict) -> Draft202012Validator:
    """管理端只接受对象；在任何样例执行前解析全部引用，不允许切换基准或外部方言。"""
    if not isinstance(schema, dict):
        raise RunSchemaError('', 'schemaObject')
    _check_bounded_json(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise RunSchemaError('', 'schema') from None
    _check_references(schema)
    return Draft202012Validator(_exact_numbers(schema), registry=_LOCAL_REGISTRY,
                                format_checker=Draft202012Validator.FORMAT_CHECKER)


def _error_path(error) -> str:
    # 对齐库给出的 Schema 和实例路径；动态 map 键即便恰巧等于其他静态字段也不公开。
    actual, steps = iter(error.absolute_path), iter(error.absolute_schema_path)
    path = []
    for step in steps:
        if step in ('patternProperties', 'additionalProperties', 'unevaluatedProperties'):
            break
        if step in ('allOf', 'oneOf', 'anyOf', 'dependentSchemas'):
            next(steps, None)
        if step == 'properties':
            field = next(steps, None)
            if field is None or next(actual, None) != field:
                break
            path.append(field)
        elif step in ('items', 'prefixItems', 'contains', 'unevaluatedItems'):
            if step == 'prefixItems':
                next(steps, None)
            idx = next(actual, None)
            if type(idx) is not int:
                break
            path.append(idx)
    if len(path) == len(error.absolute_path) and error.validator == 'required':
        path.append(next(key for key in error.validator_value if key not in error.instance))
    return _pointer(path)


def validate_value(validator: Draft202012Validator, value: Any) -> None:
    """输入已经过协议归一化，保留各输入字段自己的容量限制。"""
    try:
        error = next(validator.iter_errors(_exact_numbers(value)), None)
    except (RecursionError, Unresolvable):
        raise RunSchemaError('', 'schema') from None
    if error is not None:
        raise RunSchemaError(_error_path(error), error.validator or 'falseSchema')


def validate_output(validator: Draft202012Validator, value: Any) -> None:
    """候选与终态提交共用结果容量、嵌套层数及类型约束，不进行类型转换。"""
    _check_bounded_json(value)
    validate_value(validator, value)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate')
        result[key] = value
    return result


def parse_output(validator: Draft202012Validator, text: str) -> Any:
    """只解析一份完整 JSON，不提取 Markdown 代码块；null 是有效候选。"""
    _check_bytes(text)
    try:
        value = json.loads(text, object_pairs_hook=_unique_object, parse_int=_wire_integer, parse_float=parse_wire_float)
    except RunSchemaError:
        raise
    except (ValueError, RecursionError):
        raise RunSchemaError('', 'json') from None
    validate_output(validator, value)
    return value
