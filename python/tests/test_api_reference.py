"""Keep the published API page aligned with executable request contracts."""

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import unittest

import server
from runtime.auth import encode_hs256_jwt, verify_run_jwt
from runtime.protocol import AgentRunRequest
from runtime.event_display import with_display_name
from runtime.run_schemas import compile_schema, validate_output, validate_value


class ReferenceParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.examples = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == 'pre':
            self.current = []

    def handle_data(self, data):
        self.text.append(data)
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == 'pre' and self.current is not None:
            self.examples.append(''.join(self.current))
            self.current = None


@unittest.skipUnless((Path(__file__).resolve().parents[2] / 'doc/python-api.html').is_file(),
                     'API 文档仅在完整开发仓库校验，不随发布源码或镜像交付')
class APIReferenceTests(unittest.TestCase):
    def setUp(self):
        self.source = (Path(__file__).resolve().parents[2] / 'doc/python-api.html').read_text(encoding='utf-8')
        self.page = ReferenceParser()
        self.page.feed(self.source)

    def test_all_runtime_routes_are_documented(self):
        text = re.sub(r'\{[^}]+\}', '{}', '\n'.join(self.page.text))
        for route in server.app.routes:
            with self.subTest(path=route.path):
                self.assertTrue(re.sub(r'\{[^}]+\}', '{}', route.path) in text,
                                f'Undocumented route: {route.path}')

    def test_documented_run_grant_passes_runtime_verification(self):
        examples = [json.loads(example) for example in self.page.examples
                    if example.lstrip().startswith('{')]
        grants = [item for item in examples if item.get('aud') == 'ccsdk-runtime' and 'runId' in item]
        self.assertTrue(grants)
        for claims in grants:
            token = encode_hs256_jwt(claims, 'example-secret')
            verified = verify_run_jwt(token, 'example-secret', now=claims['iat'],
                                      issuer='string-ai-center-service', run_id='run_01',
                                      capability_ref='document-writing', business_session_id='session_01',
                                      message_id='message_01', tenant_id='tenant_01', user_id='user_01',
                                      consume_jti=False)
            self.assertEqual(verified['runId'], 'run_01')

    def test_full_run_request_examples_follow_current_protocol(self):
        count = 0
        for example in self.page.examples:
            if not example.lstrip().startswith('{'):
                continue
            data = json.loads(example)
            if data.get('protocol') == 'agent-run/v1':
                AgentRunRequest.from_dict(data)
                count += 1
        self.assertGreater(count, 0)

    def test_capability_response_matches_registered_catalog(self):
        examples = [json.loads(example) for example in self.page.examples
                    if example.lstrip().startswith('{')]
        catalogs = [item['capabilities'] for item in examples if 'capabilities' in item]
        self.assertEqual(catalogs, [[item.to_public_dict() for item in server.CAPABILITIES.values()]])

    def test_documented_writing_contract_accepts_the_example_get_result(self):
        examples = [json.loads(item) for item in self.page.examples if item.lstrip().startswith('{')]
        contract, = [item['config'] for item in examples if 'outputSchema' in item.get('config', {})]
        answer, = [item['run']['result'] for item in examples if 'result' in item.get('run', {})]
        validate_value(compile_schema(contract['inputSchema']), {
            'input': {'text': '请写实训简报', 'attachmentRefs': [
                {'fileId': 'agenda', 'purpose': 'input'}, {'fileId': 'attendance', 'purpose': 'reference'}]},
            'payload': {}})
        validate_output(compile_schema(contract['outputSchema']), answer)

    def test_event_examples_use_the_python_display_dictionary(self):
        events = [json.loads(example) for example in self.page.examples
                  if example.lstrip().startswith('{')]
        events = [event for event in events if event.get('protocolVersion') == 'agent-events/v1']
        self.assertTrue(events)
        for event in events:
            with self.subTest(type=event['type']):
                self.assertEqual(event, with_display_name(event))
