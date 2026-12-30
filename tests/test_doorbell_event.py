"""Live doorbell events over the existing native stream, independent of incidents."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.components.event import EventDeviceClass

from custom_components.survng import event
from custom_components.survng.api import SurvNGApiClient, SurvNGAuthError
from custom_components.survng.incidents import NativeIncidents
from custom_components.survng.models import CameraStatus


def test_doorbell_stream_handles_reconnect_cooldown_and_capability_changes(tmp_path):
    async def run():
        hass = SimpleNamespace(config=SimpleNamespace(media_dirs={"local": str(tmp_path)}),
                               bus=SimpleNamespace(async_fire=Mock()))
        listeners, unload, added = [], [], []
        entry = SimpleNamespace(entry_id="server", async_on_unload=unload.append, async_start_reauth=Mock())
        camera = {"id": "gate", "name": "Gate"}
        coordinator = SimpleNamespace(
            data=SimpleNamespace(cameras={"gate": CameraStatus.from_payload(camera)}),
            async_add_listener=lambda cb: listeners.append(cb) or (lambda: listeners.remove(cb)),
            config_entry=entry, last_update_success=True, set_state_streamed=Mock(),
        )
        client = SurvNGApiClient(Mock(), "https://survng.example/survng")
        native = NativeIncidents(hass, entry, client)
        entry.runtime_data = SimpleNamespace(coordinator=coordinator, incidents=native,
                                             notification_preferences=Mock())
        await event.async_setup_entry(hass, entry, added.extend)
        assert len(added) == 1  # Older server, incident entity only.

        def configure(enabled):
            coordinator.data.cameras = {} if enabled is None else {
                "gate": CameraStatus.from_payload({**camera, "doorbell_enabled": enabled})
            }
            for listener in listeners:
                listener()

        configure(True)
        assert len(added) == 2
        bell = added[1]
        other = SimpleNamespace(data=coordinator.data, config_entry=SimpleNamespace(entry_id="another-server"))
        assert bell.unique_id != event.SurvNGDoorbellEvent(other, "gate").unique_id
        assert bell.device_class == EventDeviceClass.DOORBELL
        assert bell.available and bell.state is None
        press = {"camera_id": "gate", "event_type": "press", "incident_check_queued": True,
                 "source_topic": "tns1:RuleEngine/MyRuleDetector/Visitor",
                 "pressed_at": "2026-12-30T10:00:00+00:00", "received_at": "2026-12-30T10:00:01+00:00"}

        def frame(cursor, kind, data):
            return f"id: {cursor}\nevent: {kind}\ndata: {json.dumps(data)}\n\n".encode()

        async def chunks():
            yield frame("1", "incident_notifications_state", {"schema_version": 3, "incidents": []})
            yield frame("2", "doorbell", press)  # Never chime on historical events.
            yield frame("3", "connected", {})
            yield frame("4", "doorbell", {**press, "camera_id": "other"})
            yield frame("5", "doorbell", {**press, "event_type": "release"})
            yield frame("6", "doorbell", {**press, "raw": "<ignored/>"})
            yield frame("7", "doorbell", {**press, "incident_check_queued": False})
            configure(False)
            assert not bell.available
            yield frame("8", "doorbell", press)
            configure(None)
            assert not bell.available
            configure(True)
            assert bell.available and len(added) == 2
            raise SurvNGAuthError()

        response = SimpleNamespace(content_type="text/event-stream", content=SimpleNamespace(iter_any=chunks),
                                   close=Mock())
        client._response = AsyncMock(return_value=response)
        await native._run()
        assert client._response.call_args.kwargs["params"]["doorbells"] == "1"
        assert native._cursor == "8"
        calls = hass.bus.async_fire.call_args_list
        assert [call.args for call in calls] == [
            ("survng_doorbell", {**press, "server_id": "server", "incident_check_queued": queued})
            for queued in (True, False)
        ]
        assert bell.state_attributes["event_type"] == "press"
        assert bell.state_attributes["incident_check_queued"] is False
        assert "raw" not in bell.state_attributes
        for remove in unload:
            remove()
        assert not listeners

    asyncio.run(run())
