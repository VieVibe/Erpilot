"""Erpilot API：LangGraph 会话、checkpoint 和 SSE 流式审批。

路由：
- GET  /healthz           存活探针
- POST /api/chat/stream   SSE 流式对话
- GET  /api/sessions/{id}/state 会话快照
- POST /api/chat/approve/stream 审批后续段
- POST /api/sessions/{id}/resume/stream 从中断节点继续

启动：
    uv run --package erpilot-api python -m erpilot_api
联调前端：cd apps/web && npm install && npm run dev（vite 把 /api 代理到本服务）
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_core.approval import ApprovalDecision, StreamApprovalGate
from agent_core.demo_tools import DEMO_TOOLS
from agent_core.llm import DEFAULT_MODEL, LLMClient, LLMConfig
from agent_core.prices import cost_of
from agent_core.tools import Tool
from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from erpilot_api.auth import AuthMiddleware, register_auth
from erpilot_api.auth_store import AuthStore
from erpilot_api.checkpoint import open_checkpointer
from erpilot_api.events import encode_event, sse_frame
from erpilot_api.history_routes import register_history_routes
from erpilot_api.modules import (
    BusinessModule,
    BusinessRuntimeFeatures,
    BusinessSessionContext,
    ModuleBindingError,
    _LocalOrderModule,
    validate_module,
)
from erpilot_api.run_store import RunStore
from erpilot_api.service import ChatService, RunFinished, SessionError
from erpilot_api.trace_policy import TracePolicy

DEFAULT_TRACE_DIR = Path("traces")
logger = logging.getLogger(__name__)

_WRITES_ENV = ("1", "true", "yes")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=32000, pattern=r"\S",
                         description="用户本轮输入，最多 32000 字符且不能全为空白")
    session_id: str | None = Field(default=None, min_length=1, max_length=128,
                                   description="缺省则新建会话")


class ApproveRequest(BaseModel):
    """审批决策回填（M4 第 2 周）：pending_id 来自 approval_pending 事件。"""

    pending_id: str = Field(min_length=1, description="待审批请求 id")
    approved: bool = Field(description="true=批准执行，false=拒绝")
    reason: str = Field(default="", max_length=2000,
                        description="拒绝原因（转述给模型与用户）")
    session_id: str | None = Field(default=None, min_length=1, max_length=128)


class ResumeRequest(ApproveRequest):
    session_id: str = Field(min_length=1, max_length=128)


def _resolve_tools(
    tools: Sequence[Tool] | None,
) -> tuple[Sequence[Tool], StreamApprovalGate | None]:
    """工具来源：显式参数 > ERPILOT_TOOLS=mcp（经 MCP 桥查真数据）> demo 假数据。

    mcp 解析在 create_app 时同步完成（此时无运行中的事件循环），失败即抛——
    显式选了真数据而库不存在，带着指引报错好过静默降级。ERPILOT_WRITES=1 时
    写工具进入工具面并挂挂起式审批门（决策经 POST /api/chat/approve 回填）。
    """
    if tools is not None:
        return tools, None
    if os.environ.get("ERPILOT_TOOLS", "").lower() == "mcp":
        from mcp_erp import build_agent_tools

        if os.environ.get("ERPILOT_WRITES", "").lower() in _WRITES_ENV:
            gate = StreamApprovalGate()
            return build_agent_tools(writes=True, approval_gate=gate), gate
        return build_agent_tools(), None
    return list(DEMO_TOOLS), None


def create_app(
    *,
    client_factory: Callable[[], LLMClient] | None = None,
    model: str = DEFAULT_MODEL,
    trace_dir: Path | None = None,
    tools: Sequence[Tool] | None = None,
    approval_gate: StreamApprovalGate | None = None,
    run_store_path: Path | None = None,
    checkpointer=None,
    mutation_reconciler=None,
    approval_ttl_seconds: int | None = None,
    clock=None,
    session_erp_tools=None,
    intent_semantic_settings=None,
    scripted_demo: bool = False,
    persistent_demo: bool = False,
    auth_enabled: bool | None = None,
    auth_store: AuthStore | None = None,
    business_module: BusinessModule | None = None,
    framework_only: bool = False,
    full_trace: bool = False,
) -> FastAPI:
    """应用工厂：测试注入 mock 的 LLMClient 工厂、临时 trace 目录与工具集。"""
    if scripted_demo and client_factory is None:
        raise ValueError("scripted_demo requires an explicit offline client_factory")
    if framework_only and (
        business_module is not None or tools is not None or session_erp_tools is not None
        or mutation_reconciler is not None or scripted_demo
    ):
        raise ValueError("framework_only does not accept a business module or tools")
    if (business_module is not None
            and (tools is not None or session_erp_tools is not None
                 or mutation_reconciler is not None)):
        raise ValueError("business_module owns tool and recovery configuration")
    if (
        not framework_only
        and session_erp_tools is None
        and business_module is None
        and tools is None
        and os.environ.get("ERPILOT_TOOLS", "").lower() == "mcp"
    ):
        from mcp_erp.session_tools import SessionErpTools

        writes = os.environ.get("ERPILOT_WRITES", "").lower() in _WRITES_ENV
        session_erp_tools = asyncio.run(
            SessionErpTools.create(
                writes=writes, gate=approval_gate or (StreamApprovalGate() if writes else None)
            )
        )
    if session_erp_tools is not None:
        from erpilot_api.order_module import create_order_module

        business_module = create_order_module(session_erp_tools)
        session_erp_tools = None
    if business_module is not None:
        validate_module(
            business_module,
            require_target_identity=not isinstance(business_module, _LocalOrderModule),
        )
        resolved_tools = list(business_module.tools)
        env_gate = business_module.approval_gate
        if any(tool.risk is not None for tool in resolved_tools) and approval_gate is None:
            approval_gate = env_gate or StreamApprovalGate()
    elif framework_only:
        resolved_tools, env_gate = [], None
    else:
        resolved_tools, env_gate = _resolve_tools(tools)
    analyzer = business_module.semantic_analyzer if business_module is not None else None
    if getattr(analyzer, "semantic", None) is not None:
        raise ValueError("semantic provider already belongs to an API host; "
                         "create a fresh provider")
    has_write_tools = any(tool.risk is not None for tool in resolved_tools)

    def bind_tools(context):
        try:
            return business_module.tools_for(context)
        except ModuleBindingError as exc:
            logger.error("Tool contract mismatch in module %s: %s", business_module.name, exc)
            raise SessionError(503, "module_contract_mismatch", "业务模块工具契约不匹配") from exc

    def bind_reconciler(context, *, write_access=True):
        try:
            return business_module.reconciler_for(
                context, required=has_write_tools and write_access,
            )
        except ModuleBindingError as exc:
            logger.error("Reconciler contract mismatch in module %s: %s", business_module.name, exc)
            raise SessionError(
                503, "module_contract_mismatch", "业务模块缺少有效的写入对账器"
            ) from exc

    session_binding = None
    if business_module is not None:
        manifest = business_module.manifest()
        instance = os.getenv("ERPILOT_INSTANCE_ID", "").strip() or manifest["name"]
        binding = [instance, manifest["name"], manifest["recovery_version"],
                   manifest["recovery_contract"]]
        if has_write_tools and business_module._target_binding is not None:
            binding.append(business_module._target_binding)
        session_binding = json.dumps(binding, ensure_ascii=False, separators=(",", ":"))
    trace_directory = trace_dir or DEFAULT_TRACE_DIR
    trace_policy = TracePolicy.from_env(full_trace=full_trace)
    service = ChatService(
        client_factory=client_factory or (lambda: LLMClient(LLMConfig.from_env())),
        model=model,
        trace_dir=trace_directory,
        trace_include_content=trace_policy.include_content,
        tools=resolved_tools,
        approval_gate=approval_gate or env_gate,
        checkpointer=checkpointer,
        run_store=RunStore(
            run_store_path or (trace_dir / "runs.db" if trace_dir else Path(
                os.getenv("ERPILOT_RUN_STORE_PATH", "data/runs.db")))
        ),
        mutation_reconciler=mutation_reconciler,
        approval_ttl_seconds=(
            approval_ttl_seconds
            if approval_ttl_seconds is not None
            else int(os.environ.get("ERPILOT_APPROVAL_TTL_SECONDS", "1800"))
        ),
        clock=clock,
        session_tools_factory=(
            (lambda session_id: bind_tools(
                BusinessSessionContext(session_id)
            )) if business_module else None
        ),
        session_reconciler_factory=(
            (lambda session_id: bind_reconciler(
                BusinessSessionContext(session_id)
            )) if business_module else None
        ),
        business_instructions=business_module.instructions if business_module else None,
        session_binding=session_binding,
        trace_sinks=[] if scripted_demo else None,
        loop_config=business_module.runtime_loop_config if business_module else None,
        business_hooks=business_module.runtime_order_hooks if business_module else None,
    )
    if intent_semantic_settings is not None:
        from mcp_erp.intent_semantic import SemanticCoordinator

        if analyzer is None or analyzer.mode != "enforce":
            raise ValueError("semantic proposals require a session ERP provider in enforce mode")
        if model.lower() != intent_semantic_settings.rate.model.lower():
            raise ValueError("API model must match the semantic budget model")
        coordinator = SemanticCoordinator(
            analyzer, intent_semantic_settings, service._client_factory)
        analyzer.semantic = service._intent_semantic = coordinator
        # Let the candidate's own deadline produce its safe fallback before the
        # graph cancels the resolver. Other tools retain the normal deadline.
        semantic_tool = business_module.semantic_tool_name if business_module else None
        if semantic_tool:
            service._loop_config = replace(service._loop_config, tool_timeouts={
                **service._loop_config.tool_timeouts,
                semantic_tool: max(service._loop_config.tool_timeout,
                                   intent_semantic_settings.timeout_seconds + 5),
            })

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with AsyncExitStack() as resources:
                if checkpointer is None:
                    service._checkpointer = await resources.enter_async_context(
                        open_checkpointer(os.environ.get("ERPILOT_CHECKPOINT_DATABASE_URL", ""))
                    )
                if business_module is not None and business_module.lifespan is not None:
                    await resources.enter_async_context(business_module.lifespan())
                await resources.enter_async_context(trace_policy.retention(trace_directory))
                yield
        finally:
            if checkpointer is None:
                service._checkpointer = None
            if service._intent_semantic is not None:
                await service._intent_semantic.aclose()
            if isinstance(service._client, LLMClient):
                await service._client.aclose()

    app = FastAPI(title="Erpilot API", version="0.1.0", lifespan=lifespan)
    app.state.service = service
    app.state.business_module = business_module
    app.state.module_health_check = (
        business_module.health_check if business_module is not None else None
    )
    app.state.run_store = service._run_store
    enabled = (os.getenv("ERPILOT_AUTH", "0") == "1" if auth_enabled is None else auth_enabled)
    auth_store = auth_store or (AuthStore(service._run_store.path) if enabled else None)
    if auth_store is not None:
        if auth_store.path.resolve() != service._run_store.path.resolve():
            raise ValueError("auth and RunStore must share the same SQLite file")
        if business_module is not None:
            def authenticated_context(session_id):
                identity = auth_store.session_identity(session_id)
                if identity is None:
                    return None
                return BusinessSessionContext(
                    session_id=session_id,
                    user_id=identity.user_id,
                    username=identity.username,
                    role=identity.role,
                )

            def authenticated_tools(session_id):
                context = authenticated_context(session_id)
                if context is None:
                    return []
                return auth_store.session_tools(
                    session_id, bind_tools(context)
                )

            def authenticated_reconciler(session_id):
                context = authenticated_context(session_id)
                return None if context is None else bind_reconciler(
                    context, write_access=context.role == "approver",
                )

            service._session_tools_factory = authenticated_tools
            service._session_reconciler_factory = authenticated_reconciler
        else:
            original_factory = service._session_tools_factory or (
                lambda session_id: resolved_tools
            )
            service._session_tools_factory = lambda sid: auth_store.session_tools(
                sid, original_factory(sid)
            )
        app.add_middleware(AuthMiddleware, store=auth_store, service=service)
    app.state.auth_store = auth_store
    register_auth(app, auth_store)

    @app.exception_handler(SessionError)
    async def session_error(request: Request, exc: SessionError):
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": str(exc), "hint": exc.hint}},
        )

    @app.get("/api/sessions/{session_id}/state")
    async def session_state(
        session_id: str, request: Request,
        history_limit: int | None = Query(default=None, ge=1, le=100),
        before_turn: int | None = Query(default=None, ge=0),
    ):
        try:
            return await service.session_state(
                session_id, history_limit=history_limit, before_turn=before_turn,
            )
        except SessionError as exc:
            # A fresh local session may not exist yet; existing/owned sessions fail closed.
            if (auth_store is None and exc.code == "session_not_found"
                    and request.headers.get("X-Erpilot-Allow-Missing") == "1"):
                return Response(status_code=204, headers={"Cache-Control": "no-store"})
            raise

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    if business_module is None and not framework_only:
        from erpilot_api.draft_routes import register_draft_routes
        from erpilot_api.intent_routes import register_intent_routes
        from erpilot_api.operation_routes import register_operation_routes

        register_draft_routes(app, session_erp_tools, service)
        register_intent_routes(app, session_erp_tools, service)
        register_operation_routes(app, service._operations)
    register_history_routes(
        app, service._run_store, authenticated=auth_store is not None,
        session_binding=session_binding,
    )
    capabilities = (business_module.runtime_capabilities if business_module
                    else BusinessRuntimeFeatures())
    module_features = {
        name: value for name, value in asdict(capabilities).items()
        if value is not None and name != "business_approvals_enabled"
    }

    @app.get("/api/runtime")
    def runtime_info(request: Request) -> dict[str, Any]:
        return {
            **({"module": {**business_module.manifest(),
                           "suggestions": business_module.suggestions,
                           **({"connector": dict(business_module.connector_summary)}
                              if business_module.connector_summary is not None else {})}}
               if business_module is not None else {}),
            **getattr(app.state, "semantic_runtime", {}),
            **({"intent_semantic_available": not service._intent_semantic.budget.exhausted}
               if service._intent_semantic is not None else {}),
            "auth_enabled": auth_store is not None,
            **({"scripted_demo": True, "demo_persistent": persistent_demo}
               if scripted_demo else {}),
            "data_source": (
                "unconfigured" if framework_only else
                business_module.data_source if business_module is not None else
                "custom" if tools is not None else "demo"
            ),
            "writes_enabled": has_write_tools and (
                auth_store is None or request.state.identity.role == "approver"),
            "reasoning_enabled": os.environ.get("ERPILOT_THINKING", "").lower() in _WRITES_ENV,
            **module_features,
            **({"intent_semantic_revision_enabled": True}
               if intent_semantic_settings is not None else {}),
            "business_approvals_enabled": (
                capabilities.business_approvals_enabled and has_write_tools
            ),
        }

    async def require_business_module():
        # Keep the legacy error code for API clients.
        raise SessionError(503, "erp_not_configured", "尚未配置业务模块，请设置 ERPILOT_MODULE")

    execution_dependencies = [Depends(require_business_module)] if framework_only else []

    @app.post("/api/chat/stream", dependencies=execution_dependencies)
    async def chat_stream(req: ChatRequest, request: Request) -> EventSourceResponse:
        session_id = req.session_id or (auth_store.new_session(request.state.identity)
                                       if auth_store is not None else uuid4().hex)
        return event_response(session_id, service.stream_run(session_id, req.message))

    @app.post("/api/chat/approve/stream", dependencies=execution_dependencies)
    async def resume_approval(req: ResumeRequest) -> EventSourceResponse:
        release = await service.reserve_resume(req.session_id, req.pending_id)
        return event_response(
            req.session_id,
            service.stream_resume(
                req.session_id,
                req.pending_id,
                req.approved,
                req.reason,
                reserved=True,
            ),
            release,
        )

    @app.post("/api/sessions/{session_id}/resume/stream", dependencies=execution_dependencies)
    async def continue_interrupted_session(session_id: str) -> EventSourceResponse:
        return event_response(session_id, service.stream_retry(session_id))

    @app.post("/api/sessions/{session_id}/cancel", dependencies=execution_dependencies)
    async def cancel_session(
        session_id: str, history_limit: int | None = Query(default=None, ge=1, le=100),
    ) -> dict[str, Any]:
        return await service.cancel_session(session_id, history_limit=history_limit)

    @app.get("/api/runs/{run_id}/events")
    def run_events(run_id: str, after_seq: int = Query(default=0, ge=0)):
        store = service._run_store
        run = store.get_run(run_id, summary_only=True) if store else None
        if run is None:
            raise SessionError(404, "run_not_found", "运行记录不存在")
        service.check_session_binding(run["session_id"])

        def poll(cursor):
            # 先读状态，确保读到终态时也能读到它之前落盘的事件。
            current = store.get_run(run_id, summary_only=True)
            if current is None:
                return [], True
            terminal = current["status"] in {"completed", "failed", "cancelled"}
            return store.read_events(run_id, after_seq=cursor), terminal

        async def replay_and_follow():
            cursor = after_seq
            while True:
                events, terminal = await run_in_threadpool(poll, cursor)
                for event in events:
                    cursor = event["seq"]
                    frame = sse_frame(event["type"], {**event["payload"], "run_id": run_id})
                    frame["id"] = str(cursor)
                    yield frame
                if terminal:
                    return
                await asyncio.sleep(0.25)

        return EventSourceResponse(replay_and_follow())

    def event_response(session_id, stream, release=None, *, execution_mode=None):
        heartbeat_interval = float(os.environ.get("ERPILOT_HEARTBEAT_SECONDS", "10") or 10)

        async def generate() -> AsyncIterator[dict[str, str]]:
            start = {"session_id": session_id, "model": service.model}
            if execution_mode:
                start["execution_mode"] = execution_mode
            yield sse_frame("start", start)
            t0 = time.perf_counter()
            queue: asyncio.Queue[Any] = asyncio.Queue()
            stream_end = object()

            async def produce() -> None:
                # 生产者把流推进到收口，心跳等待不取消底层迭代（设计 5.4）——
                # 反复取消异步迭代会连带取消模型请求或工具调用
                try:
                    async for event in stream:
                        await queue.put(event)
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001 —— 异常转交消费端统一编码
                    await queue.put(exc)
                finally:
                    await queue.put(stream_end)

            producer = asyncio.create_task(produce())
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
                    except TimeoutError:
                        # 心跳只代表连接存活，不代表模型或工具取得进展；不落展示日志
                        yield sse_frame("heartbeat", {"at": datetime.now(UTC).isoformat()})
                        continue
                    if item is stream_end:
                        break
                    if isinstance(item, BaseException):
                        raise item
                    encoded = encode_event(item)
                    if encoded is not None:
                        yield sse_frame(*encoded)
                    if isinstance(item, RunFinished):
                        yield sse_frame(
                            "done",
                            {
                                "steps": item.steps,
                                "completed": item.completed,
                                "usage": asdict(item.usage) if item.usage else None,
                                "cost": cost_of(service.model, item.usage),
                                "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                                "trace": item.trace_path,
                                "run_id": item.run_id,
                            },
                        )
            except SessionError as exc:
                yield sse_frame("error", {"code": exc.code, "message": str(exc)})
            except Exception as exc:
                yield sse_frame("error", {"code": "execution_error", "message": str(exc)})
            finally:
                if not producer.done():
                    producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
                await stream.aclose()
                if release:
                    release()

        return EventSourceResponse(
            generate(), background=BackgroundTask(release) if release else None
        )

    @app.post("/api/chat/approve", dependencies=execution_dependencies)
    async def approve(req: ApproveRequest) -> dict[str, object]:
        """审批决策回填：挂起中的 SSE 流在决策落定后继续推进。"""
        ok = service.respond_approval(
            req.pending_id, ApprovalDecision(approved=req.approved, reason=req.reason)
        )
        return {"ok": ok}  # False = 未知或已决的 pending_id

    if business_module is not None and business_module.install_routes is not None:
        business_module.install_routes(app, service, event_response)

    return app


def __getattr__(name):
    # 保留 uvicorn erpilot_api.main:app；仅导入工厂时不创建默认 RunStore 或发现真实工具。
    if name == "app":
        from erpilot_api.bootstrap import default_app

        app = default_app()
        globals()[name] = app
        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
