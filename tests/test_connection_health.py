"""Connection failures across the native event stream and HA coordinator."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.survng.api import (
    SurvNGApiClient,
    SurvNGAuthError,
    SurvNGConnectionError,
    SurvNGHTTPError,
    SurvNGStreamEnded,
    SurvNGTLSError,
)
from custom_components.survng.connection import ConnectionHealth, failure_reason
from custom_components.survng.coordinator import SurvNGCoordinator
from custom_components.survng.incidents import NativeIncidents
from custom_components.survng.models import ServerStatus, SurvNGData


def setup(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id="test-entry", options={}, async_on_unload=Mock(), async_start_reauth=Mock())
    # HA 2026.9 uses the conditional reauth method. Both paths must request reauth exactly once.
    entry.async_start_reauth_if_available = entry.async_start_reauth
    client = SimpleNamespace(
        cameras=AsyncMock(return_value=[]), notification_settings=AsyncMock(return_value=({}, True)),
        recent_incidents=AsyncMock(return_value=()), server_status=AsyncMock(return_value=ServerStatus.unavailable({})),
    )
    coordinator = SurvNGCoordinator(hass, entry, client)
    coordinator.data = SurvNGData(server=ServerStatus.unavailable({}), cameras={}, zones={})
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    return hass, entry, client, coordinator


@pytest.mark.parametrize("stream_first", [True, False])
def test_shared_outage_keeps_ha_availability_and_waits_for_both_paths(tmp_path, caplog, stream_first):
    async def run():
        hass, entry, client, coordinator = setup(tmp_path)
        failure = SurvNGConnectionError("private-url")
        failure.__cause__ = ConnectionRefusedError("secret-token")
        client.cameras.side_effect = failure
        calls = []

        async def events(cursor):
            calls.append(cursor)
            if len(calls) == 1:
                yield "", "incident_notifications_state", {"schema_version": 3, "incidents": []}
                yield "boot:1", "connected", {}
                raise SurvNGConnectionError("private-url")
            yield "boot:2", "connected", {}
            raise asyncio.CancelledError

        client.incident_events = events
        native = NativeIncidents(hass, entry, client, connection=coordinator.connection)
        coordinator.async_request_refresh = AsyncMock()

        async def retry(_delay):
            if stream_first:
                await coordinator.async_refresh()
            await coordinator.async_refresh()
            assert not coordinator.last_update_success
            assert isinstance(coordinator.last_exception, UpdateFailed)
            assert not coordinator.connection.diagnostics()["recent"]

        if not stream_first:
            await coordinator.async_refresh()
        with (
            patch("custom_components.survng.incidents.asyncio.sleep", side_effect=retry),
            pytest.raises(asyncio.CancelledError),
        ):
            await native._run()
        await hass.async_block_till_done()
        coordinator.async_request_refresh.assert_awaited_once()
        assert calls == ["", "boot:1"]
        assert not coordinator.last_update_success
        assert coordinator.connection.diagnostics()["active"][0]["pending"] == ["poll"]
        client.cameras.side_effect = None
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        stats = coordinator.connection.diagnostics()
        assert not stats["active"]
        [outage] = stats["recent"]
        assert outage["failures"] == {"stream": 1, "poll": 2}
        assert outage["last_reason"]["poll"] == "connection_refused"
        assert outage["duration_seconds"] >= 0
        assert "secret-token" not in str(stats) + caplog.text
        assert "private-url" not in str(stats) + caplog.text
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING and "survng" in r.name]) == 1
        assert "reconnected" in caplog.text
        await coordinator.async_shutdown()

    caplog.set_level(logging.INFO)
    asyncio.run(run())


def test_first_refresh_and_unrelated_errors_are_not_consolidated(tmp_path, caplog):
    async def run():
        _, _, client, coordinator = setup(tmp_path)
        data = coordinator.data
        coordinator.data = None
        client.cameras.side_effect = SurvNGConnectionError("offline")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert not coordinator.connection.diagnostics()["active"]
        coordinator.data = data
        coordinator.connection.failed("stream", TimeoutError())
        client.cameras.side_effect = SurvNGTLSError("private-url")
        await coordinator.async_refresh()
        assert len(coordinator.connection.diagnostics()["active"]) == 2
        assert "tls" in caplog.text
        coordinator.logger.error("Independent failure %s", UpdateFailed("visible"))
        assert "Independent failure visible" in caplog.text
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_outage_duration_and_history_are_bounded():
    tracker = ConnectionHealth("one")
    other = ConnectionHealth("two")
    with patch("custom_components.survng.connection.monotonic") as clock:
        clock.return_value = 100
        tracker.failed("stream", SurvNGStreamEnded())
        clock.return_value = 103
        tracker.failed("stream", SurvNGConnectionError())
        tracker.failed("poll", SurvNGHTTPError(503))
        assert tracker.diagnostics()["active"][0]["duration_seconds"] == 3
        assert not other.diagnostics()["active"]
        tracker.recovered("poll")
        clock.return_value = 122.75
        tracker.recovered("stream")
        clock.return_value = 180
        [closed] = tracker.diagnostics()["recent"]
        assert closed["duration_seconds"] == 22.75
        assert closed["first_reason"] == {"stream": "stream_ended", "poll": "http_503"}
        assert closed["last_reason"]["stream"] == "connection_error"
        tracker.failed("poll", TimeoutError())
        clock.return_value += 31
        tracker.failed("stream", TimeoutError())
        assert len(tracker.diagnostics()["active"]) == 2
        tracker.recovered("stream")
        tracker.recovered("poll")
        for _ in range(33):
            tracker.failed("poll", TimeoutError())
            tracker.recovered("poll")
        assert tracker.diagnostics()["outages"] == 36
        assert len(tracker.diagnostics()["recent"]) == 32


def test_auth_failure_still_invokes_ha_reauth(tmp_path):
    async def run():
        hass, entry, client, coordinator = setup(tmp_path)
        client.cameras.side_effect = SurvNGAuthError("expired")
        await coordinator.async_refresh()
        entry.async_start_reauth.assert_called_once_with(hass)
        assert not coordinator.last_update_success
        assert not coordinator.connection.diagnostics()["active"]
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_body_timeout_is_classified_and_response_released():
    async def run():
        response = Mock(status=200)
        response.content.iter_chunked.side_effect = TimeoutError("private-url")
        client = SurvNGApiClient(SimpleNamespace(request=AsyncMock(return_value=response)), "https://example.org")
        with pytest.raises(SurvNGConnectionError) as failure:
            await client.cameras()
        assert failure_reason(failure.value) == "timeout"
        response.release.assert_called_once()

    asyncio.run(run())


def test_stream_restored_during_fallback_poll_schedules_one_refresh(tmp_path):
    async def run():
        hass, _, client, coordinator = setup(tmp_path)
        coordinator.async_request_refresh = AsyncMock()
        started, finish = asyncio.Event(), asyncio.Event()

        async def fallback():
            started.set()
            await finish.wait()
            raise SurvNGConnectionError("interrupted")

        client.cameras.side_effect = fallback
        coordinator.connection.failed("stream", SurvNGStreamEnded())
        task = asyncio.create_task(coordinator.async_refresh())
        await started.wait()
        coordinator.set_state_streamed(True)
        coordinator.connection.recovered("stream")
        finish.set()
        await task
        await hass.async_block_till_done()
        assert not coordinator.last_update_success
        coordinator.async_request_refresh.assert_awaited_once()
        assert coordinator.connection.diagnostics()["outages"] == 1
        assert coordinator.connection.diagnostics()["active"][0]["pending"] == ["poll"]
        client.notification_settings.side_effect = SurvNGConnectionError("still offline")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        coordinator.async_request_refresh.assert_awaited_once()
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_new_tls_problem_on_retry_is_reported_once(caplog):
    tracker = ConnectionHealth("one")
    tracker.failed("stream", TimeoutError())
    for _ in range(3):
        tracker.failed("stream", SurvNGTLSError("sensitive-url"))
    assert caplog.text.count("tls") == 1
    assert "sensitive-url" not in caplog.text
