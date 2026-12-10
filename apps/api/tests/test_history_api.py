import sqlite3

import httpx2
from erpilot_api.main import create_app
from erpilot_api.run_store import RunStore
from langgraph.checkpoint.memory import InMemorySaver


def test_history_summary_paging_and_reopen(tmp_path):
    path = tmp_path / "runs.db"
    store = RunStore(path)
    assert store.list_sessions() == {"items": [], "has_more": False}
    first = store.create_run("a", "首轮标题" + "长" * 100, [], "private-trace")
    store.finish_run(first, [{"role": "assistant", "content": "private-output"}], "private")
    second = store.create_run("a", "后续输入", [], None)
    store.fail_run(second, "private-error")
    pending = store.create_run("b", "待确认", [], None)
    store.project_run(pending, [], "waiting_approval")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE run_session SET updated_at='2026-10-11 00:00:00'")
    page = RunStore(path).list_sessions(limit=1)
    assert page == {
        "items": [
            {
                "session_id": "b",
                "title": "待确认",
                "updated_at": "2026-10-11T00:00:00Z",
                "status": "waiting_approval",
            }
        ],
        "has_more": True,
    }
    older = store.list_sessions(limit=1, offset=1)
    assert older["has_more"] is False
    assert older["items"][0]["title"] == ("首轮标题" + "长" * 100)[:80]
    assert older["items"][0]["status"] == "failed"
    assert set(older["items"][0]) == {"session_id", "title", "status", "updated_at"}
    assert store.list_sessions(offset=2)["items"] == []


async def test_http_history_is_read_only_and_validates_page(tmp_path):
    path = tmp_path / "runs.db"
    app = create_app(
        tools=[], trace_dir=tmp_path, run_store_path=path, checkpointer=InMemorySaver()
    )
    store = RunStore(path)
    run = store.create_run("pending", "等待确认", [], None)
    store.project_run(run, [], "waiting_approval")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/api/sessions?limit=1&offset=0")
        assert response.status_code == 200
        assert response.json()["items"][0]["session_id"] == "pending"
        for query in ("limit=0", "limit=51", "offset=-1"):
            assert (await client.get("/api/sessions?" + query)).status_code == 422
    assert store.get_run(run)["status"] == "waiting_approval"


async def test_default_application_has_empty_history(tmp_path):
    app = create_app(tools=[], trace_dir=tmp_path, checkpointer=InMemorySaver())
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/api/sessions")
        assert response.status_code == 200
        assert response.json() == {"items": [], "has_more": False}



async def test_session_state_pages_history_and_matching_presentation(tmp_path):
    path = tmp_path / "runs.db"
    store = RunStore(path)
    messages = []
    for index, question in enumerate(["第一轮", "重复问题", "重复问题", "最新轮"]):
        run_id = store.create_run("paged", question, messages, None)
        events = [
            ("user_message", {"text": question, "user_index": index}),
            ("delta", {"text": f"展示 {index}"}),
            ("done", {"completed": True}),
        ]
        store.append_presentation_events([
            {
                "event_id": f"{run_id}:{seq}", "run_id": run_id, "session_id": "paged",
                "segment_id": "0", "type": kind, "payload": payload,
            }
            for seq, (kind, payload) in enumerate(events, start=1)
        ])
        messages += [
            {"role": "user", "content": question},
            {"role": "assistant", "content": f"答复 {index}"},
        ]
        store.finish_run(run_id, messages, f"答复 {index}")

    app = create_app(
        tools=[], trace_dir=tmp_path, run_store_path=path, checkpointer=InMemorySaver()
    )
    url = "/api/sessions/paged/state"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://test",
    ) as client:
        full = (await client.get(url)).json()
        assert full["messages"] == messages
        assert "history_before" not in full
        recent = (await client.get(url, params={"history_limit": 2})).json()
        assert recent["messages"] == messages[4:]
        assert recent["history_before"] == 2
        assert recent["run_id"] == full["run_id"]
        assert recent["last_seq"] == full["last_seq"]
        assert [t["user_index"] for t in recent["presentation"]["turns"]] == [0, 1]
        assert [t["blocks"][0]["text"] for t in recent["presentation"]["turns"]] == [
            "展示 2", "展示 3",
        ]
        older = (await client.get(url, params={"history_limit": 2, "before_turn": 2})).json()
        assert older["messages"] == messages[:4]
        assert older["history_before"] is None
        assert [t["blocks"][0]["text"] for t in older["presentation"]["turns"]] == [
            "展示 0", "展示 1",
        ]
        assert (await client.get(url, params={"history_limit": 0})).status_code == 422

    assert store.get_session("paged")["history"] == messages



async def test_journal_only_history_is_also_paged(tmp_path):
    path = tmp_path / "runs.db"
    store = RunStore(path)
    for label in ("first", "second", "third"):
        run_id = store.create_run("journal-only", label, [], None)
        store.append_presentation_events([{
            "event_id": run_id, "run_id": run_id, "session_id": "journal-only",
            "segment_id": "0", "type": "user_message", "payload": {"text": label, "user_index": 0},
        }])
        store.fail_run(run_id, "checkpoint unavailable")

    app = create_app(
        tools=[], trace_dir=tmp_path, run_store_path=path, checkpointer=InMemorySaver()
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app), base_url="http://test",
    ) as client:
        url = "/api/sessions/journal-only/state"
        recent = (await client.get(url, params={"history_limit": 1})).json()
        assert recent["messages"] == []
        assert recent["history_before"] == 2
        assert [t["user_text"] for t in recent["presentation"]["turns"]] == ["third"]
        older = (await client.get(url, params={"history_limit": 2, "before_turn": 2})).json()
        assert older["history_before"] is None
        assert [t["user_text"] for t in older["presentation"]["turns"]] == ["first", "second"]
