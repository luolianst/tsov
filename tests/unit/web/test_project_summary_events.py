"""An external MCP write should reach the open Web project without a full list poll."""
import json

from fastapi.testclient import TestClient

from tsov.core.score import Score, Track
from tsov.host.project import Project
from tsov.mcp.sessions import ProjectStore
from tsov.web import create_app
from tsov.webapp import config
from unit.mcp.test_mcp import _client, _run


def test_external_mcp_write_updates_only_subscribed_score(tmp_path, monkeypatch):
    out = tmp_path / "output"
    for name in ("A", "B"):
        Project.create(name, Score(tracks=[Track(name="piano")]), parent=out)
    monkeypatch.setattr(config, "SSE_HEARTBEAT_SEC", .08)
    store = ProjectStore(tmp_path, allow_write=True, web_guard="off")

    async def edit():
        async with _client(store) as client:
            result = await client.call_tool("write_notes", {
                "project": "A", "track": 0,
                "notes": [{"bar": 1, "grid": 1, "pitch_midi": 60, "len": 2}],
            })
            assert not result.is_error, result.content

    app = create_app(out)
    with TestClient(app) as web:
        state = app.state.tsov
        assert web.get("/api/projects/A/state").is_success
        b = state.get_project("B")
        monkeypatch.setattr(state, "list_projects", lambda: (_ for _ in ()).throw(AssertionError()))
        _run(edit())
        stream = web.get("/api/projects/A/events?close_after=2").text
        assert "event: state_updated" in stream
        data = [json.loads(frame.split("data: ", 1)[1]) for frame in stream.split("\n\n")
                if frame.startswith("event: state_updated\n")]
        assert len(data) == 1 and data[0]["project"] == "A"
        assert len(data[0]["score"]["tracks"][0]["notes"]) == 1
        assert state.live._editor_project() is b
