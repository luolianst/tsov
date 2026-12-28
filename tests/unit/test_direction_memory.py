"""P11/P38. Exercise the same context action used by Web and MCP."""
import pytest

from tsov import agents
from tsov.core.score import Score, Track
from tsov.host.project import Project


def test_closeout_subset_conflict_and_isolation(tmp_path):
    a = Project.create("a", Score(tracks=[Track(name="piano")]), parent=tmp_path)
    b = Project.create("b", Score(tracks=[]), parent=tmp_path)
    user = tmp_path / "global.md"
    def act(action, **kw):
        return agents.context_action(a, dict(action=action,
            version=agents.context_read(a.root)["version"], **kw), user_path=user)
    for kind, text in [("inferred", "本曲轻一些"), ("candidate", "一次试听"),
                       ("candidate", "先看谱"), ("preference", "保留尾音")]:
        act("append", source="Agent", text=text, kind=kind)
    assert "本曲轻一些" not in (agents.context_read(b.root)["project_md"] or "")
    candidates = act("closeout")["candidates"]
    assert len(candidates) == 3 and not user.exists()
    chosen = [k for k, v in candidates.items() if v != "先看谱"]
    with pytest.raises(ValueError):
        act("confirm", candidates=chosen, confirmed=False)
    with pytest.raises(agents.ContextConflict):
        act("confirm", candidates=[*chosen, "stale"], confirmed=True)
    assert not user.exists()
    assert act("confirm", candidates=chosen, confirmed=True)["saved"]
    old = user.read_text("utf-8")
    assert "一次试听" in old and "保留尾音" in old and "先看谱" not in old and "本曲轻一些" not in old
    assert set(agents.preference_lines(user)) == {"一次试听", "保留尾音"}
    with pytest.raises(agents.ContextConflict):
        act("confirm", candidates=chosen, confirmed=True)
    assert user.read_text("utf-8") == old


def test_direction_before_edit_restore(tmp_path):
    p = Project.create("song", Score(tracks=[Track(name="rock")]), parent=tmp_path)
    base = agents.context_read(p.root)
    saved = agents.context_action(p, dict(action="direction", version=base["version"], text="摇滚"))
    assert saved["ok"] and saved["tag"].startswith("fav/")
    assert p.apply_score(Score(tracks=[Track(name="jazz")]))["ok"]
    assert p.rollback(saved["tag"])
    assert p.score.tracks[0].name == "rock"
    assert len(p.favorites()) == 1


def test_builtin_inference_cannot_confirm(tmp_path):
    import json
    from tsov.webapp.agent_session import _creative_context_tool
    p = Project.create("song", Score(tracks=[Track(name="rock")]), parent=tmp_path)
    tool = _creative_context_tool(p).handler
    v = json.loads(tool({"action":"read"}))["version"]
    result = json.loads(tool({"action":"inferred", "version":v, "text":"保留本段"}))
    assert "本曲偏好推断" in result["project_md"]
    with pytest.raises(ValueError):
        tool({"action":"confirm", "version":v})
