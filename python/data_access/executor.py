"""Shared fixed/dynamic query service. No model-selected credentials or tenant."""

from contextlib import nullcontext
from datetime import datetime, timezone
from secrets import token_urlsafe
import json

from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import text

from .access import domain_policy, resolve_data_access
from .catalog import Catalog, search_score
from .connections import Connections, load_config, resolve_connection
from .context import DataError, fingerprint
from .results import Results, json_value
from .sql_policy import TENANT_PARAMETER, bind_tenant, validate_sql


def validate_parameters(parameters, definitions, constraints=None):
    """校验参数类型、必填项和跨参数约束，拒绝额外字段。"""
    schema = {"type": "object", "additionalProperties": False,
              "properties": {k: {a: b for a, b in v.items() if a != "required"}
                             for k, v in definitions.items()},
              "required": [k for k, v in definitions.items() if v.get("required")]}
    if constraints:
        # 跨参数业务约束由指标声明，仅在可信身份和对象注入后校验。
        schema['allOf'] = [constraints]
    if next(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(parameters), None):
        raise DataError("PARAMETERS_INVALID")
    if parameters.get("start_date") and parameters.get("end_date") and parameters["start_date"] >= parameters["end_date"]:
        raise DataError("PARAMETERS_INVALID")


class Executor:
    def __init__(self, context, env, catalog=None, source_keys=()):
        """冻结本轮来源资产与连接配置，初始化独立结果和范围引用。"""
        self.context = context
        self.catalog = (catalog or Catalog()).freeze(source_keys)
        self.source_keys = tuple(source_keys)
        configured = load_config(env) if self.source_keys else {}
        if any(s not in configured for s in self.source_keys):
            raise DataError('CONNECTION_UNAVAILABLE')
        self.config = {s: configured[s] for s in self.source_keys}
        self.connections = Connections()
        self.results = Results(context)
        self.scopes, self.entities = {}, {}
        self._versions = {s: self.catalog.revision(s) for s in self.source_keys}

    def access(self, source_key):
        """检查取消状态及本轮来源授权，分别校验策略和连接。"""
        self.connections.check()
        if source_key not in self.source_keys:
            raise DataError("SOURCE_FORBIDDEN")
        source = self.catalog.source(source_key)
        policy = resolve_data_access(self.context, source, self.config[source_key], self.catalog)
        connection = resolve_connection(self.context, source, self.config[source_key])
        return source, policy, connection

    def list_data_sources(self):
        """列出本轮实际获准的来源与范围摘要，隐藏连接配置。"""
        result = []
        for source_key in self.source_keys:
            try:
                source, policy, _ = self.access(source_key)
            except DataError:
                continue
            result.append({"source_key": source_key, "name": source["name"],
                           "domains": [d for d in source["domains"] if d in policy["domains"]],
                           "scope": "all_school"})
        return {"sources": result}

    def describe_data_source(self, source_key, domain, topics=None):
        """返回获准业务域的表结构、函数及所选登记文档。"""
        source, policy, _ = self.access(source_key)
        allowed = domain_policy(policy, domain)
        _, catalog = self.catalog.domain(source_key, domain)
        return {"source_key": source_key, "name": source["name"], "domain": domain,
                "tables": allowed["tables"], "functions": allowed["functions"],
                "dynamic_sql_enabled": policy.get("dynamic_sql_enabled", False),
                "topics": list(catalog.get("documents", {})),
                "documents": self.catalog.documents(source_key, domain, topics)}

    def prepare_context(self, topics):
        """在模型启动前检查连接并准备字段、口径和本轮范围；不携带连接配置或保持事务。"""
        sources = self.list_data_sources()['sources']
        if not sources:
            raise DataError('SOURCE_UNAVAILABLE')
        prepared = []
        for source in sources:
            source_key = source['source_key']
            _, policy, connection = self.access(source_key)
            with self.connections.snapshot(connection) as db:
                db.exec_driver_sql('SELECT 1').scalar()
            domains = []
            for domain in source['domains']:
                description = self.describe_data_source(source_key, domain, topics)
                if source['scope'] == 'all_school':
                    schools = self.resolve_entities(source_key, domain, 'school', '')['candidates']
                    description['school_scopes'] = schools
                    if len(schools) == 1:
                        description['scope_ref'] = schools[0]['scope_ref']
                domains.append(description)
            prepared.append({**source, 'domains': domains})
        return {'sources': prepared}

    def find_query_specs(self, source_key, domain, intent=None, metric_key=None):
        """检索获准查询，按相关性排序并保留缺定义说明。"""
        _, policy, _ = self.access(source_key)
        allowed = domain_policy(policy, domain)
        _, catalog = self.catalog.domain(source_key, domain)
        if not intent and not metric_key:
            raise DataError("SEARCH_REQUIRED")
        matches = []
        for entry in catalog["queries"]:
            if entry["id"] not in allowed.get("queries", []):
                continue
            spec = self.catalog.spec(source_key, domain, entry["id"])
            output = [v for v in spec["output"] if v.get("visibility") != "internal_only"]
            if metric_key and not any(metric_key == f"{spec['id']}.{v['name']}" for v in output):
                continue
            score = search_score(spec, intent) if intent else 1
            if not score:
                continue
            matches.append((score, {**entry, "parameters": {k: v for k, v in spec["parameters"].items()
                             if not v.get("origin", "").startswith("authorized_")},
                            "output": output, "semantics": spec.get("semantics", []),
                            "blockers": spec.get("blockers", [])}))
        def query_order(item):
            """优先较高相关性，同分时按查询标识稳定排序。"""
            return -item[0], item[1]["id"]

        matches.sort(key=query_order)
        return {"queries": [item for _, item in matches[:50]], "has_more": len(matches) > 50}

    def scope(self, source_key, domain, reference):
        """校验范围引用属于当前来源、业务域及授权策略。"""
        _, policy, _ = self.access(source_key)
        domain_policy(policy, domain)
        scope = self.scopes.get(reference)
        if (not scope or scope["source_key"] != source_key or scope["domain"] != domain
                or scope["access"] != policy["fingerprint"]):
            raise DataError("SCOPE_FORBIDDEN")
        return scope

    def _scope_ref(self, source_key, domain, project_id, policy, tenant_id=None):
        """范围绑定到单个获准学校，避免跨学校对象混用或混合统计。"""
        tenant_id = tenant_id or policy['authorized_tenants'][0]
        if tenant_id not in policy['authorized_tenants']:
            raise DataError('SCOPE_FORBIDDEN')
        reference = "scope_" + token_urlsafe(18)
        self.scopes[reference] = {"source_key": source_key, "domain": domain,
                                  "project_id": project_id, "tenant_id": tenant_id,
                                  "access": policy["fingerprint"]}
        return reference

    def _school_name(self, policy, tenant_id):
        """只提供可区分的学校标签，不向模型暴露内部租户值。"""
        if policy['test_tenant_id'] is not None:
            return '测试学校'
        if tenant_id == self.context.data_tenant_id:
            return '当前学校'
        return f"额外授权学校{policy['authorized_tenants'].index(tenant_id) + 1}"

    def resolve_entities(self, source_key, domain, entity_type, query, parent_ref=None, parameters=None, *, exact=False):
        """在授权范围内解析业务对象，返回候选项及本轮引用。"""
        _, policy, connection = self.access(source_key)
        domain_policy(policy, domain)
        if entity_type == "school":
            return {"candidates": [{"name": self._school_name(policy, tenant),
                "scope_ref": self._scope_ref(source_key, domain, None, policy, tenant)}
                for tenant in policy['authorized_tenants']]}
        _, catalog = self.catalog.domain(source_key, domain)
        definition = catalog.get("entities", {}).get(entity_type)
        if not definition:
            raise DataError("ENTITY_UNSUPPORTED")
        parent = self.scope(source_key, domain, parent_ref) if parent_ref else None
        if entity_type in {"project", "task_project"}:
            projects = [parent["project_id"]] if parent else [None]
        else:
            if not parent:
                raise DataError('SCOPE_FORBIDDEN')
            projects = [parent['project_id']]
        tenants = [parent['tenant_id']] if parent else policy['authorized_tenants']
        candidates = []
        with self.connections.snapshot(connection) as db:
            for tenant in tenants:
                for project in projects:
                    params = dict(parameters or {})
                    spec = self.catalog.spec(source_key, domain, definition["query_id"])
                    if "name_pattern" in spec["parameters"]:
                        params["name_pattern"] = f"%{query}%" if query else None
                    params = self.query_parameters(source_key, domain, spec, params, project, db, tenant, entity_lookup=True)
                    rows, complete = self._fixed_rows(source_key, domain, spec, params, project, {}, db, set(), tenant)
                    if not complete:
                        raise DataError("RESULT_INCOMPLETE")
                    for row in rows:
                        name = row.get(definition["name_field"])
                        if exact and (not isinstance(name, str) or name.strip() != query):
                            continue
                        if query and query.casefold() not in str(name).casefold():
                            continue
                        if len(candidates) >= 100:
                            raise DataError("ENTITY_SEARCH_TOO_BROAD")
                        reference = "entity_" + token_urlsafe(18)
                        self.entities[reference] = {"source_key": source_key, "domain": domain,
                            "project_id": row.get("project_id", project), "value": row[definition["id_field"]],
                            "parameter": definition["parameter"], "tenant_id": tenant, "access": policy["fingerprint"]}
                        item = {"name": name, "entity_ref": reference, "school": self._school_name(policy, tenant)}
                        if entity_type in {"project", "task_project"}:
                            item["scope_ref"] = self._scope_ref(source_key, domain, row[definition["id_field"]], policy, tenant)
                        for field in definition.get("context_fields", []):
                            item[field] = row.get(field)
                        candidates.append(item)
        return {"candidates": candidates, "status": "no_data" if not candidates else
                "ambiguous" if len(candidates) > 1 else "resolved"}

    def query_parameters(self, source_key, domain, spec, parameters, project, db, tenant_id, *, entity_lookup=False):
        """能力可在同一只读快照绑定业务参数；查询证据保留实际使用的参数。"""
        return parameters

    def _fixed_rows(self, source_key, domain, spec, parameters, project, entity_refs, db, stack, tenant_id):
        """注入可信身份与对象，校验依赖和 SQL 后执行固定查询。"""
        _, policy, connection = self.access(source_key)
        allowed = domain_policy(policy, domain, spec["id"])
        if spec["status"] != "defined":
            raise DataError("QUERY_DEFINITION_MISSING")
        if spec["id"] in stack:
            raise DataError("DEPENDENCY_CYCLE")
        definitions = spec["parameters"]
        public = {k: v for k, v in definitions.items() if not v.get("origin", "").startswith("authorized_")}
        validate_parameters(parameters, public)
        if any(parameters.get(name) is None for name in spec.get('validation', {}).get('required_values', [])):
            raise DataError('PARAMETERS_INVALID')
        values = dict(parameters)
        if set(entity_refs) - set(definitions):
            raise DataError("ENTITY_FORBIDDEN")
        for name, definition in definitions.items():
            if definition.get("origin") == "authorized_context":
                if name != "tenant_id":
                    raise DataError("PARAMETERS_INVALID")
                values[name] = tenant_id
            elif definition.get("origin") == "authorized_resolution":
                values[name] = project if name == "project_id" else None
                if name in entity_refs:
                    entity = self.entities.get(entity_refs[name])
                    if (not entity or entity["source_key"] != source_key or entity["domain"] != domain
                            or entity["parameter"] != name or entity["project_id"] != project
                            or entity['tenant_id'] != tenant_id
                            or entity["access"] != policy["fingerprint"]):
                        raise DataError("ENTITY_FORBIDDEN")
                    values[name] = entity["value"]
        validate_parameters(values, definitions, spec.get('validation', {}).get('parameter_schema'))
        for dependency in spec.get("requires_queries", []):
            child = self.catalog.spec(source_key, domain, dependency)
            params = {k: v for k, v in parameters.items() if k in child["parameters"]}
            rows, complete = self._fixed_rows(source_key, domain, child, params, project, {}, db,
                                               stack | {spec["id"]}, tenant_id)
            if not complete:
                raise DataError("DEPENDENCY_INCOMPLETE")
            for check in spec.get("checks", []):
                if check["query_id"] != dependency:
                    continue
                if check["type"] != "all_rows" or not rows or any(
                    any(row.get(k) not in choices for k, choices in check["allowed"].items()) for row in rows
                ):
                    raise DataError("DEPENDENCY_CHECK_FAILED")
        sql = self.catalog.sql(source_key, domain, spec)
        sql, filtered = bind_tenant(validate_sql(sql, allowed), allowed)
        if filtered:
            values[TENANT_PARAMETER] = tenant_id
        return self._rows(db, sql, values, connection, spec["output"])

    def _rows(self, db, sql, values, connection, output=None):
        """流式读取受行数和体积限制的结果，并校验输出列契约。"""
        self.connections.check()
        limit = max(1, min(int(connection.get("max_rows", 10000)), 100000))
        statement = text(sql)
        if set(statement.compile().params) != set(values):
            raise DataError("PARAMETERS_INVALID")
        result = db.execution_options(stream_results=True).execute(statement, values)
        try:
            columns = list(result.keys())
            if len(columns) != len(set(columns)) or (output is not None and columns != [f["name"] for f in output]):
                raise DataError("OUTPUT_CONTRACT_MISMATCH")
            rows = []
            byte_count = 0
            for row in result.mappings():
                self.connections.check()
                if len(rows) == limit:
                    return rows, False
                value = dict(row)
                byte_count += len(json.dumps(value, default=json_value, ensure_ascii=False).encode())
                if byte_count > 10_000_000:
                    raise DataError("RESULT_LIMIT")
                rows.append(value)
            return rows, True
        finally:
            result.close()

    def execute_query_spec(self, source_key, domain, query_id, parameters, scope_ref, entity_refs=None, *, db=None):
        """执行已授权固定查询，保存来源证据并返回首屏结果。"""
        source, policy, connection = self.access(source_key)
        scope = self.scope(source_key, domain, scope_ref)
        spec = self.catalog.spec(source_key, domain, query_id)
        with (nullcontext(db) if db is not None else self.connections.snapshot(connection)) as active:
            parameters = self.query_parameters(source_key, domain, spec, parameters, scope["project_id"], active, scope['tenant_id'])
            rows, complete = self._fixed_rows(source_key, domain, spec, parameters,
                                              scope["project_id"], entity_refs or {}, active, set(), scope['tenant_id'])
        metadata = {"source_key": source_key, "domain": domain, "query_id": query_id,
                    "query_version": spec["version"], "asset_revision": self._versions[source_key],
                    "scope_ref": scope_ref, "parameters": parameters, "access": policy["fingerprint"],
                    "source_version": source["version"],
                    "collected_at": datetime.now(timezone.utc).isoformat(), "complete": complete, "dynamic": False,
                    "semantics": spec.get("semantics", [])}
        reference = self.results.save(rows, metadata, spec["output"])
        return self.results.page(reference)

    def execute_readonly_sql(self, source_key, domain, sql, parameters, purpose, scope_ref):
        """先按所选学校过滤物理表，再执行受限只读 SQL。"""
        _, policy, connection = self.access(source_key)
        scope = self.scope(source_key, domain, scope_ref)
        allowed = domain_policy(policy, domain)
        if policy.get("dynamic_sql_enabled") is not True:
            raise DataError("DYNAMIC_SQL_FORBIDDEN")
        # 项目选择是业务查询条件；任意 SQL 仅接受客户全量范围，避免误报项目统计。
        if scope["project_id"] is not None:
            raise DataError("DYNAMIC_SCOPE_NOT_ENFORCED")
        if (TENANT_PARAMETER in parameters
                or any(isinstance(v, (dict, list)) for v in parameters.values()) or len(parameters) > 100):
            raise DataError("PARAMETERS_INVALID")
        tree = validate_sql(sql, allowed, dynamic=True)
        from sqlglot import exp
        if any(node.this == TENANT_PARAMETER for node in tree.find_all(exp.Placeholder)):
            raise DataError('PARAMETERS_INVALID')
        names = [selection.alias_or_name for selection in tree.selects]
        if any(not name for name in names) or len(names) != len(set(names)):
            raise DataError("OUTPUT_ALIAS_REQUIRED")
        output = [{"name": name} for name in names]
        bound_sql, filtered = bind_tenant(tree, allowed)
        values = dict(parameters)
        if filtered:
            values[TENANT_PARAMETER] = scope['tenant_id']
        with self.connections.snapshot(connection) as db:
            rows, complete = self._rows(db, bound_sql, values, connection, output)
        reference = self.results.save(rows, {"source_key": source_key, "domain": domain,
            "access": policy["fingerprint"],
            "scope_ref": scope_ref, "complete": complete, "dynamic": True,
            "asset_revision": self._versions[source_key],
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "parameters": parameters, "purpose": purpose, "sql_fingerprint": fingerprint(sql)}, output)
        return self.results.page(reference)
