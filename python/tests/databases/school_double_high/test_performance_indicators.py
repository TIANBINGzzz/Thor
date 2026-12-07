"""验证同一业务期间的绩效清单、项目分母和负责主部门统计。"""
import unittest

from . import test_queries as fixtures


class PerformanceIndicatorTests(unittest.TestCase):
    def setUp(self):
        self.data = fixtures.QuerySemanticsTests()
        self.data.setUp()
        self.addCleanup(self.data.tearDown)
        self.data.add('project', id_='p1', high_flag_='0')
        self.data.add('module', project_id_='p1', performance_stage_flag_='1')
        self.data.add('stage', id_='s1', project_id_='p1', name_='本年度')
        self.params = dict(scope_mode='project', project_id='p1', year='本年度', level=3)

    def details(self, completion_filter='all', detail_view='indicators', **changes):
        return self.data.query('performance_indicator_details', completion_filter=completion_filter,
                               detail_view=detail_view, **{**self.params, **changes})

    def summary(self, **changes):
        return self.data.query('performance_indicator_summary', **{**self.params, **changes})

    def test_progress_filters_and_department_totals_share_the_indicator_population(self):
        self.data.perf('done', progress_=100, code_='A', parent_id_='category', unit_name_='项',
                       target_value_='建成标准', finish_value_='通过验收')
        self.data.perf('partial', progress_=45, code_='B')
        self.data.perf('missing', progress_=None, code_='C')
        self.data.perf('fourth', level_=4, progress_=120, code_='D', second_item_id_='category')
        self.data.perf('category', level_=2, name_='质量指标', code_='分类', stage_id_=None)
        self.data.perf('another-stage', stage_id_='s2', progress_=100)
        self.data.perf('unstaged', stage_id_=None, progress_=100)
        self.data.perf('deleted', delete_flag_='1', progress_=100)
        self.data.perf('another-project', project_id_='p2', progress_=100)
        self.data.perf('another-tenant', tenant_id_='tenant-b', progress_=100)
        for indicator, department in [('done', '甲'), ('done', '甲'), ('done', '乙'),
                                      ('partial', '甲'), ('fourth', '乙')]:
            self.data.add('performance_org', project_id_='p1', performance_id_=indicator,
                          main_org_id_=department, main_org_name_='部门' + department)
        rows = self.details()
        self.assertEqual([r['performance_id'] for r in rows], ['done', 'partial', 'missing'])
        self.assertEqual((rows[0]['category_name'], rows[0]['target_value'],
                          rows[0]['finish_value'], rows[0]['unit_name']),
                         ('质量指标', '建成标准', '通过验收', '项'))
        self.assertEqual([r['performance_id'] for r in self.details('reached')], ['done'])
        unfinished = self.details('not_reached')
        self.assertEqual([(r['performance_id'], r['current_progress']) for r in unfinished],
                         [('partial', 45), ('missing', None)])
        self.assertEqual([r['missing_progress'] for r in unfinished], [0, 1])
        summary = self.summary()
        self.assertCountEqual([(r['group_kind'], r['department_name'], r['performance_count'],
                           r['reached_count'], r['not_reached_count'], r['missing_progress_count'])
                          for r in summary],
                         [('project', None, 3, 1, 2, 1), ('main_department', '部门乙', 1, 1, 0, 0),
                          ('main_department', '部门甲', 2, 1, 1, 0)])
        project = summary[0]
        self.assertEqual((project['avg_progress'], project['reached_rate']), (48.33, 33.33))
        all_levels = self.summary(level=None)[0]
        self.assertEqual((all_levels['performance_count'], all_levels['reached_count']), (4, 2))
        self.assertEqual([(r['performance_id'], r['category_name'])
                          for r in self.details('reached', level=None)],
                         [('done', '质量指标'), ('fourth', '质量指标')])

    def test_unreached_indicators_with_both_values_missing_are_counted_once_per_scope(self):
        for key, progress, target, finish in (
            ('blank', 0, '  ', None), ('unknown', None, None, ''),
            ('qualitative', 20, '建设中', None), ('zero', 0, None, '0'),
            ('reached', 100, None, None),
        ):
            self.data.perf(key, progress_=progress, target_value_=target, finish_value_=finish)
        for key, department in [('blank', '甲'), ('blank', '甲'), ('blank', '乙'), ('zero', '乙')]:
            self.data.add('performance_org', project_id_='p1', performance_id_=key,
                          main_org_id_=department, main_org_name_=department)
        rows = self.summary()
        self.assertEqual([(r['department_name'], r['not_reached_count'],
                           r.get('not_reached_missing_both_values_count')) for r in rows],
                         [(None, 4, 2), ('乙', 2, 1), ('甲', 1, 1)])

    def test_assignments_keep_real_people_and_main_departments_without_a_product(self):
        self.data.perf('assigned', code_='A')
        self.data.perf('unassigned', code_='A')
        for user, name, role, deleted, tenant in [
            ('u1', '同名负责人', '0', '0', 'tenant-a'), ('u1', '同名负责人', '0', '0', 'tenant-a'),
            ('u2', '同名负责人', '0', '0', 'tenant-a'), ('u3', '参与人', '1', '0', 'tenant-a'),
            ('u4', '已删除', '0', '1', 'tenant-a'), ('u5', '其他租户', '0', '0', 'tenant-b'),
        ]:
            self.data.add('performance_member', project_id_='p1', performance_id_='assigned',
                          tenant_id_=tenant, type_=role, user_id_=user, user_name_=name,
                          delete_flag_=deleted)
        for department, name in [('d1', '负责部门甲'), ('d1', '负责部门甲'), ('d2', '负责部门乙')]:
            self.data.add('performance_org', project_id_='p1', performance_id_='assigned',
                          main_org_id_=department, main_org_name_=name)
        rows = self.details(detail_view='with_assignments')
        self.assertCountEqual([(r['indicator_number'], r['assignment_kind'], r['assignment_name'])
                               for r in rows],
                              [(1, 'leader', '同名负责人'), (1, 'leader', '同名负责人'),
                               (1, 'main_department', '负责部门甲'), (1, 'main_department', '负责部门乙'),
                               (2, None, None)])
        self.assertEqual(len(self.details()), 2)
        self.data.add('performance_org', project_id_='p1', performance_id_='assigned',
                      main_org_id_='d1', main_org_name_='待核对名称')
        conflict = next(r for r in self.summary() if r['department_id'] == 'd1')
        self.assertEqual((conflict['department_name_conflict'], conflict['department_name'],
                          conflict['performance_count']), (1, None, 1))

    def test_period_resolution_distinguishes_no_indicators_from_inapplicable_stages(self):
        self.data.perf('another-year', stage_id_='s2')
        empty = self.summary()[0]
        self.assertEqual((empty['period_type'], empty['performance_count'], empty['reached_count'],
                          empty['not_reached_count'], empty['missing_progress_count'],
                          empty['avg_progress'], empty['reached_rate']), ('stage', 0, 0, 0, 0, None, None))
        self.assertEqual(self.summary(year='不存在的阶段'), [])
        self.assertEqual(self.summary(year=None), [])
        self.data.add('stage', project_id_='p1', id_='similarly-named', name_='本年度')
        self.assertEqual(self.summary(), [])
        self.assertEqual(self.details(), [])
        self.data.add('project', id_='unstaged', high_flag_='0')
        self.data.add('module', project_id_='unstaged', performance_stage_flag_='0')
        self.data.perf('total', project_id_='unstaged', stage_id_=None, progress_=105)
        self.data.perf('stage-row', project_id_='unstaged', stage_id_='s2', progress_=25)
        self.assertEqual(self.summary(project_id='unstaged'), [])
        period = dict(project_id='unstaged', year=None)
        self.assertEqual([(r['period_type'], r['current_progress']) for r in self.details(**period)],
                         [('unstaged', 105)])
        self.assertEqual(self.summary(**period)[0]['performance_count'], 1)
        self.data.add('module', project_id_='unstaged', performance_stage_flag_='0')
        self.assertEqual(self.summary(**period), [])
        self.assertEqual(self.details(**period), [])

    def test_unstaged_keys_reconcile_current_reports_departments_and_feedback(self):
        self.data.task('task')
        for indicator, stage in [('null', None), ('empty', ''), ('blank', '  '), ('staged', 's1')]:
            self.data.perf(indicator, stage_id_=stage)
            self.data.add('performance_feedback', id_='f-' + indicator, project_id_='p1',
                          performance_id_=indicator, create_time_='2026-03-04', state_='1')
            self.data.add('performance_org', project_id_='p1', performance_id_=indicator,
                          main_org_id_='d', main_org_name_='部门')
            self.data.add('task_performance_relation', project_id_='p1', task_id_='task',
                          performance_id_=indicator)
        scope = dict(project_id='p1', scope_mode='project')
        for flag, year, expected in [('1', '本年度', {'staged'}), ('0', None, {'null', 'empty', 'blank'})]:
            self.data.db.execute('UPDATE t_hpm_project_module SET performance_stage_flag_=?', (flag,))
            with self.subTest(module=flag, query='details'):
                self.assertEqual({r['performance_id'] for r in self.details(year=year)}, expected)
            with self.subTest(module=flag, query='summary'):
                self.assertEqual([r['performance_count'] for r in self.summary(year=year)], [len(expected)] * 2)
            for query in ['performance_current_summary', 'performance_department_metrics']:
                with self.subTest(module=flag, query=query):
                    self.assertEqual(self.data.query(query, **scope)[0]['performance_count'], len(expected))
            for query in ['performance_latest_feedback', 'performance_feedback_candidates', 'task_performance_links']:
                with self.subTest(module=flag, query=query):
                    params = {'year': '本年度'} if query == 'task_performance_links' else {}
                    self.assertEqual({r['performance_id'] for r in self.data.query(query, **scope, **params)}, expected)

    def test_classification_accepts_shared_or_exact_stage_without_losing_the_indicator(self):
        scope = dict(project_id='p1', scope_mode='project')
        self.data.task('task')
        expected = {}
        for label, stage in [('空值', None), ('空串', ''), ('空白', '  '), ('同阶段', 's1'),
                             ('另一阶段', 's2'), ('带前导空格的键', ' s1')]:
            self.data.perf('first-' + label, stage_id_=stage, level_=1, name_='一级-' + label)
            self.data.perf('second-' + label, stage_id_=stage, level_=2, name_='二级-' + label)
            self.data.perf(label, parent_id_='second-' + label, second_item_id_='second-' + label,
                           first_item_id_='first-' + label)
            self.data.add('task_performance_relation', project_id_='p1', task_id_='task', performance_id_=label)
            expected[label] = ('一级-' + label, '二级-' + label) if label in ('空值', '空串', '空白', '同阶段') else (None, None)
        self.assertEqual({r['performance_id']: r['category_name'] for r in self.details()},
                         {key: names[1] for key, names in expected.items()})
        linked = self.data.query('task_performance_links', year='本年度', **scope)
        self.assertEqual({r['performance_id']: (r['first_performance_name'], r['second_performance_name'])
                          for r in linked}, expected)
