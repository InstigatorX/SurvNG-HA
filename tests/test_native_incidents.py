"""Native delivery without MQTT, including replay, images, and cancellation."""
import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.survng.api import SurvNGAuthError, SurvNGConnectionError
from custom_components.survng.event_stream import decode_events
from custom_components.survng.incidents import NativeIncidents
from custom_components.survng.models import SurvNGPayloadError
from custom_components.survng.mqtt import SurvNGMqttState


def payload(revision=1, state="new", **changes):
    return {"incident_id": "incident-gate-41", "camera_id": "gate", "state": state,
            "revision": revision, "representative_event_id": 41, "event_ids": [41],
            "summary": "Person detected at Gate.", **changes}


def native(tmp_path, client=None):
    hass = SimpleNamespace(config=SimpleNamespace(media_dirs={"local": str(tmp_path)}),
                           bus=SimpleNamespace(async_fire=Mock()),
                           async_add_executor_job=AsyncMock(side_effect=lambda fn, *args: fn(*args)))
    entry = SimpleNamespace(entry_id="server", async_start_reauth=Mock(),
                            data={"url": "https://survng.example/survng"},
                            async_create_background_task=lambda _hass, coro, _name, **_kwargs: asyncio.create_task(coro))
    return NativeIncidents(hass, entry, client or SimpleNamespace())


def test_native_occupancy_expiry_updates_listeners_on_the_event_loop(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        expired = asyncio.Event()
        state = SurvNGMqttState()
        updates = []

        def update():
            updates.append((threading.get_ident(), state.zone_active("lower-garage", "driveway")))
            if len(updates) == 2:
                loop.call_soon_threadsafe(expired.set)

        runtime = SimpleNamespace(mqtt=state, coordinator=SimpleNamespace(async_update_listeners=update))
        stream = NativeIncidents(hass, SimpleNamespace(entry_id="server", runtime_data=runtime), None)
        try:
            stream._accept_occupancy({
                "camera_id": "lower-garage",
                "zones": [{"zone": "Driveway", "classes": ["car"]}],
                "fail_safe_seconds": 0.05,
            }, live=True)
            await asyncio.wait_for(expired.wait(), 2)
            assert updates == [(loop_thread, True), (loop_thread, False)]
            assert not stream._occupancy_expiries
        finally:
            await stream.stop()
            await hass.async_block_till_done()

    asyncio.run(run())


def test_images_revisions_and_duplicate_suppression(tmp_path):
    async def run():
        client = SimpleNamespace(incident_snapshot=AsyncMock(return_value=b"\xff\xd8first"))
        stream = native(tmp_path, client)
        received = []
        stream.subscribe(lambda item, notify: received.append((item, notify)))
        stream.accept(payload(image_available=True))
        assert received[0][0].details["image_pending"]
        assert received[0][0].details["image_url"] is None
        await asyncio.gather(*stream._image_tasks.values())
        initial = received[-1][0].details["image_url"]
        assert initial.startswith("/media/local/survng/")
        assert received[-1][0].details["initial_image_url"] == initial
        stream.accept(payload(image_available=True))  # duplicate replay
        assert len(received) == 2
        client.incident_snapshot.return_value = b"\xff\xd8final"
        stream.accept(payload(2, "complete", image_available=True, people=["Alex"]))
        await asyncio.gather(*stream._image_tasks.values())
        final = received[-1][0]
        assert final.details["initial_image_url"] == initial
        assert final.details["final_image_url"] != initial
        assert final.details["people"] == ["Alex"]
        assert final.state == "complete"
        assert len(list(tmp_path.rglob("*.jpg"))) == 2
        await stream.stop()
    asyncio.run(run())


def test_reconnect_uses_cursor_and_does_not_realert_replayed_revision(tmp_path):
    async def run():
        calls, received = [], []
        done = asyncio.Event()
        async def events(cursor):
            calls.append(cursor)
            if len(calls) == 1:
                yield "", "incident_notifications_state", {"schema_version": 3, "incidents": [payload()]}
                yield "boot:10", "connected", {}
                yield "boot:11", "incident_lifecycle", payload(2, "updated", people=["Alex"])
                raise SurvNGConnectionError("disconnected")
            yield "boot:11", "incident_lifecycle", payload(2, "updated", people=["Alex"])
            yield "boot:12", "incident_lifecycle", payload(3, "complete")
            done.set()
            await asyncio.Future()
        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        stream.subscribe(lambda item, notify: received.append((item.revision, notify)))
        with patch("custom_components.survng.incidents.asyncio.sleep", new=AsyncMock()):
            stream.start()
            await asyncio.wait_for(done.wait(), 1)
            await stream.stop()
        assert calls == ["", "boot:11"]
        assert received == [(1, False), (2, True), (3, True)]
        assert not stream.connected
    asyncio.run(run())


def test_server_restart_snapshot_recovers_missed_completion(tmp_path):
    async def run():
        calls, received = [], []
        done = asyncio.Event()
        async def events(cursor):
            calls.append(cursor)
            yield "", "incident_notifications_state", {
                "schema_version": 3, "incidents": [payload(len(calls), "new" if len(calls) == 1 else "complete")],
            }
            yield f"boot{len(calls)}:1", "connected", {}
            if len(calls) == 1:
                raise SurvNGConnectionError("restart")
            done.set()
            await asyncio.Future()
        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        stream.subscribe(lambda item, notify: received.append((item.state, notify)))
        with patch("custom_components.survng.incidents.asyncio.sleep", new=AsyncMock()):
            stream.start()
            await asyncio.wait_for(done.wait(), 1)
            await stream.stop()
        assert received == [("new", False), ("complete", True)]
    asyncio.run(run())


def zone_alert(alert_id, **changes):
    now = datetime.now(UTC).isoformat()
    return {"alert_id": alert_id, "camera_id": "lower-garage", "zone": "Driveway", "label": "car",
            "observed_at": now, "confirmed_at": now, **changes}


def test_zone_alerts_fire_once_from_new_lifecycle_facts(tmp_path):
    async def run():
        recovery = zone_alert("recovery")
        live = zone_alert("live")
        muted = zone_alert("local-mute", camera_id="gate")
        server_muted = zone_alert("server-mute", notifications_enabled=False)
        historical = zone_alert("old", confirmed_at=(datetime.now(UTC) - timedelta(minutes=3)).isoformat())
        baseline = zone_alert("baseline")
        received, calls = [], []
        done = asyncio.Event()
        allow_gate = False

        async def events(cursor):
            nonlocal allow_gate
            calls.append(cursor)
            if len(calls) == 1:
                yield "", "incident_notifications_state", {
                    "schema_version": 3, "incidents": [payload(zone_alerts=[baseline])],
                }
                yield "boot:10", "connected", {}
                yield "boot:11", "incident_lifecycle", payload(
                    2, "updated", notifications_enabled=False,
                    zone_alerts=[baseline, live, muted, server_muted, historical, {}, None,
                                 zone_alert("invalid", confirmed_at="yesterday")],
                )
                raise SurvNGConnectionError("disconnected")
            if len(calls) == 2:
                yield "boot:11", "incident_lifecycle", payload(2, "updated", zone_alerts=[live])
                yield "boot:12", "incident_lifecycle", payload(3, "updated", zone_alerts=[zone_alert("replayed")])
                yield "boot:12", "connected", {}
                raise SurvNGConnectionError("restart")
            yield "", "incident_notifications_state", {
                "schema_version": 3, "incidents": [payload(4, "updated", zone_alerts=[recovery])],
            }
            yield "restart:10", "connected", {}
            allow_gate = True
            yield "restart:11", "incident_lifecycle", payload(
                5, "complete", zone_alerts=[live, recovery, muted, {**server_muted, "notifications_enabled": True}]
            )
            yield "restart:12", "incident_lifecycle", payload(
                6, "updated", incident_id="incident-merged", zone_alerts=[live, zone_alert("other-zone", zone="Porch")]
            )
            done.set()
            await asyncio.Future()

        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        stream.entry.runtime_data = SimpleNamespace(
            coordinator=SimpleNamespace(set_state_streamed=Mock(), last_update_success=True),
            notification_preferences=SimpleNamespace(
                locally_enabled=lambda camera, zone: allow_gate or (camera, zone) != ("gate", "Driveway"),
            ),
        )
        stream.subscribe(lambda item, notify: received.append((item.revision, notify)))
        with patch("custom_components.survng.incidents.asyncio.sleep", new=AsyncMock()):
            stream.start()
            await asyncio.wait_for(done.wait(), 1)
            await stream.stop()

        assert calls == ["", "boot:11", "boot:12"]
        assert received == [(1, False), (2, True), (3, True), (4, True), (5, True), (6, True)]
        fired = [call.args for call in stream.hass.bus.async_fire.call_args_list]
        assert [(kind, data["alert_id"]) for kind, data in fired] == [
            ("survng_zone_alert", "live"), ("survng_zone_alert", "replayed"),
            ("survng_zone_alert", "other-zone"),
        ]
        assert fired[0][1] == {
            **live, "server_id": "server", "incident_id": "incident-gate-41",
            "event_url": "https://survng.example/survng/incidents?event_ids=41",
        }
    asyncio.run(run())


def test_zone_alert_does_not_repeat_on_image_or_completion(tmp_path):
    async def run():
        client = SimpleNamespace(incident_snapshot=AsyncMock(return_value=b"\xff\xd8image"))
        stream = native(tmp_path, client)
        stream.entry.runtime_data = SimpleNamespace(
            notification_preferences=SimpleNamespace(locally_enabled=lambda _camera, _zone: True),
        )
        live = zone_alert("live")
        stream.accept(payload(zone_alerts=[live], image_available=True))
        await asyncio.gather(*stream._image_tasks.values())
        stream.accept(payload(2, "complete", zone_alerts=[live], image_available=True))
        await asyncio.gather(*stream._image_tasks.values())
        stream.hass.bus.async_fire.assert_called_once()
        assert client.incident_snapshot.await_count == 2
        await stream.stop()
    asyncio.run(run())


def test_zone_alert_arrives_in_same_revision_as_startup_snapshot(tmp_path):
    async def run():
        done = asyncio.Event()
        during_snapshot = zone_alert("during-snapshot")
        stale_revision = zone_alert("stale-revision")
        same_revision_url = "https://survng.example/survng/incidents/incident-gate-41"
        stale_revision_url = "https://survng.example/survng/incidents?event_ids=40"

        async def events(_cursor):
            yield "", "incident_notifications_state", {"schema_version": 3, "incidents": [payload(2)]}
            yield "boot:10", "connected", {}
            yield "boot:11", "incident_lifecycle", payload(
                2, zone_alerts=[during_snapshot], event_url=same_revision_url,
            )
            yield "boot:12", "incident_lifecycle", payload(
                1, zone_alerts=[during_snapshot, stale_revision], event_url=stale_revision_url,
            )
            done.set()
            await asyncio.Future()

        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        stream.entry.runtime_data = SimpleNamespace(
            notification_preferences=SimpleNamespace(locally_enabled=lambda _camera, _zone: True),
        )
        received = []
        stream.subscribe(lambda item, notify: received.append((item.revision, notify)))
        stream.start()
        await asyncio.wait_for(done.wait(), 1)
        await stream.stop()

        assert received == [(2, False)]
        fired = [call.args for call in stream.hass.bus.async_fire.call_args_list]
        assert [(kind, data["alert_id"], data["event_url"]) for kind, data in fired] == [
            ("survng_zone_alert", "during-snapshot", same_revision_url),
            ("survng_zone_alert", "stale-revision", stale_revision_url),
        ]
    asyncio.run(run())


def test_auth_failure_requests_reauth_and_stops(tmp_path):
    async def run():
        async def events(_cursor):
            raise SurvNGAuthError("expired")
            yield  # make this an async generator
        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        await stream._run()
        stream.entry.async_start_reauth.assert_called_once_with(stream.hass)
        assert not stream.connected
    asyncio.run(run())


def test_malformed_revision_is_a_payload_error(tmp_path):
    with pytest.raises(SurvNGPayloadError):
        native(tmp_path).accept(payload("bad"))


def test_sse_chunk_boundaries_comments_and_multiline():
    async def run():
        async def chunks():
            for chunk in (b": heartbeat\n\nid: boot:1\nevent: incident_life", b'cycle\ndata: {"name":\r\n',
                          b'data: "Al', 'éx"}\n\n'.encode()):
                yield chunk
        result = [event async for event in decode_events(SimpleNamespace(iter_any=chunks))]
        assert result == [("boot:1", "incident_lifecycle", {"name": "Aléx"})]
    asyncio.run(run())


def test_sse_rejects_oversized_and_invalid_data():
    async def run(body):
        async def chunks():
            yield body
        return [item async for item in decode_events(SimpleNamespace(iter_any=chunks))]
    with pytest.raises(SurvNGPayloadError):
        asyncio.run(run(b"data: not json\n\n"))
    with patch("custom_components.survng.event_stream.MAX_EVENT_BYTES", 10), pytest.raises(SurvNGPayloadError):
        asyncio.run(run(b"data: " + b"x" * 11))


def test_sse_decodes_a_large_snapshot_split_across_many_chunks():
    incidents = [{"id": index, "summary": "x" * 900} for index in range(6000)]
    body = ("event: incident_notifications_state\ndata: "
            + json.dumps({"schema_version": 3, "incidents": incidents})
            + "\n\nid: boot:1\nevent: connected\ndata: {}\n\n").encode()
    assert len(body) > 4 * 1024 * 1024

    async def run():
        async def chunks():
            for offset in range(0, len(body), 65536):
                yield body[offset:offset + 65536]
        return [event async for event in decode_events(SimpleNamespace(iter_any=chunks))]
    events = asyncio.run(run())
    assert [(event_id, kind) for event_id, kind, _payload in events] == [
        ("", "incident_notifications_state"), ("boot:1", "connected")]
    assert events[0][2]["incidents"] == incidents


def test_schema_three_active_incident_is_new_once_then_updated(tmp_path):
    stream = native(tmp_path)
    received = []
    stream.subscribe(lambda item, notify: received.append(item.state))
    stream.accept(payload(1, "active", schema_version=3))
    stream.accept(payload(2, "active", schema_version=3))
    stream.accept(payload(3, "complete", schema_version=3))
    assert received == ["new", "updated", "complete"]


def test_image_transient_failure_retries_without_losing_text(tmp_path):
    async def run():
        client = SimpleNamespace(incident_snapshot=AsyncMock(side_effect=[
            SurvNGConnectionError("not ready"), b"\xff\xd8ready",
        ]))
        stream = native(tmp_path, client)
        received = []
        stream.subscribe(lambda item, _notify: received.append(item))
        with patch("custom_components.survng.incidents.asyncio.sleep", new=AsyncMock()):
            stream.accept(payload(image_available=True))
            assert received[0].details["summary"] == "Person detected at Gate."
            await asyncio.gather(*stream._image_tasks.values())
        assert client.incident_snapshot.await_count == 2
        assert received[-1].details["image_available"]
        await stream.stop()
    asyncio.run(run())


def test_image_diagnostics_track_download_save_and_delivery(tmp_path):
    async def run():
        release = asyncio.Event()
        async def download(_event_id):
            await release.wait()
            return b"\xff\xd8image"
        stream = native(tmp_path, SimpleNamespace(incident_snapshot=download))
        stream.accept(payload(image_available=True))
        assert stream.image_diagnostics()["active_jobs"][0]["stage"] == "queued"
        await asyncio.sleep(0)
        assert stream.image_diagnostics()["active_jobs"][0]["stage"] == "downloading"
        release.set()
        await asyncio.gather(*stream._image_tasks.values())
        diagnostics = stream.image_diagnostics()
        assert diagnostics["counts"] == {"queued": 1, "downloaded": 1, "saved": 1, "delivered": 1, "failed": 0}
        assert diagnostics["active_jobs"] == []
        assert diagnostics["pending_incidents"] == 0
    asyncio.run(run())


def test_image_diagnostics_record_auth_storage_and_unexpected_failures(tmp_path):
    async def run():
        for error, stage in ((SurvNGAuthError("secret token"), "downloading"),
                             (PermissionError(13, "private path"), "saving"),
                             (RuntimeError("sensitive response"), "downloading")):
            client = SimpleNamespace(incident_snapshot=AsyncMock(return_value=b"\xff\xd8image"))
            stream = native(tmp_path, client)
            if stage == "saving":
                stream._images.save = Mock(side_effect=error)
            else:
                client.incident_snapshot.side_effect = error
            stream.accept(payload(image_available=True))
            outcomes = await asyncio.gather(*stream._image_tasks.values(), return_exceptions=True)
            diagnostic = stream.image_diagnostics()
            assert diagnostic["last_failure"]["stage"] == stage
            assert diagnostic["last_failure"]["error_type"] == type(error).__name__
            assert diagnostic["counts"]["failed"] == 1
            assert diagnostic["active_jobs"] == []
            assert str(error) not in str(diagnostic)
            if isinstance(error, SurvNGAuthError):
                stream.entry.async_start_reauth.assert_called_once()
            if isinstance(error, RuntimeError):
                assert outcomes == [error]  # Unexpected bugs remain visible to HA.
    asyncio.run(run())


def test_webp_evidence_uses_jpeg_thumbnail_for_notification_delivery(tmp_path):
    """The original snapshot route preserves WebP; the thumbnail route converts it."""
    from custom_components.survng.api import SurvNGApiClient

    async def run():
        responses = []
        async def request(_method, url, **kwargs):
            body = b"RIFF\x00\x00\x00\x00WEBP" if url.endswith("/snapshot.jpg") else b"\xff\xd8converted"
            async def chunks(_size):
                yield body
            response = SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks), release=Mock())
            responses.append(response)
            return response
        session = SimpleNamespace(request=AsyncMock(side_effect=request))
        client = SurvNGApiClient(session, "https://survng.example/prefix", "test-token")
        stream = native(tmp_path, client)
        received = []
        stream.subscribe(lambda item, _notify: received.append(item))
        stream.accept(payload(image_available=True))
        await asyncio.gather(*stream._image_tasks.values())
        session.request.assert_awaited_once()
        args, kwargs = session.request.call_args
        assert args == ("GET", "https://survng.example/prefix/api/events/41/thumbnail.jpg")
        assert kwargs["headers"] == {"Authorization": "Bearer test-token"}
        assert kwargs["params"] == {"width": 1280, "quality": 85}
        assert received[-1].details["delivery"] == "image"
        assert received[-1].details["image_url"].endswith(".jpg")
        assert next(tmp_path.rglob("*.jpg")).read_bytes() == b"\xff\xd8converted"
        responses[0].release.assert_called_once()
    asyncio.run(run())


def test_state_events_feed_the_coordinator_and_loss_restores_polling(tmp_path):
    async def run():
        calls = []
        done = asyncio.Event()
        coordinator = Mock()

        async def events(cursor):
            calls.append(cursor)
            yield "", "incident_notifications_state", {"schema_version": 3, "incidents": []}
            yield "", "cameras_state", [{"id": "gate"}]
            yield "", "system_state", {"instance_id": "server"}
            yield "boot:1", "connected", {}
            yield "boot:2", "camera_state", {"id": "gate", "recording": False}
            if len(calls) == 1:
                raise SurvNGConnectionError("disconnected")
            done.set()
            await asyncio.Future()

        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        stream.entry.runtime_data = SimpleNamespace(coordinator=coordinator)
        with patch("custom_components.survng.incidents.asyncio.sleep", new=AsyncMock()):
            stream.start()
            await asyncio.wait_for(done.wait(), 1)
            await stream.stop()
        coordinator.apply_cameras.assert_called_with([{"id": "gate"}])
        coordinator.apply_system.assert_called_with({"instance_id": "server"})
        coordinator.apply_camera.assert_called_with({"id": "gate", "recording": False})
        streamed = [call.args[0] for call in coordinator.set_state_streamed.call_args_list]
        assert streamed == [True, False, True]  # stream, lost, restored
    asyncio.run(run())


def test_malformed_state_payload_does_not_drop_the_stream(tmp_path):
    stream = native(tmp_path)
    coordinator = Mock()
    coordinator.apply_camera.side_effect = SurvNGPayloadError("camera is missing id")
    stream.entry.runtime_data = SimpleNamespace(coordinator=coordinator)

    stream._accept_state("camera_state", {})  # must not raise

    coordinator.set_state_streamed.assert_not_called()


def test_replayed_occupancy_uses_remaining_lifetime_for_state_and_refresh(tmp_path):
    from homeassistant.helpers import event

    stream = native(tmp_path)
    state = SurvNGMqttState()
    stream.entry.runtime_data = SimpleNamespace(mqtt=state, coordinator=Mock())
    snapshot = {"camera_id": "gate", "zones": [{"zone": "Driveway", "classes": ["car"]}],
                "timestamp": (datetime.now(UTC) - timedelta(seconds=225)).isoformat(), "fail_safe_seconds": 240}
    with patch.object(event, "async_call_later") as later:
        stream._accept_occupancy(snapshot, live=False)
        assert 13 < later.call_args.args[1] <= 15
        import time
        assert state.zone_active("gate", "driveway")
        assert not state.zone_active("gate", "driveway", now=time.monotonic() + 16)
        stream._accept_occupancy({**snapshot, "zones": []}, live=True)
        later.return_value.assert_called_once()
        assert not state.zone_active("gate", "driveway")


def test_zone_alert_recovery_only_after_connection_and_without_incident_republication(tmp_path):
    async def run():
        alert = zone_alert("recovered")
        replay = {"incident_id": "41", "state": "complete", "camera_id": "gate",
                  "schema_version": 3, "zone_alerts": [alert, zone_alert("disabled", notifications_enabled=False),
                      zone_alert("stale", confirmed_at=(datetime.now(UTC) - timedelta(minutes=3)).isoformat())]}
        calls = []
        done = asyncio.Event()

        async def events(cursor):
            calls.append(cursor)
            yield "", "incident_notifications_state", {"schema_version": 3, "incidents": []}
            yield "", "zone_alert_replay", replay
            if len(calls) == 1:
                yield "boot:10", "connected", {}
                raise SurvNGConnectionError("missed history")
            yield "", "zone_alert_replay", replay
            yield "boot:700", "connected", {}
            done.set()
            await asyncio.Future()

        stream = native(tmp_path, SimpleNamespace(incident_events=events))
        stream.entry.runtime_data = SimpleNamespace(
            coordinator=Mock(), notification_preferences=SimpleNamespace(locally_enabled=lambda *_: True))
        with patch("custom_components.survng.incidents.asyncio.sleep", new=AsyncMock()):
            stream.start()
            await asyncio.wait_for(done.wait(), 1)
            await stream.stop()
        assert calls == ["", "boot:10"]
        assert not stream.incidents
        stream.hass.bus.async_fire.assert_called_once()
        kind, data = stream.hass.bus.async_fire.call_args.args
        assert kind == "survng_zone_alert" and data["alert_id"] == "recovered"
        assert stream.delivery_counts["zone_alerts_fired"] == 1
        assert stream.delivery_counts["zone_alerts_muted"] == 1
        assert stream.delivery_counts["zone_alerts_duplicate"] == 2
        assert stream.delivery_counts["reconnects"] == 1

    asyncio.run(run())
