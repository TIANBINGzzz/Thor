"""Run 契约的管理事务、逐轮快照及独立 JSON 校验，不连接真实配置库。"""
import json
import sys
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from runtime.auth import encode_hs256_jwt
from runtime.config_api import router
from runtime.configuration import configuration_summary, execution_entry
from tests.deployment_fixtures import install_configuration_store


class RunSchemaManagementTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('runtime.config_store._STORE', None))
        self.store = install_configuration_store()
        self.addCleanup(self.store.engine.dispose)
        key = 'schema-management-test'
        self.store.save('settings', 'security', {'secrets': {'configurationJwtSecret': key}}, partial=True)
        now = int(time.time())
        token = encode_hs256_jwt({'sub': 'schema-admin', 'iss': 'string-ai-center-service',
                                  'aud': 'ccsdk-config', 'scope': 'configuration.manage',
                                  'iat': now, 'exp': now + 60}, key)
        app = FastAPI()
        app.include_router(router)
        self.client = self.enterContext(TestClient(app, headers={'Authorization': 'Bearer ' + token}))
        self.path = '/internal/config/v1/capabilities/document-writing'

    def test_put_patch_and_frozen_writing_contract_distinguish_null_and_absence(self):
        before = self.client.get(self.path).json()
        original = {'type': 'object', 'properties': {'old': {'type': 'string'}}}
        output = {'type': 'object', 'required': ['text', 'files'],
                  'properties': {'text': {'type': 'string'}, 'files': {'type': 'array'}}}
        before['config'].update(inputSchema=original, outputSchema=output)
        saved = self.client.put(self.path, json=before)
        self.assertEqual(saved.status_code, 200, saved.text)
        frozen = configuration_summary(execution_entry('document-writing'))
        self.assertEqual(frozen['inputSchema'], original)
        self.assertEqual(frozen['outputSchema'], output)

        replacement = {'type': 'object', 'required': ['note'],
                       'properties': {'note': {'const': None, 'default': None}}}
        edited = self.client.patch(self.path, json={'config': {'inputSchema': replacement}})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()['config']['inputSchema'], replacement)
        self.assertEqual(edited.json()['config']['outputSchema'], output)
        self.assertEqual(frozen['inputSchema'], original)

        cleared = self.client.patch(self.path, json={'config': {'outputSchema': None}})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertNotIn('outputSchema', cleared.json()['config'])
        next_snapshot = configuration_summary(execution_entry('document-writing'))
        self.assertNotIn('outputSchema', next_snapshot)
        self.assertEqual(next_snapshot['inputSchema'], replacement)
        self.assertEqual(frozen['outputSchema'], output)

        complete = cleared.json()
        del complete['config']['inputSchema']
        saved = self.client.put(self.path, json=complete)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn('inputSchema', configuration_summary(execution_entry('document-writing')))

    def test_invalid_unused_schema_rolls_back_all_capability_changes(self):
        before = self.client.get(self.path).json()
        for schema in (True, {'type': 'text'}, {'$defs': {'unused': {'$ref': '#/$defs/missing'}}},
                       {'properties': {'task': {'$ref': 'https://private.example/schema'}}}):
            with self.subTest(schema=schema):
                response = self.client.patch(self.path, json={'enabled': False, 'prompt': '不得提交',
                                                              'config': {'inputSchema': schema}})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()['detail']['field'], 'config.inputSchema')
                self.assertNotIn('private.example', response.text)
                self.assertEqual(self.client.get(self.path).json(), before)

    def test_management_rejects_rounded_schema_numbers_before_put_or_patch(self):
        before = self.client.get(self.path).json()
        for method, key, number in [('patch', 'inputSchema', '1.0000000000000001'),
                                    ('put', 'outputSchema', '1e-324')]:
            with self.subTest(method=method):
                record = self.client.get(self.path).json() if method == 'put' else {'config': {}}
                record['prompt'] = '不能保存'
                record['config'][key] = {'properties': {'count': {'const': 'RAW_NUMBER'}}}
                wire = json.dumps(record).replace('"RAW_NUMBER"', number)
                response = self.client.request(method, self.path, content=wire,
                                               headers={'Content-Type': 'application/json'})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['detail']['field'], 'config.' + key)
                self.assertEqual(response.json()['detail']['code'], 'numberPrecision')
                self.assertNotIn(number, response.text)
                self.assertEqual(self.client.get(self.path).json(), before)
        saved = self.client.patch(self.path, content='{"config":{"outputSchema":{"multipleOf":0.10}}}',
                                  headers={'Content-Type': 'application/json'})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()['config']['outputSchema'], {'multipleOf': 0.1})

    def test_decimal_precision_does_not_change_other_configuration_resources(self):
        response = self.client.patch('/internal/config/v1/mcp_servers/campus',
            content='{"config":{"parameters":{"threshold":1.0000000000000001}}}',
            headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['config']['parameters']['threshold'], 1.0)


class RunSchemaValueTests(unittest.TestCase):
    def test_decimal_tokens_must_roundtrip_without_changing_their_json_value(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, parse_output
        for schema, token in [({'type': 'integer'}, '1.0000000000000001'),
                              ({'const': 0}, '1e-324'), ({'type': 'number'}, '1e999')]:
            with self.subTest(token=token):
                with self.assertRaises(RunSchemaError) as caught:
                    parse_output(compile_schema(schema), token)
                self.assertEqual(caught.exception.rule, 'numberPrecision')
                self.assertNotIn(token, str(caught.exception))
        integer = 123456789012345678901234567890123456789
        result = parse_output(compile_schema({'const': integer}), str(integer))
        self.assertIs(type(result), int)
        self.assertEqual(result, integer)

    def test_decimal_arithmetic_is_exact_for_multipleof_bounds_enum_and_uniqueitems(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, parse_output, validate_output, validate_value
        decimal_step = compile_schema({'$defs': {'step': {'type': 'number', 'multipleOf': 0.1}},
                                       'properties': {'days': {'items': {'$ref': '#/$defs/step'}}}})
        result = parse_output(decimal_step, '{"days":[0.30,0.70,-0.3]}')
        self.assertEqual(json.dumps(result, separators=(',', ':')), '{"days":[0.3,0.7,-0.3]}')
        validate_value(decimal_step, result)
        validate_output(decimal_step, result)
        for schema, value, rule in [({'multipleOf': 0.1}, '0.31', 'multipleOf'),
                                    ({'exclusiveMaximum': 10**23}, '1e23', 'exclusiveMaximum'),
                                    ({'uniqueItems': True}, '[1e23,100000000000000000000000]', 'uniqueItems')]:
            with self.subTest(rule=rule):
                with self.assertRaises(RunSchemaError) as caught:
                    parse_output(compile_schema(schema), value)
                self.assertEqual(caught.exception.rule, rule)
        self.assertEqual(parse_output(compile_schema({'enum': [10**23]}), '1e23'), 1e23)
        validate_output(compile_schema({'$schema': 'https://json-schema.org/draft/2020-12/schema',
                                        'type': 'integer'}), 1.0)

    def test_integer_beyond_the_current_json_codec_is_rejected_without_rounding(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, parse_output, validate_output
        limit = sys.get_int_max_str_digits()
        if not 0 < limit < 32767:
            self.skipTest('当前整数转换限制不在契约的文本大小范围内')
        validator = compile_schema({'type': 'integer'})
        for verify in (lambda: parse_output(validator, '1' + '0' * limit),
                       lambda: validate_output(validator, 10 ** limit)):
            with self.assertRaises(RunSchemaError) as caught:
                verify()
            self.assertEqual(caught.exception.rule, 'numberPrecision')

    def test_writing_answer_uses_a_local_definition_dates_and_required_nullable_fields(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, parse_output, validate_value
        validator = compile_schema({
            'type': 'object', 'required': ['text', 'files', 'note'], 'additionalProperties': False,
            'properties': {'text': {'type': 'string'}, 'files': {'type': 'array',
                           'items': {'$ref': '#/$defs/file'}}, 'note': {'type': ['null', 'string']}},
            '$defs': {'file': {'type': 'object', 'required': ['name', 'date'],
                               'properties': {'name': {'type': 'string'}, 'date': {'format': 'date'}}}},
        })
        answer = {'text': '已完成初稿', 'files': [{'name': '说明.docx', 'date': '2024-02-29'}], 'note': None}
        self.assertEqual(parse_output(validator, json.dumps(answer, ensure_ascii=False)), answer)
        answer['files'][0]['date'] = 'private-date-2025-02-29'
        with self.assertRaises(RunSchemaError) as caught:
            validate_value(validator, answer)
        self.assertEqual((caught.exception.path, caught.exception.rule), ('/files/0/date', 'format'))
        self.assertNotIn('private-date', str(caught.exception))
        answer['files'][0]['date'] = '2025-02-29'
        with self.assertRaises(RunSchemaError):
            validate_value(validator, answer)
        answer.update(files=[])
        del answer['note']
        with self.assertRaises(RunSchemaError) as missing:
            validate_value(validator, answer)
        self.assertEqual((missing.exception.path, missing.exception.rule), ('/note', 'required'))
        self.assertIsNone(parse_output(compile_schema({'type': 'null'}), 'null'))

    def test_paths_escape_fixed_property_names_and_do_not_expose_dynamic_input_keys(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, validate_value
        validator = compile_schema({'properties': {'读/写~': {'type': 'object',
                                    'additionalProperties': {'enum': [None]}},
                                    'private-input-key': {'type': 'string'}}})
        with self.assertRaises(RunSchemaError) as caught:
            validate_value(validator, {'读/写~': {'private-input-key': 'private-input-value'}})
        self.assertEqual((caught.exception.path, caught.exception.rule), ('/读~1写~0', 'enum'))
        self.assertNotIn('private-input', str(caught.exception))

    def test_only_one_unambiguous_json_value_is_accepted_without_type_coercion(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, parse_output
        any_value = compile_schema({})
        for text in ('null null', '说明：{"text":"hi"}', '```json\n12\n```',
                     'NaN', 'Infinity', '1e9999', '{"text":false,"text":true}'):
            with self.subTest(text=text), self.assertRaises(RunSchemaError):
                parse_output(any_value, text)
        with self.assertRaises(RunSchemaError):
            parse_output(compile_schema({'type': 'integer'}), '"12"')
        self.assertEqual(parse_output(compile_schema({'type': 'integer'}), ' \r\n12 \n'), 12)

    def test_schemas_and_outputs_have_utf8_byte_and_nesting_limits_but_text_input_can_be_large(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, parse_output, validate_output, validate_value
        validator = compile_schema({})
        edge = 'x' * (32 * 1024 - 2)
        self.assertEqual(parse_output(validator, '"' + edge + '"'), edge)
        validate_output(validator, edge)
        validate_value(validator, {'input': {'text': '大' * 15000}, 'payload': {}})
        over = '大' * 11000
        for action in (lambda: compile_schema({'description': over}),
                       lambda: parse_output(validator, '"' + over + '"'),
                       lambda: parse_output(validator, ' ' * 32767 + '[]'),
                       lambda: validate_output(validator, over)):
            with self.assertRaises(RunSchemaError):
                action()
        value = 0
        for _ in range(16):
            value = [value]
        validate_output(validator, value)
        for action in (lambda: validate_output(validator, [value]),
                       lambda: parse_output(validator, json.dumps([value])),
                       lambda: compile_schema({'default': value})):
            with self.assertRaises(RunSchemaError):
                action()

    def test_refs_must_reach_real_local_subschemas_without_treating_business_literals_as_refs(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, validate_output
        literal = {'$ref': 'https://private.example/value'}
        schema = {'properties': {'$ref': {'const': literal}, 'kind': {'$ref': '#local'}},
                  '$defs': {'kind': {'$anchor': 'local', 'enum': ['说明']}}}
        validate_output(compile_schema(schema), {'$ref': literal, 'kind': '说明'})
        for bad in ({'$schema': 'http://json-schema.org/draft-07/schema#'},
                    {'$id': 'https://private.example/schema'},
                    {'$dynamicRef': 'https://private.example/schema'},
                    {'$ref': '#missing'},
                    {'prefixItems': [True], '$ref': '#/prefixItems/-1'},
                    {'properties': {'ok': False}, 'default': False, '$ref': '#/default'},
                    {'$ref': '#/examples/0', 'examples': [{'$ref': 'https://private.example/schema'}]}):
            with self.subTest(schema=bad):
                with self.assertRaises(RunSchemaError) as caught:
                    compile_schema(bad)
                self.assertNotIn('private.example', str(caught.exception))

    def test_recursive_tree_descends_through_data_but_refs_cannot_loop_on_the_same_instance(self):
        from runtime.run_schemas import RunSchemaError, compile_schema, validate_output
        tree = {'type': 'object', 'properties': {'nodes': {'type': 'array', 'items': {'$ref': '#'}}}}
        validate_output(compile_schema(tree), {'nodes': [{'nodes': []}]})
        for bad in ({'$ref': '#'},
                    {'$defs': {'loop': {'allOf': [{'$ref': '#/$defs/loop'}]}}},
                    {'$defs': {'a': {'$ref': '#/$defs/b'}, 'b': {'not': {'$ref': '#/$defs/a'}}}}):
            with self.subTest(schema=bad), self.assertRaises(RunSchemaError):
                compile_schema(bad)
