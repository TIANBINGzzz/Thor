"""用合成任务核对年度分档、四级任务点和跨部门合计。"""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from unittest.mock import patch

from data_access.context import DataContext, DataError
from data_access.executor import Executor, validate_parameters
from runtime import deployment_config

from . import test_queries


class AnnualTaskTests(unittest.TestCase):
    def setUp(self):
        self.data = test_queries.QuerySemanticsTests()
        self.data.setUp()
        self.addCleanup(self.data.tearDown)
        self.data.add('stage', id_='s1', project_id_='p1', name_='本年度')
        self.scope = {'project_id': 'p1', 'year': '本年度', 'scope_mode': 'project'}

    def open_runtime(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        db_path = directory / 'tasks.sqlite'
        self.data.db.commit()
        with closing(sqlite3.connect(db_path)) as database:
            self.data.db.backup(database)
        source = 'schoolDoubleHigh'
        config = {'databases': {source: {'connection': {'driver': 'sqlite', 'database': str(db_path)},
                                        'access': {'tenantIds': ['self']}}}}
        self.enterContext(patch.object(deployment_config, '_DEPLOYMENT', config))
        executor = Executor(DataContext('annual', 'runtime', 'tester', 'national-excellence-data-qa',
                                        directory / 'run', data_tenant_id='tenant-a'), {}, source_keys=[source])
        school = executor.resolve_entities(source, 'hpm', 'school', '')['candidates'][0]['scope_ref']
        return executor, school

    def test_same_project_year_collision_rejects_task_totals_details_and_feedback_before_execution(self):
        self.data.add('project', id_='p1', name_='第一专业群', high_flag_='0')
        self.data.project('p2')
        self.data.add('stage', id_='another', project_id_='p1', name_='本年度')
        self.data.add('stage', id_='s2', project_id_='p2', name_='本年度')
        self.data.task('first', progress_=100)
        self.data.task('second', stage_id_='another', progress_=0)
        self.data.task('third', project_id_='p2', stage_id_='s2', progress_=30)
        for task in ('first', 'second'):
            self.data.add('task_org', project_id_='p1', task_id_=task, main_org_id_='dept', main_org_name_='甲')
        executor, school = self.open_runtime()
        project = executor.resolve_entities('schoolDoubleHigh', 'hpm', 'project', '第一专业群', school)['candidates'][0]['scope_ref']
        bindings = {'year': '本年度', 'scope_mode': 'project', 'threshold': 70, 'level': 3, 'name_pattern': None,
                    'member_type': '0', 'start_date': '2025-01-01', 'end_date': '2026-01-01'}
        for query_id in ('task_progress_summary', 'task_department_metrics', 'task_level_counts', 'task_tree',
                         'task_members', 'task_department_candidates', 'task_feedback_candidates',
                         'first_task_progress_feedback', 'first_task_point_completion', 'completed_task_count',
                         'completed_tasks_without_material', 'task_project_candidates', 'task_project_flag_diagnostics'):
            with self.subTest(query_id=query_id):
                names = self.data.specs[query_id]['parameters']
                public = {k: v for k, v in bindings.items() if k in names}
                with self.assertRaisesRegex(DataError, 'DEPENDENCY_CHECK_FAILED'):
                    executor.execute_query_spec('schoolDoubleHigh', 'hpm', query_id, public, project)
        national = {'year': '本年度', 'scope_mode': 'national', 'level': 3, 'threshold': 70}
        with self.assertRaisesRegex(DataError, 'DEPENDENCY_CHECK_FAILED'):
            executor.execute_query_spec('schoolDoubleHigh', 'hpm', 'task_progress_summary', national, school)
        for year, count, rate in ((None, 3, 33.33), ('无记录年度', 0, None)):
            params = {**national, 'year': year}
            row = executor.execute_query_spec('schoolDoubleHigh', 'hpm', 'task_progress_summary', params, school)['rows'][0]
            self.assertEqual((row['task_count'], row['completion_rate']), (count, rate))

    def test_school_scope_accepts_one_stage_per_project_and_selects_national_tasks_by_their_own_flag(self):
        self.data.project()
        self.data.add('project', id_='p2', name_='第二专业群', high_flag_='0')
        self.data.add('stage', id_='s2', project_id_='p2', name_='本年度')
        self.data.add('stage', id_='deleted', project_id_='p1', name_='本年度', delete_flag_='1')
        self.data.add('stage', id_='foreign', project_id_='p1', name_='本年度', tenant_id_='tenant-b')
        self.data.task('first', progress_=100)
        self.data.task('second', project_id_='p2', stage_id_='s2', progress_=50)
        for stage in ('city-a', 'city-b'):
            self.data.add('stage', id_=stage, project_id_='city', name_='本年度')
            self.data.task(stage, project_id_='city', stage_id_=stage, high_flag_='0', progress_=100)
        self.data.add('stage', id_='old', project_id_='city', name_='上一年度')
        self.data.task('past-national', project_id_='city', stage_id_='old', high_flag_='1', progress_=100)
        executor, school = self.open_runtime()
        params = {'year': '本年度', 'scope_mode': 'national', 'level': 3, 'threshold': 70}
        result = executor.execute_query_spec('schoolDoubleHigh', 'hpm', 'task_progress_summary', params, school)
        self.assertEqual([(r['task_count'], r['completed_count'], r['avg_progress']) for r in result['rows']],
                         [(2, 1, 75)])

    def test_performance_year_totals_and_task_links_reject_duplicate_stages_in_the_selected_scope(self):
        for project in ('p1', 'p2'):
            self.data.project(project)
            self.data.add('module', project_id_=project, performance_stage_flag_='1')
        self.data.add('stage', id_='duplicate', project_id_='p1', name_='本年度')
        self.data.add('stage', id_='s2', project_id_='p2', name_='本年度')
        for project, stage in (('p1', 's1'), ('p1', 'duplicate'), ('p2', 's2')):
            self.data.task('t-' + stage, project_id_=project, stage_id_=stage)
            self.data.perf('i-' + stage, project_id_=project, stage_id_=stage, progress_=100)
            self.data.add('task_performance_relation', project_id_=project, task_id_='t-' + stage,
                          performance_id_='i-' + stage)
        executor, school = self.open_runtime()
        unique = executor.resolve_entities('schoolDoubleHigh', 'hpm', 'project', '项目-p2', school)['candidates'][0]['scope_ref']
        for metric in ('performance_stage_summary', 'task_performance_links'):
            with self.subTest(metric=metric):
                with self.assertRaisesRegex(DataError, 'DEPENDENCY_CHECK_FAILED'):
                    executor.execute_query_spec('schoolDoubleHigh', 'hpm', metric,
                                                {'year': '本年度', 'scope_mode': 'national'}, school)
                rows = executor.execute_query_spec('schoolDoubleHigh', 'hpm', metric,
                                                   {'year': '本年度', 'scope_mode': 'project'}, unique)['rows']
                self.assertEqual(len(rows), 1)
                if metric == 'performance_stage_summary':
                    self.assertEqual(rows[0]['performance_count'], 1)

    def test_fixed_bands_reconcile_with_detail_independently_of_threshold(self):
        for index, progress in enumerate((-5, 0, None, 1, 30, 31, 69, 70, 99, 100, 130)):
            self.data.task(str(index), progress_=progress, state_='2')
        self.data.task('point', level_=4, progress_=100)
        self.data.task('other-stage', stage_id_='past', progress_=100)
        self.data.task('removed', delete_flag_='1', progress_=100)
        self.data.task('other-tenant', tenant_id_='tenant-b', progress_=100)
        fields = ('completed_count', 'high_progress_count', 'mid_progress_count', 'low_progress_count',
                  'zero_progress_count', 'missing_progress_count', 'negative_progress_count')
        for threshold, over_threshold in ((70, 4), (50, 5)):
            with self.subTest(threshold=threshold):
                row = self.data.query('task_progress_summary', level=3, threshold=threshold, **self.scope)[0]
                self.assertEqual(tuple(row.get(field) for field in fields), (2, 2, 2, 2, 1, 1, 1))
                detail = [r for r in self.data.query('task_tree', **self.scope) if r['task_level'] == 3]
                self.assertEqual(row['task_count'], len(detail))
                self.assertEqual(row['task_count'], sum(row[field] for field in fields))
                self.assertEqual((row['threshold_count'], row['zero_or_missing_count']), (over_threshold, 2))
                self.assertEqual((row['avg_progress'], row['completion_rate']), (47.73, 18.18))
        empty = self.data.query('task_progress_summary', level=3, **{**self.scope, 'year': '其他年度'})[0]
        self.assertEqual(tuple(empty.get(field) for field in fields), (0, 0, 0, 0, 0, 0, 0))
        self.assertIsNone(empty['completion_rate'])

    def test_task_points_require_a_complete_scoped_path_and_count_each_point_once(self):
        self.data.task('root', level_=1, name_='同名建设任务', code_='1')
        self.data.task('empty', level_=1, name_='同名建设任务', code_='1')
        self.data.task('no-third', level_=1)
        self.data.task('no-third-child', parent_id_='no-third', level_=2)
        self.data.task('no-fourth', level_=1)
        self.data.task('second-only', parent_id_='no-fourth', level_=2)
        self.data.task('third-only', parent_id_='second-only')
        # 模拟联接重复命中同一中间节点，确保计数取四级点的唯一键。
        for _ in range(2):
            self.data.task('second', level_=2, parent_id_='root')
        self.data.task('third', parent_id_='second', progress_=0)
        for point, progress in (('met', 100), ('over', 120), ('zero', 0), ('unreported', None)):
            self.data.task(point, level_=4, parent_id_='third', progress_=progress, state_='2')
        self.data.task('city-second', parent_id_='root', level_=2, high_flag_='0')
        self.data.task('city-third', parent_id_='city-second')
        self.data.task('city-point', level_=4, parent_id_='city-third', progress_=100)
        for point, extra in (
            ('skipped-level', {'parent_id_': 'second'}), ('absent-parent', {'parent_id_': 'missing'}),
            ('fifth', {'level_': 5}), ('removed', {'delete_flag_': '1'}),
            ('other-tenant', {'tenant_id_': 'tenant-b'}), ('other-project', {'project_id_': 'p2'}),
            ('other-stage', {'stage_id_': 'past'}),
        ):
            self.data.task(point, **{'parent_id_': 'third', 'level_': 4, 'progress_': 100, **extra})
        self.assertIn('first_task_point_completion', set(self.data.specs))
        for mode, expected in (('project', (5, 3, 1, 60)), ('national', (4, 2, 1, 50))):
            with self.subTest(mode=mode):
                rows = self.data.query('first_task_point_completion', **{**self.scope, 'scope_mode': mode})
                by_root = {r['first_task_id']: (r['point_count'], r['completed_point_count'],
                           r['missing_progress_count'], r['completion_rate']) for r in rows}
                self.assertEqual(by_root, {'root': expected, 'empty': (0, 0, 0, None),
                                           'no-third': (0, 0, 0, None), 'no-fourth': (0, 0, 0, None)})
        self.assertEqual(self.data.query('first_task_point_completion', **{**self.scope, 'year': '其他年度'}), [])

    def test_department_totals_count_shared_tasks_once_and_exclude_unassigned_tasks(self):
        for task, progress in (('shared', 120), ('partial', 30), ('missing', None), ('unassigned', 100)):
            self.data.task(task, progress_=progress)
        self.data.task('different-level', level_=4, progress_=100)
        for task, department in (('shared', '甲'), ('shared', '甲'), ('shared', '乙'), ('partial', '乙'),
                                 ('missing', '丙'), ('unassigned', ''), ('different-level', '甲')):
            self.data.add('task_org', project_id_='p1', task_id_=task, main_org_id_=department,
                          main_org_name_=department)
        self.data.add('task_org', project_id_='p2', task_id_='missing', main_org_id_='外', main_org_name_='外')
        rows = self.data.query('task_department_metrics', level=3, **self.scope)
        self.assertEqual({r['department_name']: (r['task_count'], r['completed_count']) for r in rows},
                         {'甲': (1, 1), '乙': (2, 1), '丙': (1, 0)})
        fields = ('covered_task_count', 'covered_completed_count', 'covered_completion_rate')
        self.assertEqual({tuple(r.get(field) for field in fields) for r in rows}, {(3, 1, 33.33)})
        selected = self.data.query('task_department_metrics', level=3, main_org_id='乙', **self.scope)[0]
        self.assertEqual(tuple(selected[field] for field in fields), (2, 1, 50))
        overall = self.data.query('task_progress_summary', level=3, **self.scope)[0]
        self.assertEqual((overall['task_count'], overall['completed_count'], overall['avg_progress']), (4, 2, 62.5))

    def test_task_points_require_one_valid_stage_in_the_selected_project(self):
        self.data.project()
        self.data.task('root', level_=1)
        self.data.add('stage', id_='deleted', project_id_='p1', name_='本年度', delete_flag_='1')
        self.data.add('stage', id_='foreign-project', project_id_='p2', name_='本年度')
        self.data.add('stage', id_='foreign-tenant', project_id_='p1', name_='本年度', tenant_id_='tenant-b')
        self.assertEqual(len(self.data.query('first_task_point_completion', **self.scope)), 1)
        self.data.add('stage', id_='second-stage', project_id_='p1', name_='本年度')
        self.data.task('other-root', level_=1, stage_id_='second-stage')
        stages = self.data.query('stage_catalog', project_id='p1', year='本年度')
        self.assertEqual(len(stages), 2)
        self.assertEqual(self.data.query('first_task_point_completion', **self.scope), [])
        spec = self.data.specs['first_task_point_completion']
        with self.assertRaisesRegex(DataError, 'PARAMETERS_INVALID'):
            validate_parameters({'project_id': None, 'scope_mode': 'national', 'year': '本年度', 'tenant_id': 'tenant-a'},
                                spec['parameters'], spec['validation']['parameter_schema'])

    def test_detail_uses_the_selected_tasks_own_departments_and_leaders(self):
        self.data.task('selected', progress_=None, name_='同名任务')
        self.data.task('other', progress_=0, name_='同名任务')
        for task, department in (('selected', '甲'), ('selected', '甲'), ('selected', '乙'), ('other', '丙')):
            self.data.add('task_org', project_id_='p1', task_id_=task, main_org_id_=department,
                          main_org_name_=department)
        self.data.add('task_org', tenant_id_='tenant-b', project_id_='p1', task_id_='selected',
                      main_org_id_='外', main_org_name_='外')
        for _ in range(2):
            self.data.add('task_member', project_id_='p1', task_id_='selected',
                          user_id_='lead', user_name_='负责人甲', type_='0')
        self.data.add('task_member', project_id_='p1', task_id_='selected',
                      user_id_='participant', user_name_='参与人乙', type_='1')
        def names(task):
            rows = self.data.query('task_department_candidates', task_id=task, name_pattern=None, **self.scope)
            return sorted(r['department_name'] for r in rows)

        self.assertEqual(names(None), ['丙', '乙', '甲'])
        self.assertEqual(names('selected'), ['乙', '甲'])
        self.assertEqual(names('other'), ['丙'])
        leaders = self.data.query('task_members', task_id='selected', member_type='0', **self.scope)
        self.assertEqual([r['user_name'] for r in leaders], ['负责人甲'])
