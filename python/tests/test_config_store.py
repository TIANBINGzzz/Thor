"""远程配置保存、加密与每次读取的行为；离线使用同一 SQLAlchemy 查询。"""
import unittest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from tests.deployment_fixtures import configuration_rows

class ConfigStoreTests(unittest.TestCase):
    def setUp(self):
        from runtime.config_store import ConfigStore, metadata
        self.engine = create_engine('sqlite://')
        metadata.create_all(self.engine)
        self.store = ConfigStore(self.engine, Fernet.generate_key().decode())
        self.store.save('model_connections', 'primary', {
            'name': '模型服务', 'base_url': 'https://model.test',
            'api_key': 'private-model-key', 'parameters': {}, 'enabled': True})
        rows = configuration_rows()
        model = next(iter(rows['models'].values()))
        model['connection_ref'] = 'primary'
        self.store.save('models', model['ref'], model)
        capability = rows['capabilities']['conversation']
        capability['prompt'] = '旧规则'
        capability['config']['toolRefs'] = []
        self.store.save('capabilities', 'conversation', capability)

    def test_configuration_tables_use_runtime_prefix(self):
        from runtime.config_store import TABLES, RELATIONS
        names = [table.name for table in (*TABLES.values(), *RELATIONS.values())]
        self.assertTrue(all(name.startswith('runtime_') for name in names), names)
        self.assertIn('runtime_knowledge_connection', names)
        self.assertIn('runtime_knowledge_purpose', names)
        self.assertIn('runtime_knowledge_library', names)
        self.assertNotIn('runtime_capability_knowledge', names)

    def test_new_read_sees_saved_prompt_and_previous_read_is_unchanged(self):
        before = self.store.load()
        item = self.store.get('capabilities', 'conversation')
        item['prompt'] = '新规则'
        self.store.save('capabilities', 'conversation', item)
        after = self.store.load()
        self.assertEqual(before['capabilities']['conversation']['prompt'], '旧规则')
        self.assertEqual(after['capabilities']['conversation']['prompt'], '新规则')

    def test_secrets_are_encrypted_at_rest_and_not_returned_by_management(self):
        from runtime.config_store import TABLES
        with self.engine.connect() as connection:
            stored = connection.execute(select(TABLES['model_connections'])).mappings().one()
        self.assertNotIn('private-model-key', str(dict(stored)))
        self.assertIsNone(self.store.get('model_connections', 'primary')['api_key'])
        self.assertEqual(self.store.load()['model_connections']['primary']['api_key'], 'private-model-key')
        item=self.store.get('model_connections','primary')
        item['name']='改名'
        self.store.save('model_connections','primary',item)
        self.assertEqual(self.store.load()['model_connections']['primary']['api_key'],'private-model-key')

    def test_missing_relation_rolls_back_entire_change(self):
        item = self.store.get('capabilities', 'conversation')
        item.update(prompt='不应保存', skills=[{'ref':'missing','required':True,'sort_order':0}])
        with self.assertRaises(ValueError):
            self.store.save('capabilities', 'conversation', item)
        self.assertEqual(self.store.get('capabilities', 'conversation')['prompt'], '旧规则')

    def test_referenced_connection_cannot_be_deleted(self):
        with self.assertRaises(ValueError):
            self.store.delete('model_connections', 'primary')

    def test_video_provider_connection_is_scoped_and_cannot_be_removed_while_in_use(self):
        from runtime.config_fields import ConfigurationError, ConfigurationNotFound
        ref, provider = 'video-generation', 'yyapi-video'
        cap = self.store.get('capabilities', 'conversation')
        cap.update(ref=ref, supports_attachments=False)
        cap['config'].update(operationRefs=['generate_video'], params={'model': 'video', 'max_bytes': 4096})
        with self.assertRaisesRegex(ConfigurationError, 'config_reference_missing'):
            self.store.save('capabilities', ref, cap)
        with self.assertRaises(ConfigurationNotFound):
            self.store.get('capabilities', ref)

        self.store.save('model_connections', provider, {
            'name': '视频', 'base_url': 'https://video.test/v1', 'api_key': 'test-video',
            'parameters': {}, 'enabled': True})
        self.store.save('capabilities', ref, cap)
        self.assertEqual(set(self.store.load(ref)['model_connections']), {'primary', provider})
        self.assertEqual(set(self.store.load('conversation')['model_connections']), {'primary'})
        with self.assertRaisesRegex(ValueError, 'config_in_use'):
            self.store.delete('model_connections', provider)
        self.store.save('model_connections', 'custom-video', {
            'name': '客户视频', 'base_url': 'https://custom.test/v1', 'api_key': 'custom-key',
            'parameters': {}, 'enabled': True})
        self.store.save('capabilities', ref, {'config': {'modelConnectionRef': 'custom-video'}}, partial=True)
        self.assertEqual(set(self.store.load(ref)['model_connections']), {'primary', 'custom-video'})
        self.store.save('capabilities', ref, {'config': {'modelConnectionRef': None}}, partial=True)
        self.assertEqual(set(self.store.load(ref)['model_connections']), {'primary', provider})
        self.store.save('capabilities', ref, {'config': {'modelConnectionRef': 'custom-video'}}, partial=True)
        self.store.delete('model_connections', provider)
        with self.assertRaisesRegex(ValueError, 'config_in_use'):
            self.store.delete('model_connections', 'custom-video')
        for invalid in ('missing', '', [], 1):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigurationError):
                self.store.save('capabilities', ref, {'config': {'modelConnectionRef': invalid}}, partial=True)
        self.store.delete('capabilities', ref)
        self.store.delete('model_connections', 'custom-video')
        with self.assertRaisesRegex(ConfigurationError, 'operation_connection_invalid'):
            self.store.save('capabilities', 'conversation', {'config': {'modelConnectionRef': 'primary'}}, partial=True)

    def test_internal_service_reference_prevents_mcp_deletion(self):
        self.store.save('mcp_servers','campus',{'name':'Campus','url':'https://campus.test',
            'headers':{},'config':{'auth': {'mode': 'argument', 'target': 'user_context_token'}},'enabled':True})
        item = configuration_rows()['capabilities']['campus-brain-query']
        self.store.save('capabilities','campus-brain-query',item)
        with self.assertRaisesRegex(ValueError,'config_in_use'):
            self.store.delete('mcp_servers','campus')

    def test_knowledge_connection_credentials_are_encrypted_and_tenant_load_is_scoped(self):
        from sqlalchemy import select
        from runtime.config_store import TABLES
        connections = {
            'school-a': {'name':'A 校','provider':'weknora','base_url':'https://weknora-a.test',
                'tenant_id':'school-a','credentials':{'api_key':'private-a'},'config':{'workspace_id':101},
                'timeout_seconds':10,'max_results':5,'enabled':True},
            'school-b': {'name':'B 校','provider':'weknora','base_url':'https://weknora-b.test',
                'tenant_id':'school-b','credentials':{'api_key':'private-b'},'config':{'workspace_id':102},
                'timeout_seconds':10,'max_results':5,'enabled':True},
            'shared': {'name':'公共政策','provider':'weknora','base_url':'https://weknora.test',
                'tenant_id':'*','credentials':{'api_key':'private-shared'},'config':{'workspace_id':103},
                'timeout_seconds':10,'max_results':5,'enabled':True},
        }
        for ref, value in connections.items():
            self.store.save('knowledge_connections', ref, value)
        self.store.save('knowledge_purposes', 'policy', {
            'name':'政策','description':'政策与制度文件'})
        for ref, connection_ref, external_id in (
                ('lib-a','school-a','kb-a'), ('lib-b','school-b','kb-b'), ('lib-shared','shared','kb-shared')):
            self.store.save('knowledge_libraries', ref, {'name':ref,'connection_ref':connection_ref,
                'purpose_ref':'policy','external_id':external_id,'config':{},'enabled':True})
        saved = self.store.save('capabilities', 'conversation',
            {'config': {'knowledgePurposes': [{'ref':'policy','required':True}]}}, partial=True)
        self.assertNotIn('knowledge', saved)
        self.assertEqual(saved['config']['knowledgePurposes'], [{'ref':'policy','required':True}])

        loaded = self.store.load('conversation', tenant_id='school-a')
        self.assertEqual(set(loaded['knowledge_connections']), {'school-a','shared'})
        self.assertEqual(set(loaded['knowledge_libraries']), {'lib-a','lib-shared'})
        self.assertEqual(loaded['knowledge_connections']['school-a']['credentials']['api_key'], 'private-a')
        unscoped = self.store.load('conversation')
        self.assertEqual(unscoped['knowledge_connections'], {})
        self.assertEqual(unscoped['knowledge_libraries'], {})
        with self.engine.connect() as connection:
            stored = connection.execute(select(TABLES['knowledge_connections'])).mappings().all()
        self.assertNotIn('private-a', str([dict(row) for row in stored]))
        self.assertIsNone(self.store.get('knowledge_connections','school-a')['credentials'])
        self.store.save('capabilities','conversation',{'config':{'knowledgePurposes':[]}}, partial=True)
        cleared = self.store.load('conversation', tenant_id='school-a')
        self.assertEqual(cleared['knowledge_connections'], {})
        self.assertEqual(cleared['knowledge_libraries'], {})

    def test_binding_without_a_library_still_prevents_deleting_the_purpose(self):
        self.store.save('knowledge_purposes','guide',{'name':'使用指引','description':'手册'})
        self.store.save('capabilities','conversation',{'enabled':False,
            'config':{'knowledgePurposes':[{'ref':'guide','required':False}]}},partial=True)
        with self.assertRaisesRegex(ValueError,'config_in_use'):
            self.store.delete('knowledge_purposes','guide')
        self.store.save('capabilities','conversation',{'config':{'knowledgePurposes':[]}},partial=True)
        self.store.delete('knowledge_purposes','guide')
        self.assertEqual(self.store.list('knowledge_purposes'), [])

    def test_invalid_purpose_bindings_roll_back_the_whole_capability_patch(self):
        from runtime.config_fields import ConfigurationError
        self.store.save('knowledge_purposes','guide',{'name':'指引','description':'手册'})
        valid = {'ref':'guide','required':False}
        for bindings in ('guide', [valid, valid], [{'ref':'missing','required':True}],
                         [{'ref':'guide','required':'false'}], [{'ref':'guide'}]):
            with self.subTest(bindings=bindings), self.assertRaises(ConfigurationError) as caught:
                self.store.save('capabilities','conversation',{'prompt':'不应保存',
                    'config':{'knowledgePurposes':bindings}},partial=True)
            self.assertEqual(caught.exception.detail['field'], 'config.knowledgePurposes')
            self.assertEqual(self.store.get('capabilities','conversation')['prompt'], '旧规则')

class ConfigurationBindingTests(unittest.TestCase):
    def test_next_turn_removes_deleted_skill_resources_and_unselected_skills(self):
        import tempfile
        from pathlib import Path
        from runtime.config import stage_skill_files
        with tempfile.TemporaryDirectory() as root:
            selected={'sections':[{'load':'on_demand','source':'skills/review/SKILL.md',
                'body':'Read the guide','resources':{'guide.md':'old content'}}]}
            stage_skill_files(selected,root)
            self.assertTrue((Path(root)/'.skills/review/guide.md').is_file())
            selected['sections'][0]['resources']={}
            stage_skill_files(selected,root)
            self.assertFalse((Path(root)/'.skills/review/guide.md').exists())
            stage_skill_files({'sections':[]},root)
            self.assertFalse((Path(root)/'.skills/review/SKILL.md').exists())

    def test_worker_payload_does_not_include_control_plane_secrets(self):
        import json, tempfile
        from pathlib import Path
        import server
        from runtime.protocol import AgentRunRequest
        from runtime.configuration import execution_entry
        from tests.deployment_fixtures import configuration_rows
        rows=configuration_rows()
        rows['settings']['security']['secrets']['configurationJwtSecret'] = 'management-secret-not-for-worker'
        entry=execution_entry(rows=rows)
        request=AgentRunRequest.from_dict({'protocol':'agent-run/v1','runId':'secret-boundary',
            'messageId':'m','domainName':'school.test','input':{'text':'hello'}})
        with tempfile.TemporaryDirectory() as folder:
            payload=server._internal_worker_payload(request,Path(folder),execution_entry=entry)
        self.assertNotIn('management-secret-not-for-worker',json.dumps(payload))
        self.assertNotIn('test-runtime-secret',json.dumps(payload))

    def test_connection_and_runtime_are_bound_to_each_run(self):
        from runtime.configuration import execution_entry
        from runtime.deployment_config import configuration_scope, deployment_section
        from runtime.runtime_settings import RUNTIME_SETTINGS
        from tests.deployment_fixtures import configuration_rows
        rows=configuration_rows()
        first=execution_entry(rows=rows)
        rows['model_connections']['default']['api_key']='rotated-key'
        rows['capabilities']['conversation']['config']['runtime']['timeout_ms'] = 12345
        second=execution_entry(rows=rows)
        with configuration_scope(first['_configuration']):
            self.assertEqual(deployment_section('model')['apiKey'],'model-secret')
            self.assertEqual(RUNTIME_SETTINGS.timeouts.execution_ms,3600000)
        with configuration_scope(second['_configuration']):
            self.assertEqual(deployment_section('model')['apiKey'],'rotated-key')
            self.assertEqual(RUNTIME_SETTINGS.timeouts.execution_ms,12345)

    def test_sdk_options_use_current_connection_and_explicit_model_parameters(self):
        from runtime.configuration import execution_entry
        from runtime.config import build_options
        from tests.deployment_fixtures import configuration_rows
        rows=configuration_rows()
        rows['model_connections']['default']['api_key']='new-secret'
        rows['model_connections']['default']['base_url']='https://other.test'
        rows['models'][rows['capabilities']['conversation']['model_ref']]['model_name']='new-model'
        rows['capabilities']['conversation']['config']['runtime'].update(effort='high', thinking={'type':'disabled'})
        entry=execution_entry(rows=rows)
        options=build_options({'capability_ref':'conversation','_execution_entry':entry})
        self.assertEqual(options.env['ANTHROPIC_AUTH_TOKEN'],'new-secret')
        self.assertEqual(options.env['ANTHROPIC_BASE_URL'],'https://other.test')
        self.assertEqual(options.model,'new-model')
        self.assertEqual(options.effort,'high')



class RunCallbackConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reused_actor_callback_uses_current_run_configuration(self):
        import asyncio
        import server
        from types import SimpleNamespace
        from unittest.mock import patch
        from runtime.deployment_config import deployment_section
        ready, done = asyncio.Event(), asyncio.Event()
        observed = []
        async def callback():
            await ready.wait()
            await server._handle_client_public_event('run-config-test', {'type':'text'})
            done.set()
        async def capture(*_):
            observed.append(deployment_section('fileService'))
        async def execute(*args, **kwargs):
            ready.set()
            await done.wait()
        actor = asyncio.create_task(callback())
        with patch.object(server, '_execute_internal_run_bound', execute), patch.object(server, '_handle_agent_event', capture):
            await server._execute_internal_run(SimpleNamespace(run_id='run-config-test'), {},
                execution_entry={'_configuration':{'fileService':{'baseUrl':'https://new.test'}}})
        await actor
        self.assertEqual(observed, [{'baseUrl':'https://new.test'}])
