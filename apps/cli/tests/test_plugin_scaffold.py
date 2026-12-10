import json
import sys
import tomllib
from contextlib import asynccontextmanager
from types import ModuleType

import httpx2
import pytest
from agent_core.testing import USAGE, chunk, make_client, sse_response, tool_call_chunks
from erpilot_api.bootstrap import build_live_app
from erpilot_api.examples.expense import ExpenseAdapter
from erpilot_api.modules import ENTRY_POINT_GROUP, BusinessSessionContext, load_module
from erpilot_api.plugin import BusinessModule, HttpConnector, Tool
from erpilot_cli.main import app
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel
from typer.testing import CliRunner


def _register_entry_point(directory, distribution, name, target):
    metadata = directory / f"{distribution.replace('-', '_')}-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {distribution}\nVersion: 1.0\n", encoding="utf-8",
    )
    (metadata / "entry_points.txt").write_text(
        f"[{ENTRY_POINT_GROUP}]\n{name} = {target}\n", encoding="utf-8",
    )


def test_plugin_list_detects_conflicts_without_importing_the_candidates(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _register_entry_point(tmp_path, "integration-a", "test-reporting", "missing_a:create_module")
    _register_entry_point(tmp_path, "integration-b", "test-reporting", "missing_b:create_module")
    _register_entry_point(tmp_path, "integration-c", "test-tickets", "missing_c:create_module")
    _register_entry_point(tmp_path, "integration-d", "order-example", "missing_d:create_module")

    runner = CliRunner()
    result = runner.invoke(app, ["plugin", "list", "--json"])
    assert result.exit_code == 0, result.output
    found = {item["distribution"]: item for item in json.loads(result.stdout)["plugins"]}
    assert found["integration-a"] == {
        "name": "test-reporting", "target": "missing_a:create_module",
        "distribution": "integration-a", "version": "1.0", "status": "ambiguous",
    }
    assert found["integration-b"]["status"] == "ambiguous"
    assert found["integration-c"]["status"] == "registered"
    assert found["integration-d"]["status"] == "reserved"

    result = runner.invoke(app, ["plugin", "check", "test-reporting"])
    assert result.exit_code == 1 and "入口重名" in result.output
    result = runner.invoke(app, ["plugin", "check", "order-example"])
    assert result.exit_code == 1 and "保留名称" in result.output


def test_plugin_check_runs_probes_inside_the_module_lifespan(monkeypatch):
    calls = []
    unavailable = False
    active = False

    class ResourceQuery(BaseModel):
        resource_id: str = "demo"

    @asynccontextmanager
    async def lifespan():
        nonlocal active
        active = True
        calls.append("open")
        try:
            yield
        finally:
            active = False
            calls.append("close")

    async def health_check():
        calls.append("health")
        if unavailable:
            raise RuntimeError("private-test-token")

    async def read_tool(args):
        calls.append("read")
        return {"status": "ok"}

    tool = Tool("get_resource", "读取资源", ResourceQuery, read_tool)

    def tools_for(context):
        if context.user_id is None and not active:
            raise RuntimeError("session resources are closed")
        return [tool]

    plugin = ModuleType("lifecycle_test_plugin")
    plugin.create_module = lambda: BusinessModule(
        name="lifecycle-test", title="Lifecycle Test", instructions="Read resources.",
        tools=[tool], for_context=tools_for, lifespan=lifespan, health_check=health_check,
    )
    monkeypatch.setitem(sys.modules, plugin.__name__, plugin)
    runner = CliRunner()
    command = ["plugin", "check", "lifecycle_test_plugin:create_module", "--json"]

    result = runner.invoke(app, command)
    assert result.exit_code == 0 and calls == []

    result = runner.invoke(app, [*command, "--read-tool", "get_resource"])
    assert result.exit_code == 0, result.output
    assert calls == ["open", "read", "close"]

    calls.clear()
    result = runner.invoke(app, [*command, "--health", "--read-tool", "get_resource"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["health"] == "ready"
    assert calls == ["open", "health", "read", "close"]

    calls.clear()
    unavailable = True
    result = runner.invoke(app, [*command, "--health", "--read-tool", "get_resource"])
    assert result.exit_code == 1
    assert "就绪检查失败" in result.output and "private-test-token" not in result.output
    assert calls == ["open", "health", "close"]


def test_plugin_check_validates_generated_plugin_without_model(tmp_path, monkeypatch):
    runner = CliRunner()
    result = runner.invoke(app, ["plugin", "init", "check-ticket", "-o", str(tmp_path)])
    assert result.exit_code == 0, result.output
    monkeypatch.syspath_prepend(str(tmp_path / "check-ticket" / "src"))
    command = ["plugin", "check", "erpilot_plugin_check_ticket:create_module"]
    result = runner.invoke(app, command)
    assert result.exit_code == 0, result.output
    assert "get_ticket" in result.output
    result = runner.invoke(app, [*command, "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["module"]["name"] == "check-ticket"
    assert report["module"]["version"] == "0.1.0"
    assert report["module"]["api_version"] == 1
    assert len(report["module"]["contract"]) == 64
    assert report["tools"] == [{"name": "get_ticket", "risk": None}]
    assert report["read_tool"] is None
    result = runner.invoke(app, [
        *command, "--read-tool", "get_ticket", "--args", '{"ticket_id":"DEMO-001"}',
    ])
    assert result.exit_code == 0, result.output
    assert "get_ticket" in result.output
    result = runner.invoke(app, [
        *command, "--json", "--read-tool", "get_ticket", "--args", '{"ticket_id":"DEMO-001"}',
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["read_tool"] == "get_ticket"
    result = runner.invoke(app, [*command, "--read-tool", "get_ticket", "--args", "{}"])
    assert result.exit_code == 1, result.output
    result = runner.invoke(app, [*command, "--health", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["health"] == "not_configured"


def test_plugin_check_refuses_installed_write_tool(monkeypatch):
    monkeypatch.setenv("ERPILOT_WRITES", "1")
    monkeypatch.setenv("ERPILOT_EXPENSE_URL", "http://127.0.0.1:8011")
    monkeypatch.delenv("ERPILOT_EXPENSE_SERVICE_TOKEN", raising=False)

    async def unexpected_write(*args):
        pytest.fail("plugin check executed a write tool")

    def unexpected_lifespan(*args):
        pytest.fail("plugin check opened connector resources for a write tool")

    monkeypatch.setattr(ExpenseAdapter, "submit", unexpected_write)
    monkeypatch.setattr(HttpConnector, "lifespan", unexpected_lifespan)
    command = ["plugin", "check", "expense-example"]
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 0, result.output
    assert "submit_expense (write)" in result.output
    result = CliRunner().invoke(app, [
        *command, "--read-tool", "submit_expense", "--args",
        '{"purpose":"demo","amount_cents":123,"client_token":"test"}',
    ])
    assert result.exit_code == 1, result.output
    assert "只读工具" in result.output


async def test_generated_ticketing_plugin_runs_through_live_api(tmp_path, monkeypatch):
    args = ["plugin", "init", "acme-ticketing", "--output", str(tmp_path)]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output

    target = tmp_path / "acme-ticketing"
    project = tomllib.loads((target / "pyproject.toml").read_text(encoding="utf-8"))
    spec = project["project"]["entry-points"][ENTRY_POINT_GROUP]["acme-ticketing"]
    assert spec == "erpilot_plugin_acme_ticketing:create_module"
    monkeypatch.syspath_prepend(str(target / "src"))
    monkeypatch.syspath_prepend(str(tmp_path))
    _register_entry_point(tmp_path, project["project"]["name"], "acme-ticketing", spec)
    module = await load_module("acme-ticketing")
    tool, = module.tools_for(BusinessSessionContext("session"))
    assert tool.risk is None
    missing = await tool.handler(tool.params_model(ticket_id="MISSING"))
    assert missing["status"] == "not_found"

    def ticket_llm(request):
        message = json.loads(request.content)["messages"][-1]
        if message["role"] == "tool":
            assert json.loads(message["content"]) == {
                "status": "found", "ticket_id": "DEMO-001",
                "subject": "示例工单", "ticket_status": "处理中",
            }
            return sse_response([chunk(delta={"content": "工单正在处理中"}), chunk(usage=USAGE)])
        return sse_response(tool_call_chunks(
            "ticket-query", "get_ticket", '{"ticket_id":"DEMO-001"}',
        ))

    monkeypatch.setenv("ERPILOT_MODULE", "acme-ticketing")
    model = make_client(ticket_llm, max_retries=0)
    host = await build_live_app(
        config=model.config, client_factory=lambda: model, auth_enabled=False,
        run_store_path=tmp_path / "runs.db", trace_dir=tmp_path / "traces",
        checkpointer=InMemorySaver(),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(host), base_url="http://host",
    ) as client:
        runtime = (await client.get("/api/runtime")).json()
        assert runtime["module"]["name"] == "acme-ticketing"
        assert not runtime["drafts_enabled"] and not runtime["writes_enabled"]
        response = await client.post("/api/chat/stream", json={"message": "查询工单 DEMO-001"})
        assert response.status_code == 200, response.text
        assert "工单正在处理中" in response.text and "event: done" in response.text

    readme = target / "README.md"
    readme.write_text("local edits", encoding="utf-8")
    assert runner.invoke(app, args).exit_code == 1
    assert readme.read_text(encoding="utf-8") == "local edits"


@pytest.mark.parametrize("name", ["../outside", "Acme_ERP", "expense-example", "order-example"])
def test_scaffold_rejects_invalid_or_reserved_names(tmp_path, name):
    result = CliRunner().invoke(app, ["plugin", "init", name, "-o", str(tmp_path)])
    assert result.exit_code == 2
    assert list(tmp_path.iterdir()) == []
