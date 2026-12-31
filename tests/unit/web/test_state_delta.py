"""SSE deltas must preserve legacy subscriptions and reject old versions."""
import json

import pytest
from fastapi.testclient import TestClient

from tsov.core.score import Score
from tsov.host.project import Project
from tsov.web import create_app
from tsov.webapp.state_delta import state_changes, state_update_event


def test_nested_types_deletion_and_list_replacement():
    old = {"meta": {"enabled": True, "extra": 1}, "tracks": [1]}
    new = {"meta": {"enabled": 1}, "tracks": [1, 2]}
    assert state_changes(old, new) == [
        {"op": "delete", "path": ["meta", "extra"]},
        {"op": "set", "path": ["meta", "enabled"], "value": 1},
        {"op": "set", "path": ["tracks"], "value": [1, 2]},
    ]


def test_delta_versions_metadata_and_size():
    base = {"project": "p", "project_version": "1000000000000000000:1", "name": "a"}
    new = dict(base, project_version="1000000000000000001:1", name="b")
    event, data, encoded = state_update_event(base, new)
    assert event == "state_delta" and data["base_version"] == base["project_version"]
    assert json.loads(encoded) == data
    assert state_update_event(new, base) is None
    assert state_update_event(new, base, allow_version_reset=True)[0] == "state_updated"
    assert state_update_event(base, base) is None
    assert state_update_event(base, dict(base, name="c"))[0] == "state_updated"
    assert state_update_event(base, new, max_delta_bytes=2)[0] == "state_updated"


@pytest.mark.parametrize("opt_in", [True, False])
def test_event_wire_format_depends_on_opt_in(tmp_path, monkeypatch, opt_in):
    Project.create("p", Score(), parent=tmp_path)
    app = create_app(tmp_path)
    bus = app.state.tsov.bus
    subscribe = bus.subscribe
    with TestClient(app) as web:
        state = web.get("/api/projects/p/state").json()
        version = state["project_version"]
        updated = dict(state, project_version=version.split(":")[0] + ":999", project_rev=999)

        def stream(name):
            sub = subscribe(name)
            bus.publish(name, "state_updated", updated)
            return sub

        monkeypatch.setattr(bus, "subscribe", stream)
        url = "/api/projects/p/events?close_after=1"
        if opt_in:
            url += "&state_delta=1&since=" + version
        body = web.get(url).text
        assert ("event: state_delta" if opt_in else "event: state_updated") in body
        assert not bus._subs["p"]


def test_reconnect_rebases_and_failed_baseline_releases_subscriber(tmp_path, monkeypatch):
    from tsov.webapp.routes import events

    Project.create("p", Score(), parent=tmp_path)
    app = create_app(tmp_path)
    url = "/api/projects/p/events?close_after=1&state_delta=1&since=0:0"
    with TestClient(app) as web:
        assert "event: state_updated" in web.get(url).text

        def fail(project):
            raise RuntimeError("baseline unavailable")

        monkeypatch.setattr(events, "project_state", fail)
        with pytest.raises(RuntimeError, match="baseline unavailable"):
            web.get(url)
        assert not app.state.tsov.bus._subs["p"]
