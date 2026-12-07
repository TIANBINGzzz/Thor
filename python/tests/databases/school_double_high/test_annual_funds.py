"""用合成项目核验年度资金的层级、来源、归属和缺失值。"""
import json
import unittest

from . import test_queries
from data_access.context import DataError
from data_access.executor import validate_parameters


class AnnualFundQueriesTests(unittest.TestCase):
    def setUp(self):
        self.data = test_queries.QuerySemanticsTests()
        self.data.setUp()
        self.addCleanup(self.data.tearDown)
        self.data.add('project', id_='p1', name_='合成项目', high_flag_='0')
        self.data.add('stage', id_='s1', project_id_='p1', name_='测试年度')

    def query(self, name, **overrides):
        self.assertIn(name, tuple(self.data.specs))
        bindings = dict(project_id='p1', year='测试年度', scope_mode='project')
        return self.data.query(name, **{**bindings, **overrides})

    def test_annual_headline_uses_only_level_one_money_and_counts_observed_execution(self):
        fund = self.data.fund
        fund('annual', budget_total_money_=100, arrival_total_money_=50, execute_total_money_=25)
        fund('cycle', stage_id_='', budget_total_money_=2000)
        fund('started', level_=2, budget_total_money_=600, execute_total_money_=30)
        fund('zero', level_=2, budget_total_money_=40, execute_total_money_=0)
        fund('unfilled', level_=2, budget_total_money_=20)
        fund('no-budget', level_=2, execute_total_money_=0)
        fund('zero-budget', level_=2, budget_total_money_=0, execute_total_money_=0)
        fund('reversal', level_=2, budget_total_money_=10, execute_total_money_=-2)
        fund('third', level_=3, budget_total_money_=500, execute_total_money_=100)
        fund('deleted', level_=2, delete_flag_='1', execute_total_money_=100)
        fund('foreign', level_=2, tenant_id_='tenant-b', execute_total_money_=100)

        row = self.query('fund_totals')[0]
        self.assertEqual((row['fund_count'], row['budget_amount'], row['arrival_amount'],
                          row['execute_amount'], row['budget_execution_rate']), (1, 100, 50, 25, 25))
        for field, expected in {
            'level2_count': 6, 'level3_count': 1, 'level2_started_count': 1,
            'level2_zero_execute_count': 1, 'level2_budget_observed_count': 5,
            'level2_execute_observed_count': 5,
        }.items():
            self.assertEqual(row.get(field), expected, field)
        self.assertEqual(self.query('fund_totals', year=None)[0]['budget_amount'], 100)
        all_years_sources = self.query('fund_source_amounts', year=None)
        self.assertEqual(next(r['budget_amount'] for r in all_years_sources if r['source_kind'] == 'total'), 100)

    def test_listed_subtotal_counts_only_three_level_two_sources_and_tracks_each_amount(self):
        fund = self.data.fund
        fund('annual', budget_province_money_=1000)
        fund('a', level_=2, budget_total_money_=700, budget_centre_money_=400,
             budget_province_money_=10, budget_enterprise_money_=20, budget_alone_money_=0,
             arrival_province_money_=5, arrival_enterprise_money_=10, arrival_alone_money_=0,
             execute_province_money_=2, execute_enterprise_money_=0, execute_alone_money_=0)
        fund('b', level_=2, budget_province_money_=10, budget_enterprise_money_=0, budget_alone_money_=10,
             arrival_province_money_=5, arrival_enterprise_money_=0, arrival_alone_money_=0,
             execute_province_money_=3, execute_alone_money_=0)
        fund('third', level_=3, budget_province_money_=500)
        rows = {r['source_kind']: r for r in self.query('fund_level2_listed_sources')}
        self.assertEqual(set(rows), {'province', 'enterprise', 'alone', 'listed_subtotal'})
        self.assertEqual(rows['province']['arrival_execution_rate'], 50)
        self.assertEqual(rows['alone']['source_name'], '自筹资金')
        self.assertIsNone(rows['alone']['arrival_execution_rate'])
        self.assertEqual(rows['enterprise']['execute_amount'], 0)
        self.assertIsNone(rows['enterprise']['arrival_execution_rate'])
        subtotal = rows['listed_subtotal']
        self.assertEqual((subtotal['component_count'], subtotal['budget_amount'], subtotal['arrival_amount'],
                          subtotal['execute_observed_count'], subtotal['execute_amount']), (6, 50, 20, 5, 5))
        self.assertEqual(subtotal['arrival_rate'], 40)
        self.assertIsNone(subtotal['arrival_execution_rate'])
        self.assertEqual(self.query('fund_level2_listed_sources', year='其他年度'), [])
        self.assertEqual(self.query('fund_level2_listed_sources', scope_mode='national'), [])

    def test_detail_amount_is_present_once_with_multiple_leaders_and_departments(self):
        self.assertIn('fund_level2_details', tuple(self.data.specs))
        self.data.fund('parent', name_='一级预算', code_='A')
        self.data.fund('wrong-stage', name_='其他年度一级', stage_id_='other')
        self.data.fund('child', parent_id_='parent', name_='二级预算', code_='A-1', level_=2,
                       task_id_='task', budget_total_money_=100, execute_total_money_=30)
        self.data.fund('orphan', parent_id_='wrong-stage', name_='待核归类', level_=2,
                       budget_total_money_=0, execute_total_money_=0)
        self.data.task('task', high_flag_='0')
        for user, name, role in [('a', '甲', '0'), ('a', '甲', '0'), ('b', '乙', '0'), ('c', '丙', '1')]:
            self.data.add('task_member', project_id_='p1', task_id_='task', user_id_=user,
                          user_name_=name, type_=role)
        for department, name in [('a', '一部、档案室'), ('a', '一部、档案室'), ('b', '二部')]:
            self.data.add('task_org', project_id_='p1', task_id_='task',
                          main_org_id_=department, main_org_name_=name)

        rows = self.query('fund_level2_details')
        child = [r for r in rows if r['fund_name'] == '二级预算']
        self.assertEqual({r['item_no'] for r in child}, {child[0]['item_no']})
        self.assertEqual(len(child), 5)
        amount, = [r for r in child if r['row_kind'] == 'amount']
        self.assertEqual((amount['parent_fund_name'], amount['parent_matched'], amount['budget_amount'],
                          amount['execute_amount'], amount['budget_execution_rate']), ('一级预算', 1, 100, 30, 30))
        self.assertCountEqual([(r['row_kind'], r['responsibility_name']) for r in child if r is not amount],
                              [('leader', '甲'), ('leader', '乙'), ('department', '一部、档案室'), ('department', '二部')])
        self.assertEqual({(r['leader_count'], r['department_count']) for r in child}, {(2, 2)})
        self.assertCountEqual(json.loads(amount['leader_names_json']), ['甲', '乙'])
        self.assertCountEqual(json.loads(amount['department_names_json']), ['一部、档案室', '二部'])
        self.assertTrue(all(r['budget_amount'] is None for r in child if r is not amount))
        orphan, = [r for r in rows if r['fund_name'] == '待核归类']
        self.assertEqual((orphan['leader_count'], orphan['department_count']), (0, 0))
        self.assertIsNone(orphan['department_names_json'])
        self.assertEqual((orphan['parent_matched'], orphan['parent_fund_name'],
                          orphan['execute_amount'], orphan['budget_execution_rate']), (0, None, 0, None))

    def test_department_totals_deduplicate_shared_funds_and_report_coverage_even_if_none(self):
        self.data.task('shared', high_flag_='0')
        self.data.task('second')
        self.data.task('retired', delete_flag_='1')
        for task, department in [('shared', '甲'), ('shared', '甲'), ('shared', '乙'),
                                 ('second', '乙'), ('retired', '丙'), ('unrelated', '丁')]:
            self.data.add('task_org', project_id_='p1', task_id_=task,
                          main_org_id_=department, main_org_name_=department)
        self.data.fund('level1', task_id_='shared', budget_total_money_=1000)
        self.data.fund('shared', level_=2, task_id_='shared', budget_total_money_=100, execute_total_money_=30)
        self.data.fund('zero', level_=2, task_id_='second', budget_total_money_=50, execute_total_money_=0)
        self.data.fund('unfilled', level_=2, task_id_='second', budget_total_money_=20)
        self.data.fund('unassigned', level_=2, task_id_='retired', budget_total_money_=1000, execute_total_money_=0)
        rows = self.query('fund_level2_department_amounts')
        total, = [r for r in rows if r['row_kind'] == 'attributed_total']
        self.assertEqual((total['eligible_fund_count'], total['attributed_fund_count'],
                          total['multi_department_fund_count'], total['coverage_rate']), (4, 3, 1, 75))
        self.assertEqual((total['fund_count'], total['budget_amount'], total['execute_amount'],
                          total['execute_observed_count'], total['budget_execution_rate']), (3, 170, 30, 2, None))
        departments = {r['department_name']: r for r in rows if r['row_kind'] == 'department'}
        self.assertEqual(set(departments), {'甲', '乙'})
        self.assertEqual((departments['甲']['budget_amount'], departments['甲']['budget_execution_rate']), (100, 30))
        self.assertEqual((departments['乙']['budget_amount'], departments['乙']['budget_execution_rate']), (170, None))

        self.data.db.execute('DELETE FROM t_hpm_project_task_org')
        none, = self.query('fund_level2_department_amounts')
        self.assertEqual((none['eligible_fund_count'], none['coverage_rate'], none['fund_count'],
                          none['execute_amount']), (4, 0, 0, None))
        self.data.add('stage', id_='empty', project_id_='p1', name_='无资金年度')
        empty, = self.query('fund_level2_department_amounts', year='无资金年度')
        self.assertEqual((empty['eligible_fund_count'], empty['coverage_rate']), (0, None))
        self.assertEqual(self.query('fund_level2_department_amounts', year='无此阶段'), [])

    def test_department_progress_counts_use_unrounded_rates_and_exclude_unobserved_values(self):
        for department, budget, spent in [
            ('略高', 10000, 2000.4), ('等于', 10000, 2000), ('实零', 100, 0),
            ('零分母', 0, 0), ('未填', 100, None),
        ]:
            self.data.task(department)
            self.data.add('task_org', project_id_='p1', task_id_=department,
                          main_org_id_=department, main_org_name_=department)
            self.data.fund(department, level_=2, task_id_=department,
                           budget_total_money_=budget, execute_total_money_=spent)
        rows = self.query('fund_level2_department_amounts')
        rollup, = [r for r in rows if r['row_kind'] == 'attributed_total']
        self.assertEqual((rollup['department_count'], rollup['comparable_department_count'],
                          rollup['over_twenty_department_count'], rollup['zero_execution_department_count']),
                         (5, 3, 1, 1))

    def test_level_two_queries_reject_same_name_stages_even_in_a_larger_national_scope(self):
        self.data.db.execute("UPDATE t_hpm_project SET high_flag_='1'")
        self.data.add('stage', id_='duplicate', project_id_='p1', name_='测试年度')
        self.data.project('other')
        self.data.add('stage', id_='s1', project_id_='other', name_='测试年度')
        for project, stage in [('p1', 's1'), ('p1', 'duplicate'), ('other', 's1')]:
            self.data.fund(stage, project_id_=project, stage_id_=stage, level_=2, budget_total_money_=20)
        for name in ('fund_level2_details', 'fund_level2_listed_sources', 'fund_level2_department_amounts'):
            with self.subTest(name=name):
                self.assertEqual(self.query(name), [])
                self.assertEqual(self.query(name, project_id=None, scope_mode='national'), [])
                self.assertTrue(self.query(name, project_id='other'))

    def test_headline_sources_and_coverage_resolve_named_stages_per_selected_project(self):
        self.data.db.execute("UPDATE t_hpm_project SET high_flag_='1'")
        self.data.project('other')
        self.data.add('stage', id_='s2', project_id_='other', name_='测试年度')
        self.data.add('project', id_='excluded', high_flag_='0')
        for key in ('city1', 'city2'):
            self.data.add('stage', id_=key, project_id_='excluded', name_='测试年度')
        self.data.fund('one', budget_total_money_=100, budget_province_money_=40)
        self.data.fund('two', project_id_='other', stage_id_='s2', budget_total_money_=50, budget_province_money_=20)
        self.data.fund('cycle', stage_id_=None, budget_total_money_=900)
        national = dict(project_id=None, scope_mode='national')

        def check_amounts_and_coverage(params, budget, province, count):
            self.assertEqual(self.query('fund_totals', **params)[0]['budget_amount'], budget)
            sources = {r['source_kind']: r for r in self.query('fund_source_amounts', **params)}
            self.assertEqual(sources['province']['budget_amount'], province)
            self.assertEqual(self.query('fund_department_coverage', **params)[0]['total_fund_count'], count)

        # 两个项目各有一个同名有效阶段；未入选市级项目的重名不影响国家级范围。
        check_amounts_and_coverage(national, 150, 60, 2)
        self.data.add('stage', id_='duplicate', project_id_='p1', name_='测试年度')
        self.data.fund('duplicate', stage_id_='duplicate', budget_total_money_=250, budget_province_money_=90)
        for name in ('fund_totals', 'fund_source_amounts', 'fund_department_coverage'):
            with self.subTest(name=name):
                self.assertEqual(self.query(name), [])
                self.assertEqual(self.query(name, **national), [])
        check_amounts_and_coverage({'project_id':'other'}, 50, 20, 1)
        # 不指定年度时金额仍汇总有阶段节点，原关系诊断也保留无阶段节点。
        check_amounts_and_coverage({**national, 'year':None}, 400, 150, 4)

    def test_empty_named_stage_and_empty_all_stage_results_keep_aggregate_semantics(self):
        for year in ('测试年度', None):
            with self.subTest(year=year):
                row, = self.query('fund_totals', year=year)
                self.assertEqual((row['fund_count'], row['budget_amount'], row['budget_execution_rate']), (0, None, None))
                self.assertEqual(self.query('fund_source_amounts', year=year), [])
                row, = self.query('fund_department_coverage', year=year)
                self.assertEqual((row['total_fund_count'], row['coverage_rate']), (0, None))

    def add_archive(self, key='archive', **fields):
        defaults = dict(id_=key, project_id_='p1', stage_id_='s1', date_='2025-12-31 18:00:00',
                        create_time_='2025-12-31 19:00:00', update_time_='2025-12-31 20:00:00')
        self.data.add('fund_history_catalog', **{**defaults, **fields})

    def add_history(self, key, source, budget, spent, **fields):
        defaults = dict(id_=key, project_id_='p1', stage_id_='s1', catalog_id_='archive', source_id_=source,
                        budget_total_money_=budget, execute_total_money_=spent, level_=1,
                        create_time_='2025-12-31 19:00:00', update_time_='2025-12-31 20:00:00')
        self.data.add('fund_history', **{**defaults, **fields})

    def archive_at(self, **overrides):
        self.assertIn('fund_archive_at_date', tuple(self.data.specs))
        bindings = dict(project_id='p1', year='测试年度', as_of_date='2025-12-31')
        row, = self.data.query('fund_archive_at_date', **{**bindings, **overrides})
        return row

    def test_exact_day_archive_distinguishes_late_recording_and_excludes_other_scope_or_level(self):
        self.add_archive(create_time_='2026-01-01 00:00:00', update_time_='2026-01-02 12:00:00')
        self.add_archive('adjacent', date_='2026-01-01 00:00:00')
        self.add_archive('foreign', tenant_id_='tenant-b')
        self.add_archive('deleted', delete_flag_='1')
        self.add_archive('other-project', project_id_='other')
        self.add_archive('other-stage', stage_id_='other')
        self.data.fund('current', budget_total_money_=9000, arrival_total_money_=8000, execute_total_money_=7000)
        self.add_history('a', 'first', 100, 20)
        self.add_history('b', 'second', 40, 15)
        self.add_history('c', 'child', 2000, 1000, level_=2)
        for override in (dict(catalog_id_='adjacent'), dict(project_id_='other'), dict(stage_id_='other'),
                         dict(tenant_id_='tenant-b'), dict(delete_flag_='1')):
            self.add_history('off-scope', 'first', 900, 800, **override)
        row = self.archive_at()
        self.assertEqual((row['stage_match_count'], row['archive_count'], row['archive_date'],
                          row['archive_created_at'], row['archive_created_after_cutoff']),
                         (1, 1, '2025-12-31 18:00:00', '2026-01-01 00:00:00', 1))
        self.assertEqual((row['history_row_count'], row['level1_count'], row['budget_amount'], row['execute_amount'],
                          row['budget_execution_rate'], row['changed_after_cutoff']), (3, 2, 140, 35, 25, 1))
        self.assertNotIn('arrival_amount', row)
        missing = self.archive_at(as_of_date='2025-12-30')
        self.assertEqual((missing['archive_count'], missing['archive_created_at'], missing['budget_amount']), (0, None, None))
        spec = self.data.specs['fund_archive_at_date']
        for bindings in (dict(project_id=None, year='测试年度', as_of_date='2025-12-31'),
                         dict(project_id='p1', year='测试年度', as_of_date='2025-02-30')):
            with self.assertRaises(DataError):
                validate_parameters({**bindings, 'tenant_id':'tenant-a'}, spec['parameters'],
                                    spec['validation']['parameter_schema'])

    def test_archive_with_ambiguous_stage_catalog_or_source_keys_releases_no_money(self):
        self.add_archive()
        self.add_history('a', 'same', 100, 25)
        self.add_history('b', 'same', 200, 50, level_=2)
        self.add_history('c', '  ', 40, 10)
        row = self.archive_at()
        self.assertEqual((row['missing_source_count'], row['duplicate_source_extra_count'], row['budget_amount'],
                          row['execute_amount'], row['budget_execution_rate']), (1, 1, None, None, None))
        self.add_archive('second')
        row = self.archive_at()
        self.assertEqual((row['archive_count'], row['archive_created_at'], row['history_row_count'],
                          row['budget_amount']), (2, None, None, None))
        self.data.add('stage', id_='again', project_id_='p1', name_='测试年度')
        row = self.archive_at()
        self.assertEqual((row['stage_match_count'], row['archive_count'], row['budget_amount']), (2, None, None))

    def test_archive_preserves_zero_missing_partial_amounts_and_later_detail_revisions(self):
        self.add_archive()
        self.add_history('zero', 'first', 0, 0, update_time_='2026-01-01 00:00:00')
        row = self.archive_at()
        self.assertEqual((row['archive_created_after_cutoff'], row['changed_after_cutoff'],
                          row['budget_amount'], row['execute_amount'], row['budget_execution_rate']),
                         (0, 1, 0, 0, None))
        self.add_history('missing', 'second', 20, None)
        row = self.archive_at()
        self.assertEqual((row['level1_count'], row['budget_observed_count'], row['execute_observed_count'],
                          row['budget_amount'], row['execute_amount'], row['budget_execution_rate']),
                         (2, 2, 1, 20, 0, None))
