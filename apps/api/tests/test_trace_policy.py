import json
import os
import time

import httpx2
import pytest
from agent_core.llm import StreamEnd, TextDelta, ToolCall, Usage
from agent_core.tools import Tool
from agent_core.trace import format_transcript
from erpilot_api.main import create_app
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel


class ReadParams(BaseModel):
    value: str


class ReadModel:
    async def stream_chat(self, messages, tools=None):
        if messages[-1]["role"] == "tool":
            yield TextDelta("private-llm-answer")
        else:
            yield ToolCall("test", "read_one", '{"value":"private-tool-argument"}')
        yield StreamEnd(Usage(3, 2, 5))


@pytest.mark.parametrize(("mode", "scripted_demo"), [(None, False), (None, True), ("full", False)])
async def test_api_trace_content_policy_applies_to_file_and_sink(
    tmp_path, monkeypatch, mode, scripted_demo,
):
    if mode is None:
        monkeypatch.delenv("ERPILOT_TRACE_MODE", raising=False)
    else:
        monkeypatch.setenv("ERPILOT_TRACE_MODE", mode)
    forwarded = []

    class Sink:
        def write(self, record):
            forwarded.append(record)

        def close(self):
            pass

    async def read_one(_args):
        return {"data": "private-tool-result"}

    monkeypatch.setattr("erpilot_api.service._sinks_from_env", lambda: [Sink()])
    app = create_app(
        client_factory=ReadModel, tools=[Tool("read_one", "Read.", ReadParams, read_one)],
        trace_dir=tmp_path, checkpointer=InMemorySaver(), auth_enabled=False,
        scripted_demo=scripted_demo,
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://test",
    ) as client:
        response = await client.post("/api/chat/stream", json={
            "session_id": "s", "message": "private-user-message",
        })
    assert "event: done" in response.text and "private-llm-answer" in response.text
    [path] = tmp_path.glob("*.jsonl")
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert forwarded == ([] if scripted_demo else records)
    assert records[0]["run_id"] and records[0]["model"]
    assert records[-1]["completed"] and records[-1]["duration_ms"] >= 0
    assert "[工具✓]" in format_transcript(records)
    payload = json.dumps(records)
    for private in ("user-message", "tool-argument", "tool-result", "llm-answer"):
        assert (f"private-{private}" in payload) == (mode == "full")


async def test_metadata_trace_keeps_error_type_without_exception_text(tmp_path, monkeypatch):
    monkeypatch.delenv("ERPILOT_TRACE_MODE", raising=False)

    class FailingModel:
        async def stream_chat(self, messages, tools=None):
            yield TextDelta("partial answer")
            raise RuntimeError("private-exception-text")

    app = create_app(
        client_factory=FailingModel, tools=[], trace_dir=tmp_path,
        checkpointer=InMemorySaver(), auth_enabled=False,
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/chat/stream", json={"session_id": "s", "message": "test"},
        )
    assert "event: error" in response.text
    [path] = tmp_path.glob("*.jsonl")
    contents = path.read_text(encoding="utf-8")
    last = json.loads(contents.splitlines()[-1])
    assert last["type"] == "run_error" and last["error_type"] == "RuntimeError"
    assert "private-exception-text" not in contents
    assert "RuntimeError" in format_transcript([last])


async def test_trace_retention_only_expires_managed_api_files(tmp_path, monkeypatch):
    monkeypatch.setenv("ERPILOT_TRACE_RETENTION_DAYS", "1")
    old = ("api-20261001-000000-abcdef12.jsonl", "api-20261001-000001-abcdef12.intent.jsonl")
    unrelated = ("20261001-000000-abcdef12.jsonl", "api-review.jsonl")
    recent = "api-20261001-000002-abcdef12.jsonl"
    old_time = time.time() - 2 * 86400
    for name in (*old, *unrelated, recent):
        path = tmp_path / name
        path.write_text("{}\\n", encoding="utf-8")
        if name != recent:
            os.utime(path, (old_time, old_time))
    app = create_app(tools=[], trace_dir=tmp_path, checkpointer=InMemorySaver())
    async with app.router.lifespan_context(app):
        assert not any((tmp_path / name).exists() for name in old)
        assert all((tmp_path / name).exists() for name in (*unrelated, recent))
