"""用隔离学校数据验证报告表单、真实登记查询及本轮范围。"""
from datetime import date
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from capability_packs.registry import run_binding
from data_access.access import domain_policy
from data_access.context import DataContext, DataError
from data_access.executor import Executor
from runtime.auth import encode_hs256_jwt
from runtime.deployment_config import configuration_scope, deployment_section
from runtime.run_schemas import RunSchemaError, compile_schema, validate_value
from runtime.template_assets import load_template
from tests.databases.school_double_high import test_queries


PACK = Path(__file__).resolve().parents[1] / 'capability_packs' / 'doublehigh-report'
REPORT = run_binding('doublehigh-report')
GROUP = '电子信息工程技术专业群'
SOURCE = 'schoolDoubleHigh'


class DoubleHighReportTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        data = test_queries.QuerySemanticsTests()
        data.setUp()
        self.addCleanup(data.tearDown)
        for ident, name, tenant in [('p1', GROUP, 'tenant-a'), ('p2', GROUP+'试点', 'tenant-a'),
                                    ('p3', GROUP, 'tenant-b')]:
            data.add('project', id_=ident, name_=name, tenant_id_=tenant, high_flag_='1')
        data.add('stage', id_='s1', name_='2025年', project_id_='p1',
                 start_time_='2025-08-01', end_time_='2025-12-31')
        data.task('t')
        for event, day in [('first', '2025-09-20'), ('last', '2025-10-10 23:59:59'), ('outside', '2025-10-11')]:
            data.add('task_feedback', id_=event, project_id_='p1', task_id_='t', state_='1', date_=day, content_=event)
        data.add('stage', tenant_id_='tenant-b', id_='s3', name_='2025年', project_id_='p3',
                 start_time_='2025-08-01', end_time_='2025-12-31')
        data.task('t3', tenant_id_='tenant-b', project_id_='p3', stage_id_='s3')
        for day in ('2025-09-30 23:59:59', '2025-10-01'):
            data.add('task_feedback', tenant_id_='tenant-b', id_=day, project_id_='p3', task_id_='t3',
                     state_='1', date_=day, content_='测试学校月末反馈')
        self.db_path = self.root/'school.sqlite'
        with sqlite3.connect(self.db_path) as db:
            data.db.commit()
            data.db.backup(db)
        db.close()
        self.enterContext(configuration_scope({'databases': {SOURCE: {
            'connection': {'driver': 'sqlite', 'database': str(self.db_path)},
            'access': {'tenantIds': ['self', 'tenant-b']}, 'query': {'dynamic_sql_enabled': True}}}}))
        self.worker = {'_data_identity': {'tenant_id': 'runtime', 'user_id': 'user'}, 'run_id': 'test',
                       'capability_ref': 'doublehigh-report', '_data_run_directory': str(self.root),
                       '_capability_assets': {'capability': {'data': {'sourceRefs': [SOURCE]}}},
                       'credentials': {'platformBearer': encode_hs256_jwt({'tenantId': 'tenant-a'}, 'fixture')}}
        self.params = {'category': 'stage', 'scope': GROUP, 'start': '2025-09-20', 'end': '2025-10-10'}

    def executor(self, **overrides):
        selected = REPORT.bind_scope({**self.params, **overrides}, self.worker)
        return REPORT.ReportExecutor(DataContext.from_payload(self.worker), {}, None, [SOURCE], selection=selected)

    def test_fixed_school_binds_qa_project_lookup_and_report_for_the_same_login(self):
        databases = deployment_section('databases')
        databases[SOURCE]['access']['testTenantId'] = 'tenant-b'
        context = DataContext.from_payload(self.worker)
        with configuration_scope({'databases': databases}):
            qa = Executor(context, {}, source_keys=[SOURCE])
            schools = qa.resolve_entities(SOURCE, 'hpm', 'school', '')['candidates']
            self.assertEqual([school['name'] for school in schools], ['测试学校'])
            names = qa.execute_readonly_sql(SOURCE, 'hpm', 'SELECT name_ FROM t_hpm_project', {},
                                            '核对项目目录', schools[0]['scope_ref'])['rows']
            self.assertEqual(names, [{'name_': GROUP}])
            report = self.executor(scope='全校')
            projects = report.execute_query_spec(SOURCE, 'hpm', 'project_catalog', {'name_pattern': None}, report.scope_ref)
            self.assertEqual([row['project_name'] for row in projects['rows']], [GROUP])
            monthly = self.executor(start='2025-09-01', end='2025-09-30')
            feedback = monthly.execute_query_spec(SOURCE, 'hpm', 'task_feedback_candidates', {}, monthly.scope_ref)
            self.assertEqual([row['feedback_date'] for row in feedback['rows']], ['2025-09-30 23:59:59'])
            self.assertEqual(monthly.project, 'p3')
            with self.assertRaisesRegex(DataError, 'report_project_not_found'):
                self.executor(scope=GROUP+'试点')
            with self.assertRaisesRegex(DataError, 'BUSINESS_IDENTITY_REQUIRED'):
                REPORT.bind_scope(self.params, {**self.worker, 'credentials': {}})
        self.assertEqual(self.executor().project, 'p1')
        self.assertEqual(qa.scope(SOURCE, 'hpm', schools[0]['scope_ref'])['tenant_id'], 'tenant-b')

    def test_scope_and_intersection_are_enforced_by_the_sdk_queries(self):
        ex = self.executor(scope=' '+GROUP+' ')
        self.assertEqual(ex.prepare_context(['business'])['report']['scope'], GROUP)
        self.assertEqual([c['name'] for c in ex.resolve_entities(SOURCE, 'hpm', 'project', '')['candidates']], [GROUP])
        with self.assertRaisesRegex(DataError, 'SCOPE_FORBIDDEN'):
            ex.resolve_entities(SOURCE, 'hpm', 'school', '')
        with self.assertRaisesRegex(DataError, 'DYNAMIC_SQL_FORBIDDEN'):
            ex.execute_readonly_sql(SOURCE, 'hpm', 'SELECT 1', {}, 'test', ex.scope_ref)
        def query(metric, **params):
            return ex.execute_query_spec(SOURCE, 'hpm', metric, params, ex.scope_ref)
        data = query('task_feedback_candidates')
        self.assertEqual({row['content'] for row in data['rows']}, {'first', 'last'})
        with self.assertRaisesRegex(DataError, 'REPORT_PROJECT_SCOPE_REQUIRED'):
            query('task_feedback_candidates', scope_mode='national')
        self.assertEqual(data['provenance']['parameters'],
                         {'scope_mode':'project','year':'2025年','start_date':'2025-09-20','end_date':'2025-10-11'})
        for end in ('2025-10-10', '2025-10-11'):
            explicit = query('task_feedback_candidates', start_date='2025-09-20', end_date=end)
            self.assertEqual(explicit['rows'], data['rows'])
            self.assertEqual(explicit['provenance']['parameters'], data['provenance']['parameters'])
        for narrower in ({'start_date': '2025-09-21'}, {'end_date': '2025-10-09'}):
            with self.assertRaisesRegex(DataError, 'REPORT_DATE_OUT_OF_RANGE'):
                query('task_feedback_candidates', **narrower)
        with self.assertRaisesRegex(DataError, 'REPORT_DATE_OUT_OF_RANGE'):
            query('task_feedback_candidates', end_date='2025-11-01')
        with self.assertRaisesRegex(DataError, 'REPORT_STAGE_NOT_UNIQUE'):
            query('task_feedback_candidates', year='2024')
        with self.assertRaisesRegex(DataError, 'REPORT_MONTH_INCOMPLETE'):
            query('task_month_progress', month_start='2025-10-01', breakdown='project')
        with self.assertRaisesRegex(DataError, 'REPORT_DATE_OUT_OF_RANGE'):
            query('fund_archive_at_date', as_of_date='2025-09-30')

    def test_school_and_annual_do_not_expand_customer_or_misidentify_a_project(self):
        for name in ['电子信息工程', '其他学校的项目']:
            with self.assertRaisesRegex(DataError, 'report_project_not_found'):
                self.executor(scope=name)
        school = self.executor(scope='全校')
        found = school.resolve_entities(SOURCE, 'hpm', 'project', '')['candidates']
        self.assertEqual([c['name'] for c in found], [GROUP, GROUP+'试点'])
        annual = self.executor(category='annual', year='2025')
        stages = annual.execute_query_spec(SOURCE, 'hpm', 'stage_catalog', {'year': None}, annual.scope_ref)
        self.assertEqual([s['stage_name'] for s in stages['rows']], ['2025年'])
        with sqlite3.connect(self.db_path) as db:
            db.execute("INSERT INTO t_hpm_project (tenant_id_,delete_flag_,id_,name_) VALUES ('tenant-a','0','duplicate',?)", (GROUP,))
        db.close()
        with self.assertRaisesRegex(DataError, 'report_project_ambiguous'):
            self.executor()

    def test_stage_ledger_requires_coverage_of_the_registered_stage(self):
        def ledger(ex):
            return ex.execute_query_spec(SOURCE, 'hpm', 'task_level_counts', {}, ex.scope_ref)

        whole = self.executor(start='2025-08-01', end='2025-12-31')
        self.assertEqual(ledger(whole)['provenance']['parameters']['year'], '2025年')
        details = whole.execute_query_spec(SOURCE, 'hpm', 'task_responsibility_details', {'level': 3}, whole.scope_ref)
        self.assertEqual([(r['task_name'], r['role']) for r in details['rows']], [('任务-t', None)])
        for ex in (self.executor(), self.executor(start='2025-08-01', end='2025-12-30')):
            with self.assertRaisesRegex(DataError, 'REPORT_PERIOD_EVIDENCE_REQUIRED'):
                ledger(ex)
        with self.assertRaisesRegex(DataError, 'REPORT_PERIOD_EVIDENCE_REQUIRED'):
            whole.execute_query_spec(SOURCE, 'hpm', 'project_cycle_budget', {}, whole.scope_ref)
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE t_hpm_project_stage SET start_time_=NULL WHERE id_='s1'")
        db.close()
        with self.assertRaisesRegex(DataError, 'REPORT_PERIOD_EVIDENCE_REQUIRED'):
            ledger(self.executor(start='2025-01-01', end='2025-12-31'))

    def test_schema_dates_and_shared_annual_template(self):
        schema = compile_schema(json.loads((PACK/'input.schema.json').read_text(encoding='utf-8')))
        def check(params):
            validate_value(schema, {'input': {'text': '', 'attachmentRefs': []}, 'payload': params})
            return REPORT.validate_input(params, today=date(2026, 12, 3))
        examples = json.loads((PACK/'parameters.json').read_text(encoding='utf-8'))
        for params in examples['payload示例'].values():
            check(params)
        for scope in ('全校', GROUP):
            check({'category': 'annual', 'scope': scope, 'year': '2026'})
            for first, last in [('2024-02-29','2024-02-29'), ('2025-09-01','2025-09-30'),
                                ('2025-12-20','2026-01-10')]:
                check(dict(self.params, scope=scope, start=first, end=last))
        self.assertEqual(check(dict(self.params, end='2027-01-01'))['effectiveEnd'], '2026-12-03')
        for bad in [dict(self.params, scope='school'), dict(self.params, scope='　'), dict(self.params, year='2026'),
                    dict(self.params, start='2027-01-02', end='2027-01-03'), dict(self.params,end='2025-09-19'),
                    dict(self.params,end='2025-02-29'), {k:v for k,v in self.params.items() if k!='end'}]:
            with self.assertRaises(RunSchemaError):
                check(bad)
        entry = {'_directory':str(PACK),'templates':['doublehigh-annual'],'data':{'sourceRefs':[SOURCE]}}
        template = load_template('doublehigh-annual','doublehigh-report',entry=entry)
        self.assertTrue(template['_docx'].is_file())
        self.assertIn('版式与标题层级',template['_documents'][0]['text'])

    def test_brief_uses_level_three_for_both_performance_lists_and_department_totals(self):
        whole = self.executor(start='2025-08-01', end='2025-12-31')
        with sqlite3.connect(self.db_path) as db:
            db.execute("INSERT INTO t_hpm_project_module (tenant_id_,delete_flag_,project_id_,performance_stage_flag_) VALUES ('tenant-a','0','p1','1')")
            for level in (3, 4):
                db.execute("INSERT INTO t_hpm_project_performance (id_,tenant_id_,delete_flag_,project_id_,stage_id_,level_,name_,progress_) VALUES (?, 'tenant-a','0','p1','s1',?, ?,100)",
                           (str(level), level, f'指标{level}'))
        db.close()
        for key, extra in [('performance_indicator_details', {'completion_filter':'all','detail_view':'with_assignments'}),
                           ('performance_indicator_summary', {})]:
            page = whole.execute_query_spec(SOURCE, 'hpm', key, dict(extra, level=None), whole.scope_ref)
            self.assertEqual(page['provenance']['parameters']['level'], 3)
            if key == 'performance_indicator_details':
                self.assertEqual({row['performance_name'] for row in page['rows']}, {'指标3'})
            else:
                self.assertEqual(page['rows'][0]['performance_count'], 1)
            with self.assertRaisesRegex(DataError, 'REPORT_PERFORMANCE_LEVEL_REQUIRED'):
                whole.execute_query_spec(SOURCE, 'hpm', key, dict(extra, level=4), whole.scope_ref)
        with self.assertRaisesRegex(DataError, 'REPORT_PERIOD_EVIDENCE_REQUIRED'):
            whole.execute_query_spec(SOURCE, 'hpm', 'performance_stage_summary', {}, whole.scope_ref)

    def test_budget_name_lists_only_extend_the_registered_query(self):
        executor = self.executor(start='2025-08-01', end='2025-12-31')
        policy = executor.access(SOURCE)[1]
        names = {'GROUP_CONCAT', 'JSON_QUOTE'}
        self.assertTrue(names <= set(domain_policy(policy, 'hpm', 'fund_level2_details')['functions']))
        self.assertTrue(names.isdisjoint(domain_policy(policy, 'hpm')['functions']))
        self.assertTrue(names.isdisjoint(domain_policy(policy, 'hpm', 'fund_totals')['functions']))

    def test_brief_stages_the_selected_editable_template_in_the_run(self):
        from docx import Document
        key = REPORT.template_key(self.params)
        entry = {'_directory':str(PACK), 'templates':[key], 'data':{'sourceRefs':[SOURCE]}}
        template = load_template(key, 'doublehigh-report', entry=entry)
        payload = {'_template_key':key, '_capability_assets':{'capability':entry,'template_revision':template['_revision']},
                   '_bound_report':REPORT.validate_input(self.params, today=date(2025, 10, 7)),
                   'work_directory':str(self.root)}
        prompt = REPORT.prepare_prompt('生成简报', payload)
        self.assertIn(json.dumps({'date':'2025年10月7日','scopeTitle':f'（{GROUP}）'}, ensure_ascii=False), prompt)
        school = {**payload, '_bound_report':{**payload['_bound_report'], 'scope':'全校'}}
        self.assertIn('"scopeTitle": ""', REPORT.prepare_prompt('全校简报', school))
        staged, = self.root.glob('references/*/*/template.docx')
        self.assertIn(str(staged), prompt)
        self.assertEqual(staged.read_bytes(), template['_docx'].read_bytes())
        document = Document(staged)
        self.assertEqual(document.paragraphs[0].text, '{{schoolName}}“双高”建设工作简报\n{{scopeTitle}}')
        self.assertEqual(document.paragraphs[1].text, '{{date}}')
        self.assertEqual(len(document.tables), 11)
        for n in (3, 4, 7):
            self.assertTrue({'负责人','负责部门'} <= {c.text for c in document.tables[n-1].rows[0].cells})
        self.assertEqual([row.cells[0].text for row in document.tables[5].rows[1:]], ['省级财政','企业','自筹','所列三类小计'])
        self.assertEqual(REPORT.prepare_prompt('年报', {'_template_key':'doublehigh-annual'}), '年报')
