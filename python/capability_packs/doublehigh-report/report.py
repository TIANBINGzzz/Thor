"""将表单选择绑定到本轮 SDK 的校双高查询。"""

from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
import re

from data_access.context import DataContext, DataError
from data_access.executor import Executor
from runtime.run_schemas import RunSchemaError


SOURCE = 'schoolDoubleHigh'
DOMAIN = 'hpm'
DAY = timedelta(days=1)
BEIJING = timezone(timedelta(hours=8))


def validate_input(params, today=None):
    """Schema 管字段类型；这里校验跨字段约束并固定北京时间的实绩截止日。"""
    today = today or datetime.now(BEIJING).date()
    raw_scope = params.get('scope') if isinstance(params, dict) else None
    scope = raw_scope.strip() if isinstance(raw_scope, str) else ''
    if not scope or scope == 'school':
        raise RunSchemaError('/payload/scope', 'reportScope')
    category = params.get('category')
    if category not in ('annual', 'stage'):
        raise RunSchemaError('/payload/category', 'enum')
    selected = {'scope': scope, 'category': category, 'today': today.isoformat()}
    if category == 'annual':
        year = params.get('year')
        if not isinstance(year, str) or len(year) != 4 or not year.isascii() or not year.isdecimal() or year[0] == '0':
            raise RunSchemaError('/payload/year', 'pattern')
        return {**selected, 'year': year}
    def parse_day(key):
        try:
            return date.fromisoformat(params[key])
        except (KeyError, TypeError, ValueError):
            raise RunSchemaError('/payload/' + key, 'format') from None
    start, end = parse_day('start'), parse_day('end')
    if end < start:
        raise RunSchemaError('/payload/end', 'endBeforeStart')
    if start > today:
        raise RunSchemaError('/payload/start', 'periodNotStarted')
    return {**selected, 'start': start.isoformat(), 'end': end.isoformat(),
            'effectiveEnd': min(today, end).isoformat()}


def template_key(params):
    return 'doublehigh-annual' if params['category'] == 'annual' else None


def bind_scope(params, worker):
    """在模型启动前以当前业务身份核对全名，内部项目键只随本轮传给数据执行器。"""
    selection = validate_input(params)
    context = DataContext.from_payload(worker)
    sources = worker['_capability_assets']['capability'].get('data', {}).get('sourceRefs', ())
    if SOURCE not in sources:
        raise DataError('SOURCE_FORBIDDEN')
    executor = Executor(context, {}, source_keys=[SOURCE])
    school = next((r for r in executor.resolve_entities(SOURCE, DOMAIN, 'school', '')['candidates']
                   if executor.scope(SOURCE, DOMAIN, r['scope_ref'])['tenant_id'] == context.data_tenant_id), None)
    if school is None:
        raise DataError('SCOPE_FORBIDDEN')
    project = None
    if selection['scope'] != '全校':
        matches = executor.resolve_entities(SOURCE, DOMAIN, 'project', selection['scope'],
                                            parent_ref=school['scope_ref'], exact=True)['candidates']
        if not matches:
            raise DataError('report_project_not_found')
        if len(matches) != 1:
            raise DataError('report_project_ambiguous')
        project = executor.scope(SOURCE, DOMAIN, matches[0]['scope_ref'])['project_id']
        if not project:
            raise DataError('SCOPE_FORBIDDEN')
    return {**selection, 'project_id': project}


class ReportExecutor(Executor):
    """沿用已登记 SQL 和 SDK 数据工具，并在执行时限制学校、项目及期间。"""

    def __init__(self, context, env, catalog, source_keys, *, selection):
        if not selection or set(source_keys) != {SOURCE}:
            raise DataError('SCOPE_FORBIDDEN')
        super().__init__(context, env, catalog, source_keys)
        _, policy, _ = self.access(SOURCE)
        if context.data_tenant_id not in policy['authorized_tenants']:
            raise DataError('SCOPE_FORBIDDEN')
        config = self.config[SOURCE]
        # 任意 SQL 无法静态保证报告期间；固定查询继续复用数据源原有的授权和参数注入。
        self.config[SOURCE] = {**config, 'access': {'tenantIds': ['self']},
                               'query': {**config.get('query', {}), 'dynamic_sql_enabled': False}}
        self.selection = selection
        self.project = selection['project_id']
        if (selection['scope'] == '全校') != (self.project is None):
            raise DataError('SCOPE_FORBIDDEN')
        self.today = date.fromisoformat(selection['today'])
        self.scope_ref = self._scope_ref(SOURCE, DOMAIN, self.project, self.access(SOURCE)[1])

    def prepare_context(self, topics):
        description = self.describe_data_source(SOURCE, DOMAIN, topics)
        return {'source_key': SOURCE, 'domain': DOMAIN, 'scope_ref': self.scope_ref,
                'report': {k: v for k, v in self.selection.items() if k not in ('project_id', 'today')},
                'documents': description['documents']}

    def list_data_sources(self):
        available = super().list_data_sources()
        if self.project is not None:
            for source in available['sources']:
                source['scope'] = 'project'
        return available

    def resolve_entities(self, source_key, domain, entity_type, query, parent_ref=None, parameters=None, **kwargs):
        if entity_type == 'school' and self.project is not None:
            raise DataError('SCOPE_FORBIDDEN')
        return super().resolve_entities(source_key, domain, entity_type, query, parent_ref or self.scope_ref,
                                        parameters, **kwargs)

    def scope(self, source_key, domain, reference):
        scope = super().scope(source_key, domain, reference)
        if self.project is not None and scope['project_id'] != self.project:
            raise DataError('SCOPE_FORBIDDEN')
        return scope

    def stage_window(self, row):
        """按阶段实际日期裁剪；只有缺少阶段端点时才参考其明确登记的年度。"""
        stage_name = str(row['stage_name']).removesuffix('年')
        year = int(stage_name) if re.fullmatch(r'[1-9][0-9]{3}', stage_name) else None
        if self.selection['category'] == 'annual' and self.selection['year'] != stage_name:
            return None
        first = date(year, 1, 1) if year else None
        last = date(year, 12, 31) if year else None
        try:
            if row['start_time']:
                first = date.fromisoformat(str(row['start_time'])[:10])
            if row['end_time']:
                last = date.fromisoformat(str(row['end_time'])[:10])
        except ValueError:
            return None
        if first is None or last is None:
            return None
        last = min(last, self.today)
        if self.selection['category'] == 'stage':
            first = max(first, date.fromisoformat(self.selection['start']))
            last = min(last, date.fromisoformat(self.selection['effectiveEnd']))
        return (first, last) if first <= last else None

    def _fixed_rows(self, source_key, domain, spec, parameters, project, entity_refs, db, stack, tenant_id):
        rows, complete = super()._fixed_rows(source_key, domain, spec, parameters, project, entity_refs, db, stack, tenant_id)
        if spec['id'] == 'stage_catalog':
            return [row for row in rows if self.stage_window(row)], complete
        return rows, complete

    def query_parameters(self, source_key, domain, spec, parameters, project, db, tenant_id, *, entity_lookup=False):
        if spec['id'] in ('project_catalog', 'stage_catalog'):
            return parameters
        args = dict(parameters)
        if project is None:
            raise DataError('REPORT_PROJECT_SCOPE_REQUIRED')
        fields = spec['parameters']
        if 'scope_mode' in fields:
            if args.get('scope_mode') not in (None, 'project'):
                raise DataError('REPORT_PROJECT_SCOPE_REQUIRED')
            args['scope_mode'] = 'project'
        has_window = 'start_date' in fields
        if self.selection['category'] == 'stage' and not (entity_lookup or has_window or 'month_start' in fields or 'as_of_date' in fields):
            raise DataError('REPORT_PERIOD_EVIDENCE_REQUIRED')
        annual = self.selection['category'] == 'annual'
        if 'year' in fields or (has_window and annual):
            catalog = self.catalog.spec(source_key, domain, 'stage_catalog')
            requested_year = args.get('year')
            stages, complete = super()._fixed_rows(source_key, domain, catalog, {'year': None if annual else requested_year},
                                                    project, {}, db, set(), tenant_id)
            windows = [(row['stage_name'], window) for row in stages if (window := self.stage_window(row))]
            if not complete or len(windows) != 1:
                raise DataError('REPORT_STAGE_NOT_UNIQUE')
            actual_year, (first, last) = windows[0]
            if requested_year is not None and actual_year != requested_year:
                raise DataError('REPORT_STAGE_NOT_UNIQUE')
            if 'year' in fields:
                args['year'] = actual_year
        elif self.selection['category'] == 'stage':
            first, last = date.fromisoformat(self.selection['start']), date.fromisoformat(self.selection['effectiveEnd'])
        else:
            year = int(self.selection['year'])
            first, last = date(year, 1, 1), min(date(year, 12, 31), self.today)
        if has_window:
            lower, upper = first.isoformat(), (last + DAY).isoformat()
            # 报告所选期间包含止日。即便模型照抄表单止日，也使用完整阶段交集执行 SQL。
            if args.get('start_date') not in (None, lower) or args.get('end_date') not in (None, last.isoformat(), upper):
                raise DataError('REPORT_DATE_OUT_OF_RANGE')
            args.update(start_date=lower, end_date=upper)
        if 'month_start' in fields:
            try:
                month = date.fromisoformat(args['month_start'])
            except (KeyError, TypeError, ValueError):
                raise DataError('PARAMETERS_INVALID') from None
            month_end = month.replace(day=monthrange(month.year, month.month)[1])
            if month.day != 1 or month < first or month_end > last or month_end >= self.today:
                raise DataError('REPORT_MONTH_INCOMPLETE')
        if 'as_of_date' in fields and args.get('as_of_date') != last.isoformat():
            raise DataError('REPORT_DATE_OUT_OF_RANGE')
        return args
