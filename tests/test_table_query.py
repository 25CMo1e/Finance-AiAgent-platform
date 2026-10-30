"""Structured table query planning and execution tests."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import kb, table_query
from comps_agent.table_query import (
    QueryFilter,
    QueryPlan,
    execute_plan,
    plan_query,
    resolve_column,
)
from tests.test_kb_xlsx import _xlsx_fixture


class TestFieldResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="table-query-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "projects.xlsx"
        self.path.write_bytes(_xlsx_fixture())
        self.con = kb._connect(self.tmp / "kb")  # noqa: SLF001
        doc_id = self.con.execute(
            "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,note,"
            "indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(self.path), self.path.stem, "xlsx", self.path.stat().st_size,
             self.path.stat().st_mtime, "test-hash", "", "", "now", "test"),
        ).lastrowid
        kb.store_structured_tables(
            self.con, doc_id, self.path, self.path.read_bytes())
        self.source_id = self.con.execute(
            "SELECT id FROM table_sources LIMIT 1").fetchone()[0]

    def tearDown(self) -> None:
        self.con.close()

    def test_resolves_generic_field_aliases(self) -> None:
        refs = resolve_column(self.con, "投资额", [self.source_id])
        self.assertTrue(refs)
        self.assertEqual(refs[0].name, "投资金额（万元）")
        self.assertTrue(resolve_column(self.con, "内部收益率", [self.source_id]))
        self.assertFalse(resolve_column(self.con, "不存在的字段", [self.source_id]))


class TestPlanning(TestFieldResolution):
    def test_plans_year_list_with_requested_columns(self) -> None:
        plan = plan_query(
            self.con,
            "请从投资时间里找到2026年投资的项目，并列示出名称和金额",
            [self.source_id],
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.intent, "list")
        self.assertEqual(plan.filters[0].column, "投资时间")
        self.assertEqual(plan.filters[0].op, "year")
        self.assertEqual(plan.filters[0].value, "2026")
        self.assertIn("项目名称", plan.select)
        self.assertIn("投资金额（万元）", plan.select)

    def test_plans_industry_count(self) -> None:
        plan = plan_query(self.con, "信息技术项目有几个", [self.source_id])
        self.assertIsNotNone(plan)
        self.assertEqual(plan.intent, "count")
        self.assertEqual(plan.filters[0], QueryFilter("行业", "eq", "信息技术"))

    def test_general_project_information_projects_all_fields(self) -> None:
        plan = plan_query(self.con, "项目名称为9的信息", [self.source_id])
        self.assertIsNotNone(plan)
        self.assertIn("行业", plan.select)
        self.assertIn("IRR", plan.select)
        self.assertIn("投资时间", plan.select)

    def test_plans_amount_and_holding_status_filters(self) -> None:
        plan = plan_query(
            self.con,
            "投资金额大于1000且尚未退出的项目",
            [self.source_id],
        )
        self.assertIsNotNone(plan)
        by_column = {item.column: item for item in plan.filters}
        self.assertEqual(by_column["投资金额（万元）"].op, "gt")
        self.assertEqual(by_column["投资金额（万元）"].value, 1000.0)
        self.assertEqual(by_column["目前余额"].op, "gt")
        self.assertEqual(by_column["目前余额"].value, 0.0)


class TestExecution(TestFieldResolution):
    def test_executes_industry_list_without_top_k_loss(self) -> None:
        plan = plan_query(
            self.con,
            "找到信息技术项目，并列示出名称和金额",
            [self.source_id],
        )
        result = execute_plan(self.con, plan)
        self.assertEqual(result.count, 10)
        self.assertEqual(len(result.rows), 10)
        self.assertEqual(result.rows[0]["项目名称"], "31")

    def test_rejects_unknown_column(self) -> None:
        plan = QueryPlan(
            intent="list",
            source_ids=(self.source_id,),
            filters=(QueryFilter("任意 SQL", "eq", "x"),),
            select=("项目名称",),
            sort=(),
            limit=100,
        )
        with self.assertRaises(ValueError):
            execute_plan(self.con, plan)

    def test_values_are_bound_not_interpreted_as_sql(self) -> None:
        plan = QueryPlan(
            intent="list",
            source_ids=(self.source_id,),
            filters=(QueryFilter("项目名称", "eq", "' OR 1=1 --"),),
            select=("项目名称",),
            sort=(),
            limit=100,
        )
        result = execute_plan(self.con, plan)
        self.assertEqual(result.count, 0)


class TestModelPlanning(TestFieldResolution):
    def test_llm_plan_is_validated_before_execution(self) -> None:
        payload = {
            "intent": "list",
            "filters": [{"column": "行业", "op": "eq", "value": "信息技术"}],
            "select": ["项目名称", "投资金额（万元）"],
        }
        with mock.patch.dict(os.environ, {"KB_TABLE_LLM_PLANNER": "1"}), \
                mock.patch.object(table_query.llm, "_chat",
                                  return_value=json.dumps(payload)) as call:
            plan = table_query.plan_query_with_llm(
                self.con, "查一下这种行业的项目", [self.source_id])
        self.assertIsNotNone(plan)
        self.assertEqual(plan.filters[0].column, "行业")
        self.assertEqual(call.call_args.kwargs.get("scope"), "internal")

    def test_llm_sql_text_is_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"KB_TABLE_LLM_PLANNER": "1"}), \
                mock.patch.object(
                    table_query.llm, "_chat",
                    return_value="SELECT * FROM table_records"):
            plan = table_query.plan_query_with_llm(
                self.con, "查项目", [self.source_id])
        self.assertIsNone(plan)


if __name__ == "__main__":
    unittest.main()
