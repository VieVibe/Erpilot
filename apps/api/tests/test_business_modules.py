import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import httpx2
import pytest
from agent_core.events import ApprovalPending
from agent_core.llm import LLMConfig
from agent_core.runtime_config import LoopConfig
from agent_core.testing import USAGE, chunk, make_client, sse_response, tool_call_chunks
from agent_core.tools import Tool
from erpilot_api.auth_store import AuthStore
from erpilot_api.bootstrap import build_live_app
from erpilot_api.connectors import HttpConnectorConfig
from erpilot_api.events import encode_event
from erpilot_api.examples.expense import ExpenseInput, create_module
from erpilot_api.examples.expense_backend import create_app as backend_app
from erpilot_api.main import create_app
from erpilot_api.modules import (
    BusinessModule,
    BusinessRuntimeFeatures,
    BusinessSessionContext,
    load_module,
)
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel


async def test_connector_client_uses_configured_auth_without_following_redirects():
    seen = []

    def respond(request):
        seen.append(request)
        return httpx2.Response(302, headers={"Location": "https://other.example.test"})

    config = HttpConnectorConfig("https://erp.example.test/api", service_token="example")
    async with config.client(
        raw_authorization=True, transport=httpx2.MockTransport(respond),
    ) as client:
        response = await client.get("products")

    assert response.status_code == 302
    request, = seen
    assert str(request.url) == "https://erp.example.test/api/products"
    assert request.headers["Authorization"] == "example"


async def test_host_reuses_connector_without_sharing_identity_or_cookies(tmp_path, monkeypatch):
    created = []
    original = HttpConnectorConfig.client

    def create_client(self, *args, **kwargs):
        client = original(self, *args, **kwargs)
        created.append(client)
        return client

    seen = []

    def respond(request):
        seen.append(request)
        return httpx2.Response(404, headers={"Set-Cookie": "upstream=private; Path=/"})

    monkeypatch.setattr(HttpConnectorConfig, "client", create_client)
    module = create_module(transport=httpx2.MockTransport(respond))
    host = create_app(
        business_module=module, checkpointer=InMemorySaver(), auth_enabled=False,
        run_store_path=tmp_path / "runs.db", trace_dir=tmp_path / "traces",
    )
    async with host.router.lifespan_context(host):
        for actor in ("alice", "bob"):
            context = BusinessSessionContext(actor, user_id=actor)
            adapter = module.reconciler_for(context)
            assert (await adapter.lookup("submit_expense", {}, actor)).status == "absent"
        with pytest.raises(ValueError, match="relative upstream path"):
            await adapter.request("GET", "https://other.example.test")
        with pytest.raises(ValueError, match="cannot follow redirects"):
            await adapter.request("GET", "expenses", follow_redirects=True)
        assert len(created) == 1 and not created[0].is_closed
    assert created[0].is_closed
    assert [request.headers["X-Erpilot-User-Id"] for request in seen] == ["alice", "bob"]
    assert all("Cookie" not in request.headers for request in seen)


def test_connector_error_categories_do_not_use_request_or_response_content():
    from erpilot_api.connectors import classify_http_error

    assert classify_http_error(httpx2.ReadTimeout("private")) == "timeout"
    assert classify_http_error(httpx2.ConnectError("private")) == "transport"
    request = httpx2.Request("GET", "https://erp.example.test")
    response = httpx2.Response(429, request=request, text="private")
    with pytest.raises(httpx2.HTTPStatusError) as error:
        response.raise_for_status()
    assert classify_http_error(error.value) == "rate_limited"
    assert classify_http_error(ValueError("private")) is None


def expense_llm(request):
    messages = json.loads(request.content)["messages"]
    if messages[-1]["role"] == "tool":
        return sse_response([chunk(delta={"content": "处理结果已返回"}), chunk(usage=USAGE)])
    return sse_response(tool_call_chunks(
        "expense-write", "submit_expense", '{"purpose":"客户拜访","amount_cents":3800}',
    ))


async def test_other_module_or_instance_cannot_resume_and_original_can(tmp_path, monkeypatch):
    transport = httpx2.ASGITransport(backend_app(tmp_path / "expenses.db"))
    saver = InMemorySaver()
    module = create_module(writes=True, transport=transport)

    def host(selected=module, database="runs.db", checkpointer=saver):
        return create_app(
            business_module=selected, client_factory=lambda: make_client(expense_llm),
            trace_dir=tmp_path / "trace", checkpointer=checkpointer,
            run_store_path=tmp_path / database, auth_enabled=False,
        )

    monkeypatch.setenv("ERPILOT_INSTANCE_ID", "erp-a")
    original = host()
    stream = original.state.service.stream_run("shared", "submit expense")
    async for event in stream:
        if isinstance(event, ApprovalPending):
            await stream.aclose()
            pending = event
            break
    body = {"session_id": "shared", "pending_id": pending.pending_id, "approved": True}
    token, arguments = pending.arguments["client_token"], pending.arguments
    reconciler = module.reconciler("shared")

    def describe(tools):
        return [replace(tool, description=tool.description + "（文案更新）") for tool in tools]

    edited = replace(
        module, tools=describe(module.tools), version="1.1.0", recovery_version=module.version,
        for_context=lambda context: describe(module.tools_for(context)),
    )
    changed = (
        host(replace(module, name="other-module")),
        host(replace(module, version="2")),
        host(edited),
        host(create_module(writes=False, transport=transport)),
        host(replace(module, name="other-module"), database="other-runs.db"),
    )
    monkeypatch.setenv("ERPILOT_INSTANCE_ID", "erp-b")
    for app in (*changed, host()):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app), base_url="http://host",
        ) as client:
            assert (await client.get("/api/sessions")).json()["items"] == []
            result = await client.post("/api/chat/approve/stream", json=body)
            assert result.status_code == 409
            assert result.json()["error"]["code"] == "module_binding_mismatch"
    assert (await reconciler.lookup("submit_expense", arguments, token)).status == "absent"

    monkeypatch.setenv("ERPILOT_INSTANCE_ID", "erp-a")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(host(checkpointer=InMemorySaver())),
        base_url="http://host",
    ) as client:
        result = await client.post("/api/chat/approve/stream", json=body)
        assert result.status_code == 409
        assert result.json()["error"]["code"] == "module_checkpoint_missing"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(
            host(replace(edited, recovery_descriptions={
                tool.name: tool.description for tool in module.tools
            })),
        ), base_url="http://host",
    ) as client:
        result = await client.post("/api/chat/approve/stream", json=body)
        assert result.status_code == 200 and "event: done" in result.text
    assert (await reconciler.lookup("submit_expense", arguments, token)).status == "found"


@pytest.mark.parametrize(("instance_id", "legacy_manifest"), [
    (None, False), ("test-gateway", False), ("test-gateway", True),
])
async def test_expense_approval_cannot_move_to_another_target(
    tmp_path, monkeypatch, instance_id, legacy_manifest,
):
    if instance_id is None:
        monkeypatch.delenv("ERPILOT_INSTANCE_ID", raising=False)
    else:
        monkeypatch.setenv("ERPILOT_INSTANCE_ID", instance_id)
    if legacy_manifest:
        manifest = BusinessModule.manifest

        def legacy_summary(module):
            summary = manifest(module)
            summary.pop("target_binding", None)
            return summary

        monkeypatch.setattr(BusinessModule, "manifest", legacy_summary)
    saver = InMemorySaver()

    def host(name):
        module = create_module(
            base_url=f"http://127.0.0.1/{name}", writes=True,
            transport=httpx2.ASGITransport(backend_app(tmp_path / f"{name}.db")),
        )
        return create_app(
            business_module=module, checkpointer=saver, auth_enabled=False,
            run_store_path=tmp_path / "runs.db", trace_dir=tmp_path / "trace",
            client_factory=lambda: make_client(expense_llm),
        )

    original = host("original")
    stream = original.state.service.stream_run("shared", "submit expense")
    async for event in stream:
        if isinstance(event, ApprovalPending):
            pending = event
            await stream.aclose()
            break

    switched = host("switched")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(switched), base_url="http://host",
    ) as client:
        response = await client.post("/api/chat/approve/stream", json={
            "session_id": "shared", "pending_id": pending.pending_id, "approved": True,
        })
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "module_binding_mismatch"
    for app in (original, switched):
        adapter = app.state.business_module.reconciler("shared")
        result = await adapter.lookup(
            "submit_expense", pending.arguments, pending.arguments["client_token"],
        )
        assert result.status == "absent"


def test_http_target_identity_is_stable_during_credential_rotation():
    original = create_module(base_url="https://example.test/erp/", service_token="original")
    rotated = create_module(base_url="https://example.test/erp", service_token="rotated")
    other = create_module(base_url="https://example.test/other", service_token="rotated")

    digest = original.manifest()["target_binding"]
    assert digest == rotated.manifest()["target_binding"]
    assert digest != other.manifest()["target_binding"]
    assert len(digest) == 64
    assert "example.test" not in json.dumps(original.manifest())


def test_declared_target_identity_preserves_opaque_ids():
    backend = create_module(writes=True)
    first = replace(backend, target_identity="org")
    second = replace(backend, target_identity="org ")
    assert first.manifest()["target_binding"] != second.manifest()["target_binding"]


@pytest.mark.parametrize("same_run_store", [True, False])
async def test_pending_approval_without_target_binding_cannot_resume(
    tmp_path, same_run_store,
):
    saver = InMemorySaver()
    module = create_module(
        writes=True, transport=httpx2.ASGITransport(backend_app(tmp_path / "expenses.db")),
    )

    def host(database):
        return create_app(
            business_module=module, checkpointer=saver, auth_enabled=False,
            run_store_path=tmp_path / database, trace_dir=tmp_path / "trace",
            client_factory=lambda: make_client(expense_llm),
        )

    previous = host("first.db")
    service = previous.state.service
    parts = json.loads(service._session_binding)
    service._session_binding = json.dumps(parts[:4], separators=(",", ":"))
    stream = service.stream_run("legacy", "submit expense")
    async for event in stream:
        if isinstance(event, ApprovalPending):
            pending = event
            await stream.aclose()
            break

    current = host("first.db" if same_run_store else "second.db")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(current), base_url="http://host",
    ) as client:
        response = await client.post("/api/chat/approve/stream", json={
            "session_id": "legacy", "pending_id": pending.pending_id, "approved": True,
        })
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "module_binding_mismatch"


async def test_external_writes_require_a_target_identity(monkeypatch):
    module = replace(create_module(writes=True), target_identity=None)
    point = SimpleNamespace(name="test-expense", load=lambda: lambda: module)
    monkeypatch.setattr("erpilot_api.modules.entry_points", lambda **kwargs: [point])
    with pytest.raises(ValueError, match="target_identity"):
        await load_module("test-expense")


def test_embedded_write_module_with_hooks_still_requires_target_identity(tmp_path):
    module = replace(create_module(writes=True), target_identity=None, order_hooks=object())
    with pytest.raises(ValueError, match="target_identity"):
        create_app(business_module=module, trace_dir=tmp_path, checkpointer=InMemorySaver())


async def test_unbound_legacy_history_can_be_viewed_but_cannot_run_a_plugin(tmp_path):
    saver = InMemorySaver()
    legacy = create_app(
        tools=[], checkpointer=saver, trace_dir=tmp_path, auth_enabled=False,
        client_factory=lambda: make_client(
            lambda _: sse_response([chunk(delta={"content": "legacy history"})]),
        ),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(legacy), base_url="http://host",
    ) as client:
        response = await client.post(
            "/api/chat/stream", json={"session_id": "legacy", "message": "history"},
        )
        assert "event: done" in response.text
    current = create_app(
        business_module=create_module(writes=False), checkpointer=saver, trace_dir=tmp_path,
        auth_enabled=False, client_factory=lambda: pytest.fail("legacy execution reached model"),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(current), base_url="http://host",
    ) as client:
        state = await client.get("/api/sessions/legacy/state")
        assert state.status_code == 200 and "legacy history" in state.text
        response = await client.post(
            "/api/chat/stream", json={"session_id": "legacy", "message": "continue"},
        )
        assert "legacy_session_binding_missing" in response.text


@pytest.mark.parametrize("approved", [True, False])
async def test_module_approval_http_restart_and_session_isolation(tmp_path, approved):
    transport = httpx2.ASGITransport(backend_app(tmp_path / "expenses.db"))
    saver = InMemorySaver()

    def host():
        return create_app(
            business_module=create_module(writes=True, transport=transport),
            client_factory=lambda: make_client(expense_llm),
            trace_dir=tmp_path / "trace", checkpointer=saver,
        )

    app = host()
    assert "订单" not in app.state.service._system_prompt()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://host",
    ) as client:
        runtime = (await client.get("/api/runtime")).json()
        assert runtime["module"]["name"] == "expense-example"
        assert runtime["module"]["connector"] == {
            "scheme": "http", "authenticated": False,
            "verify_tls": True, "timeout_seconds": 10.0,
        }
        assert not runtime["drafts_enabled"]
        assert runtime["writes_enabled"]
        assert not any("order-drafts" in route.path for route in app.routes)
        stream = app.state.service.stream_run("s1", "报销客户拜访交通费38元")
        async for event in stream:
            if isinstance(event, ApprovalPending):
                await stream.aclose()
                break
        state = (await client.get("/api/sessions/s1/state")).json()
        pending = state["pending_approvals"][0]
        assert pending["presentation"] == {
            "title": "提交报销申请",
            "summary": "向报销系统提交申请，后续审批由该系统负责。",
            "fields": [
                {"label": "用途", "value": "客户拜访"},
                {"label": "金额（分）", "value": 3800},
            ],
        }
        assert encode_event(event)[1]["presentation"] == pending["presentation"]

    module = app.state.business_module
    reconciler = module.reconciler("s1")
    token, arguments = pending["arguments"]["client_token"], pending["arguments"]
    assert (await reconciler.lookup("submit_expense", arguments, token)).status == "absent"
    # Reconstruct the host while the persisted graph is waiting for confirmation.
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(host()), base_url="http://host",
    ) as client:
        result = await client.post("/api/chat/approve/stream", json={
            "session_id": "s1", "pending_id": pending["pending_id"], "approved": approved,
        })
        assert result.status_code == 200 and "event: done" in result.text
        replay = await client.post("/api/chat/approve/stream", json={
            "session_id": "s1", "pending_id": pending["pending_id"], "approved": True,
        })
        assert replay.status_code == 409
    lookup = await reconciler.lookup("submit_expense", arguments, token)
    assert lookup.status == ("found" if approved else "absent")
    if approved:
        repeated = await reconciler.submit(ExpenseInput(**arguments))
        assert repeated == lookup.result
        assert repeated["status"] == "pending_erp_approval"
        conflict = {**arguments, "amount_cents": 3900}
        assert (await reconciler.lookup("submit_expense", conflict, token)).status == "conflict"
        with pytest.raises(httpx2.HTTPStatusError):
            await reconciler.submit(ExpenseInput(**conflict))
    other = module.reconciler("s2")
    assert (await other.lookup("submit_expense", arguments, token)).status == "absent"
    other_actor = module.reconciler_for(BusinessSessionContext(
        "s1", user_id="another-user", username="other", role="approver",
    ))
    assert (await other_actor.lookup(
        "submit_expense", arguments, token,
    )).status == "absent"


async def test_authenticated_module_receives_verified_identity_and_fails_closed(tmp_path):
    class ReadArgs(BaseModel):
        value: str

    class WriteArgs(BaseModel):
        value: str
        client_token: str | None = None

    async def handler(args):
        return args.model_dump()

    class Reconciler:
        def __init__(self, context):
            self.context = context

        async def lookup(self, tool_name, arguments, client_token):
            return None

    read = Tool("read", "read", ReadArgs, handler)
    write = Tool("write", "write", WriteArgs, handler, risk="single_confirm")
    contexts = []

    def tools_for(context):
        contexts.append(context)
        return [read, write]

    module = BusinessModule(
        name="identity", title="Identity", instructions="Test identity binding.",
        target_identity="test-identity-backend",
        tools=[read, write], for_context=tools_for, reconciler_for_context=Reconciler,
    )
    database = tmp_path / "runs.db"
    auth = AuthStore(database)
    approver = auth.add_user("approver-user", "correct horse battery", "approver")
    operator = auth.add_user("operator-user", "correct horse staple!", "operator")
    approver_session = auth.new_session(approver)
    operator_session = auth.new_session(operator)
    app = create_app(
        business_module=module, auth_store=auth, run_store_path=database,
        trace_dir=tmp_path / "trace", checkpointer=InMemorySaver(),
    )
    contexts.clear()  # Ignore startup contract validation.

    assert [tool.name for tool in app.state.service._session_tools_factory(
        approver_session
    )] == ["read", "write"]
    assert contexts[-1] == BusinessSessionContext(
        approver_session, approver.user_id, approver.username, approver.role,
    )
    assert [tool.name for tool in app.state.service._session_tools_factory(
        operator_session
    )] == ["read"]
    reconciler = app.state.service._session_reconciler_factory(approver_session)
    assert reconciler.context == BusinessSessionContext(
        approver_session, approver.user_id, approver.username, approver.role,
    )

    auth.disable_user(approver.username)
    assert app.state.service._session_tools_factory(approver_session) == []
    assert app.state.service._session_reconciler_factory(approver_session) is None
    assert app.state.service._session_tools_factory("unknown-session") == []


async def test_module_startup_ignores_erp_database_and_uses_readonly_default(tmp_path, monkeypatch):
    monkeypatch.setenv("ERPILOT_MODULE", "erpilot_api.examples.expense:create_module")
    monkeypatch.setenv("ERPILOT_TOOLS", "mcp")
    monkeypatch.setenv("ERPILOT_WRITES", "0")
    app = await build_live_app(
        config=LLMConfig(api_key="test", model="test", base_url="http://model"),
        database=tmp_path / "missing.db", trace_dir=tmp_path,
        checkpointer=InMemorySaver(),
    )
    assert [tool.name for tool in app.state.service._tools] == ["get_expense"]
    assert app.state.service._drafts is None
    assert not (tmp_path / "missing.db").exists()
    with pytest.raises(ValueError, match="not installed"):
        await load_module("bad-spec")
    with pytest.raises(ModuleNotFoundError):
        await load_module("missing_company_plugin:create")


async def test_remote_failure_stays_unknown(tmp_path):
    def unavailable(request):
        return httpx2.Response(503)

    module = create_module(writes=True, transport=httpx2.MockTransport(unavailable))
    with pytest.raises(httpx2.HTTPStatusError):
        await module.reconciler("s1").lookup(
            "submit_expense", {"purpose": "travel", "amount_cents": 100}, "token",
        )


async def test_http_connector_credentials_identity_and_health_are_safe(tmp_path):
    config = HttpConnectorConfig(
        "http://127.0.0.1/", service_token="test-service-secret", timeout_seconds=2,
    )
    context = BusinessSessionContext(
        "s1", user_id="user-1", username="operator-one", role="operator",
    )
    headers = config.headers(context)
    assert config.base_url == "http://127.0.0.1"
    assert headers["Authorization"] == "Bearer test-service-secret"
    assert headers["X-Erpilot-User-Id"] == "user-1"
    assert headers["X-Erpilot-Role"] == "operator"
    assert "test-service-secret" not in repr(config)
    assert "test-service-secret" not in json.dumps(config.public_summary())
    with pytest.raises(ValueError, match="require HTTPS"):
        HttpConnectorConfig("http://erp.example.test", service_token="secret")

    transport = httpx2.ASGITransport(backend_app(
        tmp_path / "secured-expenses.db", service_token="test-service-secret",
    ))
    module = create_module(config=config, writes=False, transport=transport)
    await module.health_check()
    app = create_app(
        business_module=module, client_factory=lambda: make_client(expense_llm),
        trace_dir=tmp_path / "trace", checkpointer=InMemorySaver(),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://host",
    ) as client:
        runtime = await client.get("/api/runtime")
    assert runtime.status_code == 200
    assert runtime.json()["module"]["connector"]["authenticated"] is True
    assert "test-service-secret" not in runtime.text

    invalid = create_module(
        config=HttpConnectorConfig(
            "http://127.0.0.1", service_token="wrong-service-secret",
        ),
        writes=False,
        transport=transport,
    )
    with pytest.raises(httpx2.HTTPStatusError):
        await invalid.health_check()


def test_http_connector_environment_parsing(monkeypatch):
    monkeypatch.setenv("COMPANY_ERP_URL", "https://erp.example.test/api/")
    monkeypatch.setenv("COMPANY_ERP_SERVICE_TOKEN", "server-token")
    monkeypatch.setenv("COMPANY_ERP_TIMEOUT", "7.5")
    monkeypatch.setenv("COMPANY_ERP_VERIFY_TLS", "0")
    config = HttpConnectorConfig.from_env("COMPANY_ERP")
    assert config.base_url == "https://erp.example.test/api"
    assert config.timeout_seconds == 7.5
    assert config.verify_tls is False
    assert config.public_summary()["authenticated"] is True

    monkeypatch.setenv("COMPANY_ERP_VERIFY_TLS", "sometimes")
    with pytest.raises(ValueError, match="COMPANY_ERP_VERIFY_TLS"):
        HttpConnectorConfig.from_env("COMPANY_ERP")


async def test_installed_plugin_entry_point_and_contract_validation(monkeypatch):
    module = create_module(writes=False, transport=httpx2.MockTransport(
        lambda request: httpx2.Response(404)
    ))
    point = SimpleNamespace(name="expense", load=lambda: lambda: module)
    monkeypatch.setattr("erpilot_api.modules.entry_points", lambda **kwargs: [point])
    loaded = await load_module("expense")
    assert loaded is module
    assert loaded.manifest()["contract"] == module.manifest()["contract"]


def test_plugin_api_version_is_separate_from_module_version():
    from erpilot_api.plugin import PLUGIN_API_VERSION

    module = create_module()
    assert module.manifest()["api_version"] == PLUGIN_API_VERSION
    assert replace(module, version="99.0").manifest()["api_version"] == PLUGIN_API_VERSION
    with pytest.raises(ValueError, match="unsupported plugin API version"):
        create_app(business_module=replace(module, api_version=PLUGIN_API_VERSION + 1))


async def test_module_rejects_session_schema_drift_and_unreconciled_writes(tmp_path):
    class ReadArgs(BaseModel):
        value: str

    class ChangedArgs(BaseModel):
        value: int

    class WriteArgs(BaseModel):
        value: str
        client_token: str | None = None

    async def handler(args):
        return args.model_dump()

    read = Tool("read", "read", ReadArgs, handler)
    changed = Tool("read", "read", ChangedArgs, handler)
    drifting = BusinessModule(
        name="drifting", title="Drifting", instructions="Read values.", tools=[read],
        for_session=lambda session_id: [changed],
    )
    with pytest.raises(ValueError, match="preserve tool names"):
        create_app(business_module=drifting, trace_dir=tmp_path,
                   checkpointer=InMemorySaver())

    write = Tool("write", "write", WriteArgs, handler, risk="single_confirm")
    unreconciled = BusinessModule(
        name="unsafe", title="Unsafe", instructions="Write values.", tools=[write],
        for_session=lambda session_id: [write],
    )
    with pytest.raises(ValueError, match="must provide a reconciler"):
        create_app(business_module=unreconciled, trace_dir=tmp_path,
                   checkpointer=InMemorySaver())


def test_typed_options_preserve_supported_legacy_options_and_reject_host_overrides(tmp_path):
    module = create_module(writes=False)
    config = LoopConfig(max_steps=4)
    configured = replace(
        module, loop_config=config, features=BusinessRuntimeFeatures(intent_preview_enabled=False),
    )
    app = create_app(
        business_module=configured, trace_dir=tmp_path, checkpointer=InMemorySaver(),
    )
    assert app.state.service._loop_config is config
    assert configured.manifest()["contract"] == module.manifest()["contract"]
    legacy = replace(
        module, service_options={"loop_config": config}, runtime_features={"drafts_enabled": True},
    )
    assert legacy.runtime_loop_config is config
    assert legacy.runtime_capabilities.drafts_enabled
    with pytest.raises(ValueError, match="unsupported service_options"):
        replace(module, service_options={"trace_sinks": []})
    with pytest.raises(ValueError, match="unsupported runtime_features"):
        replace(module, runtime_features={"auth_enabled": False})
    with pytest.raises(ValueError, match="configure loop_config once"):
        replace(legacy, loop_config=config)


@pytest.mark.parametrize("change", ["risk", "schema", "invalid_schema", "duplicate", "retry"])
async def test_actual_operator_binding_cannot_drift_from_startup_catalog(tmp_path, change):
    class ChangedArgs(BaseModel):
        other_value: int

    module = create_module(writes=True)
    declared = module.tools

    def bind(context):
        tools = list(module.tools_for(context))
        if context.role != "operator":
            return tools
        write, = [tool for tool in tools if tool.risk is not None]
        if change == "duplicate":
            return [*tools, write]
        changes = {
            "risk": {"risk": None},
            "schema": {"params_model": ChangedArgs},
            "invalid_schema": {"params_model": BaseModel},
            "retry": {"retry_safe": not write.retry_safe},
        }
        return [replace(tool, **changes[change]) if tool is write else tool for tool in tools]

    database = tmp_path / "runs.db"
    auth = AuthStore(database)
    operator = auth.add_user("operator-test", "test password for operator", "operator")
    app = create_app(
        business_module=replace(module, tools=declared, for_context=bind),
        auth_store=auth, run_store_path=database, trace_dir=tmp_path,
        checkpointer=InMemorySaver(),
        client_factory=lambda: pytest.fail("drifted tool reached the model"),
    )
    session_id = auth.new_session(operator)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://host",
    ) as client:
        login = await client.post("/api/auth/login", json={
            "username": operator.username, "password": "test password for operator",
        })
        assert login.status_code == 200
        result = await client.post(
            "/api/chat/stream",
            json={"session_id": session_id, "message": "query ERP"},
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )
        assert "module_contract_mismatch" in result.text
        assert "event: done" not in result.text
        assert app.state.run_store.latest_run(session_id) is None


async def test_missing_session_reconciler_blocks_pending_approval(tmp_path):
    transport = httpx2.ASGITransport(backend_app(tmp_path / "expenses.db"))
    saver = InMemorySaver()
    module = create_module(writes=True, transport=transport)

    def host(selected):
        return create_app(
            business_module=selected, client_factory=lambda: make_client(expense_llm),
            trace_dir=tmp_path, checkpointer=saver, auth_enabled=False,
        )

    stream = host(module).state.service.stream_run("pending", "submit expense")
    async for event in stream:
        if isinstance(event, ApprovalPending):
            await stream.aclose()
            pending = event
            break

    def reconcile(context):
        return None if context.session_id == "pending" else module.reconciler_for(context)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(host(replace(module, reconciler_for_context=reconcile))),
        base_url="http://host",
    ) as client:
        response = await client.post("/api/chat/approve/stream", json={
            "session_id": "pending", "pending_id": pending.pending_id, "approved": True,
        })
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "module_contract_mismatch"
    lookup = await module.reconciler("pending").lookup(
        "submit_expense", pending.arguments, pending.arguments["client_token"],
    )
    assert lookup.status == "absent"


async def test_committed_write_with_lost_response_recovers_from_backend(tmp_path):
    path = tmp_path / "expenses.db"
    backend = httpx2.ASGITransport(backend_app(path))

    class LostResponse(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            response = await backend.handle_async_request(request)
            if request.method == "POST":
                await response.aclose()
                raise httpx2.ReadError("connection lost after commit", request=request)
            return response

    args = ExpenseInput(purpose="travel", amount_cents=100, client_token="stable-token")
    module = create_module(writes=True, transport=LostResponse())
    with pytest.raises(httpx2.ReadError):
        await module.reconciler("s1").submit(args)
    # Reopen the independent backend database and reconstruct the adapter.
    restarted = create_module(writes=True, transport=httpx2.ASGITransport(backend_app(path)))
    adapter = restarted.reconciler("s1")
    recovered = await adapter.lookup("submit_expense", args.model_dump(), args.client_token)
    assert recovered.status == "found"
    assert await adapter.submit(args) == recovered.result


async def test_external_write_contract_against_expense_adapter(tmp_path):
    from erpilot_api.plugin_testing import assert_write_tool_contract

    transport = httpx2.ASGITransport(backend_app(tmp_path / "contract-expenses.db"))
    module = create_module(writes=True, transport=transport)
    await assert_write_tool_contract(
        module,
        context=BusinessSessionContext("expense-contract"),
        tool_name="submit_expense",
        arguments={"purpose": "travel", "amount_cents": 100},
        conflicting_arguments={"purpose": "travel", "amount_cents": 200},
    )


async def test_expense_backend_migrates_legacy_session_records(tmp_path):
    path = tmp_path / "expenses.db"
    legacy = {
        "expense_id": "legacy-expense", "purpose": "travel", "amount_cents": 100,
        "client_token": "legacy-token", "status": "pending_erp_approval",
    }
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE expenses (session_id TEXT, token TEXT, payload TEXT NOT NULL, "
            "PRIMARY KEY (session_id, token))"
        )
        connection.execute(
            "INSERT INTO expenses VALUES (?, ?, ?)",
            ("s1", "legacy-token", json.dumps(legacy)),
        )

    module = create_module(
        writes=True, transport=httpx2.ASGITransport(backend_app(path)),
    )
    result = await module.reconciler("s1").query(
        SimpleNamespace(client_token="legacy-token")
    )
    assert result == legacy
    with sqlite3.connect(path) as connection:
        columns = [row[1] for row in connection.execute(
            "PRAGMA table_info(expenses)"
        ).fetchall()]
    assert columns == ["actor_id", "session_id", "token", "payload"]
