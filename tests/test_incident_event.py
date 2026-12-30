"""Incident reconciliation using the v1.2/v1.3 HTTP and MQTT contracts."""

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.helpers.json import json_bytes

from custom_components.survng import event
from custom_components.survng.models import Incident
from custom_components.survng.mqtt import SurvNGMqttState


@pytest.mark.parametrize("detail", ["normal", "large_observation", "large_metadata"])
def test_native_incidents_publish_rich_events_and_suppress_baseline(detail) -> None:
    native = SimpleNamespace(incidents={}, delivery_counts=Counter(), subscribe=Mock(return_value=lambda: None),
                             subscribe_doorbell=Mock(return_value=lambda: None))
    coordinator = SimpleNamespace()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator, incidents=native,
                                     notification_preferences=SimpleNamespace(allows=lambda _camera, _zones: True)),
        data={"url": "https://survng.example/survng"}, entry_id="server", async_on_unload=Mock(),
    )
    hass = SimpleNamespace(bus=SimpleNamespace(async_fire=Mock()))
    with patch.object(event, "setup_dynamic_camera_entities", return_value=lambda: None):
        asyncio.run(event.async_setup_entry(hass, entry, Mock()))
    receive = native.subscribe.call_args.args[0]
    observation = {"box": [0, 0, 1, 1], "zones": ["Driveway"]}
    if detail == "large_observation":
        observation["detail"] = "車" * 12_000
    semantics = {"reports": ["車" * 12_000]} if detail == "large_metadata" else {}
    incident = Incident.from_payload({
        "incident_id": "incident-gate-8", "camera_id": "gate", "state": "new",
        "representative_event_id": 8, "event_ids": [8], "classes": ["person"],
        "revision": 1, "people": ["Alex"], "summary": "Alex detected at Gate.",
        "objects": [{"label": "person", "confidence": 0.9, "observation_count": 1,
                     "observations": [observation]}],
        "camera_semantics": semantics,
    })
    receive(incident, False)
    hass.bus.async_fire.assert_not_called()
    receive(incident, True)
    payload = hass.bus.async_fire.call_args.args[1]
    assert payload["summary"] == "Alex detected at Gate."
    assert payload["objects"][0]["confidence"] == 0.9
    assert payload["people"] == ["Alex"]
    assert payload["notification_tag"] == "survng-server-incident-gate-8"
    assert payload["event_url"] == "https://survng.example/survng/incidents?event_ids=8"
    assert payload["reconciled"] is False
    assert payload["classes"] == ["person"]
    assert payload["event_ids"] == [8]
    assert payload["objects"][0]["observation_count"] == 1
    assert len(json_bytes(payload)) <= 32_768
    if detail == "normal":
        assert payload["objects"][0]["observations"] == [observation]
        assert "details_truncated" not in payload
    else:
        assert payload["details_truncated"] is True
        assert payload["objects"][0]["zones"] == ["Driveway"]
        assert incident.details["objects"][0]["observations"] == [observation]
        assert incident.details["camera_semantics"] == semantics


def test_http_only_reconciliation_does_not_claim_completion() -> None:
    feed = Incident.from_feed_item({
        "id": "incident-gate-8", "incident_id": "gate-8", "camera_id": "gate",
        "representative_event_id": 8, "events": [{"id": 8}],
    })
    assert feed.state == "updated"


def test_initial_incident_before_entity_registration_does_not_write_state() -> None:
    coordinator = SimpleNamespace(
        data=SimpleNamespace(cameras={"gate": SimpleNamespace(name="Gate")}),
        config_entry=SimpleNamespace(unique_id="server"),
    )
    entity = event.SurvNGIncidentEvent(coordinator, SurvNGMqttState(), "gate")
    with patch.object(entity, "async_write_ha_state") as write:
        entity.emit("updated", {"incident_id": "incident-gate-8"})
    write.assert_not_called()


def test_native_filter_history_tracks_only_enabled_lifecycles_and_seeds_baseline(tmp_path):
    from custom_components.survng.incidents import NativeIncidents

    hass = SimpleNamespace(config=SimpleNamespace(media_dirs={"local": str(tmp_path)}),
                           bus=SimpleNamespace(async_fire=Mock()))
    entry = SimpleNamespace(data={"url": "https://survng.example"}, entry_id="server", async_on_unload=Mock())
    native = NativeIncidents(hass, entry, None)
    entry.runtime_data = SimpleNamespace(coordinator=SimpleNamespace(), incidents=native,
                                         notification_preferences=SimpleNamespace(allows=lambda *_: True))
    with patch.object(event, "setup_dynamic_camera_entities", return_value=lambda: None):
        asyncio.run(event.async_setup_entry(hass, entry, Mock()))
    base = {"incident_id": "41", "camera_id": "gate", "camera_name": "Gate", "state": "active"}
    native.accept({**base, "revision": 1, "classes": ["car"]}, notify=False, snapshot=True)
    native.accept({**base, "revision": 2, "classes": ["person"], "notifications_enabled": False})
    hass.bus.async_fire.assert_not_called()
    native.accept({**base, "revision": 3, "classes": ["person"]})
    first = hass.bus.async_fire.call_args.args[1]
    assert first["title"] == "Gate"
    assert first["state"] == "updated"
    assert first["previous_matches"] == [{"camera_id": "gate", "state": "new", "classes": ["car"]}]
    native.accept({**base, "revision": 3, "classes": ["person"]})
    native.accept({**base, "revision": 4, "classes": ["car"]})
    native.accept({**base, "revision": 5, "classes": ["person"], "state": "complete", "ai_title": "Visitor"})
    last = hass.bus.async_fire.call_args.args[1]
    assert last["title"] == "Visitor"
    assert last["previous_matches"][-1] == {"camera_id": "gate", "state": "updated", "classes": ["car", "person"]}
    assert len(first["previous_matches"]) == 1
    assert native.delivery_counts["baseline"] == 1
    assert native.delivery_counts["muted"] == 1
    assert native.delivery_counts["duplicate_or_older"] == 1
    assert native.delivery_counts["bus_lifecycle"] == hass.bus.async_fire.call_count == 3
    native.accept({**base, "incident_id": "42", "revision": 1, "classes": ["person"], "state": "complete"})
    assert hass.bus.async_fire.call_args.args[1]["previous_matches"] == []
