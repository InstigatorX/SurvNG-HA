"""Native incident subscription, recovery, and notification image delivery."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, OrderedDict
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from homeassistant.core import callback

from .api import SurvNGAuthError, SurvNGError, SurvNGStreamEnded
from .connection import ConnectionHealth
from .incident_images import IncidentImages
from .models import Incident, SurvNGPayloadError

LOGGER = logging.getLogger(__name__)
IMAGE_CLEANUP_INTERVAL = 60 * 60
ZONE_ALERT_EVENT = "survng_zone_alert"
ZONE_ALERT_MAX_AGE = timedelta(minutes=2)
MAX_RECENT_ZONE_ALERTS = 8192
ZONE_ALERT_FIELDS = ("alert_id", "camera_id", "zone", "label", "observed_at", "confirmed_at")


class NativeIncidents:
    def __init__(self, hass, entry, client, *, connection: ConnectionHealth | None = None) -> None:
        self.connection = connection or ConnectionHealth(entry.entry_id)
        self.hass, self.entry, self.client = hass, entry, client
        self.incidents: OrderedDict[str, Incident] = OrderedDict()
        self.connected = False
        self.delivery_counts: Counter[str] = Counter()
        self._cursor = ""
        self._initialized = False
        self._listeners = []
        self._doorbell_listeners = []
        self._task = None
        self._cleanup_task = None
        self._image_tasks: dict[str, asyncio.Task] = {}
        self._image_slots = asyncio.Semaphore(2)
        self._images = IncidentImages(hass.config.media_dirs.get("local"), entry.entry_id)
        self._image_error = False
        self._image_progress: dict[str, tuple[str, float]] = {}
        self._image_counts = {"queued": 0, "downloaded": 0, "saved": 0, "delivered": 0, "failed": 0}
        self._last_image_failure: dict | None = None
        self._occupancy_expiries: dict[str, object] = {}
        self._seen_zone_alerts: OrderedDict[str, None] = OrderedDict()

    def image_diagnostics(self) -> dict:
        """Bounded operational state without image content, URLs, or raw errors."""
        now = time.monotonic()
        return {
            "local_media_configured": bool(self.hass.config.media_dirs.get("local")),
            "counts": dict(self._image_counts),
            "pending_incidents": sum(bool(item.details.get("image_pending")) for item in self.incidents.values()),
            "active_jobs": [
                {"incident_id": key, "stage": stage, "stage_age_seconds": round(now - started, 1)}
                for key, (stage, started) in self._image_progress.items()
            ],
            "last_failure": dict(self._last_image_failure) if self._last_image_failure else None,
        }

    def _image_stage(self, key: str, stage: str) -> None:
        self._image_progress[key] = (stage, time.monotonic())

    def _record_image_failure(self, key: str, error: Exception) -> None:
        self._image_counts["failed"] += 1
        self._last_image_failure = {
            "incident_id": key,
            "stage": self._image_progress.get(key, ("unknown", 0))[0],
            "error_type": type(error).__name__,
            "errno": error.errno if isinstance(error, OSError) else None,
        }

    def subscribe(self, listener):
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def subscribe_doorbell(self, listener):
        self._doorbell_listeners.append(listener)
        return lambda: self._doorbell_listeners.remove(listener)

    async def _cleanup_images(self) -> None:
        failed = False
        while True:
            try:
                await self.hass.async_add_executor_job(self._images.cleanup)
                failed = False
            except OSError:
                if not failed:
                    LOGGER.exception("Unable to expire SurvNG notification images")
                failed = True
            # Separate from reconnect sleeps; cancellation stops maintenance.
            try:
                await asyncio.wait_for(asyncio.Event().wait(), IMAGE_CLEANUP_INTERVAL)
            except TimeoutError:
                pass

    def start(self) -> None:
        self._cleanup_task = self.entry.async_create_background_task(
            self.hass, self._cleanup_images(), "SurvNG image retention", eager_start=False,
        )
        self._task = self.entry.async_create_background_task(
            self.hass, self._run(), "SurvNG incident stream", eager_start=False,
        )

    def _accept_state(self, kind: str, payload: object) -> None:
        """Feed streamed camera/server state to the coordinator."""
        runtime = getattr(self.entry, "runtime_data", None)
        if runtime is None:
            return
        coordinator = runtime.coordinator
        try:
            if kind == "cameras_state":
                coordinator.apply_cameras(payload)
            elif kind == "camera_state":
                coordinator.apply_camera(payload)
            else:
                coordinator.apply_system(payload)
                # A system summary proves the server streams state.
                coordinator.set_state_streamed(True)
        except SurvNGPayloadError:
            # One malformed status must not tear down incident delivery.
            LOGGER.debug("Ignoring malformed SurvNG %s payload", kind)

    def _stream_state_lost(self) -> None:
        runtime = getattr(self.entry, "runtime_data", None)
        if runtime is not None:
            runtime.coordinator.set_state_streamed(False)

    def _accept_occupancy(self, payload: object, *, live: bool) -> None:
        runtime = getattr(self.entry, "runtime_data", None)
        if runtime is None or not isinstance(payload, dict):
            return
        delay = runtime.mqtt.note_zone_occupancy(payload, live=live)
        if delay is None:
            self.delivery_counts["occupancy_ignored"] += 1
            return
        self.delivery_counts["occupancy_live" if live else "occupancy_replayed"] += 1
        runtime.coordinator.async_update_listeners()
        camera_id = str(payload.get("camera_id") or "")
        from homeassistant.helpers.event import async_call_later

        existing = self._occupancy_expiries.pop(camera_id, None)
        if existing:
            existing()

        @callback
        def refresh(_now) -> None:
            self._occupancy_expiries.pop(camera_id, None)
            current = getattr(self.entry, "runtime_data", None)
            if current is not None:
                current.coordinator.async_update_listeners()

        self._occupancy_expiries[camera_id] = async_call_later(self.hass, delay, refresh)

    async def stop(self) -> None:
        for cancel in self._occupancy_expiries.values():
            cancel()
        self._occupancy_expiries.clear()
        tasks = [task for task in (self._task, self._cleanup_task, *self._image_tasks.values()) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._image_tasks.clear()
        self.connected = False

    def _emit(self, incident: Incident, notify: bool) -> None:
        for listener in tuple(self._listeners):
            listener(incident, notify)

    def _accept_zone_alerts(self, alerts: object, incident: Incident, *, notify: bool) -> None:
        if not isinstance(alerts, list):
            return
        runtime = getattr(self.entry, "runtime_data", None)
        preferences = getattr(runtime, "notification_preferences", None)
        cutoff = datetime.now(UTC) - ZONE_ALERT_MAX_AGE
        for alert in alerts:
            if not isinstance(alert, dict) or not all(
                isinstance(alert.get(key), str) and alert[key].strip() for key in ZONE_ALERT_FIELDS
            ):
                continue
            alert_id = alert["alert_id"]
            if alert_id in self._seen_zone_alerts:
                self.delivery_counts["zone_alerts_duplicate"] += 1
                self._seen_zone_alerts.move_to_end(alert_id)
                continue
            enabled = alert.get("notifications_enabled", True)
            if not isinstance(enabled, bool):
                continue
            try:
                observed_at = datetime.fromisoformat(alert["observed_at"])
                confirmed_at = datetime.fromisoformat(alert["confirmed_at"])
            except ValueError:
                continue
            if observed_at.tzinfo is None or confirmed_at.tzinfo is None:
                continue
            if confirmed_at < cutoff:
                self.delivery_counts["zone_alerts_stale"] += 1
                continue
            # Baseline and muted alerts count as seen so later revisions cannot deliver them.
            self._seen_zone_alerts[alert_id] = None
            if len(self._seen_zone_alerts) > MAX_RECENT_ZONE_ALERTS:
                self._seen_zone_alerts.popitem(last=False)
            if not notify:
                self.delivery_counts["zone_alerts_baseline"] += 1
            elif not enabled or preferences is None or not preferences.locally_enabled(alert["camera_id"], alert["zone"]):
                self.delivery_counts["zone_alerts_muted"] += 1
            else:
                self.hass.bus.async_fire(ZONE_ALERT_EVENT, {
                    **{key: alert[key] for key in ZONE_ALERT_FIELDS},
                    "server_id": self.entry.entry_id,
                    "incident_id": incident.incident_id,
                    "event_url": incident.event_data(self.entry.data["url"])["event_url"],
                })
                self.delivery_counts["zone_alerts_fired"] += 1

    def accept(self, payload: object, *, notify: bool = True, snapshot: bool = False) -> None:
        try:
            incident = Incident.from_payload(payload)
            if incident.revision <= 0:
                raise SurvNGPayloadError("native incident has no revision")
        except (TypeError, ValueError) as error:
            raise SurvNGPayloadError("native incident payload is invalid") from error
        # A snapshot may already carry the incident revision that a lifecycle alert arrives with.
        if isinstance(payload, dict):
            self._accept_zone_alerts(payload.get("zone_alerts"), incident, notify=notify and not snapshot)
        previous = self.incidents.get(incident.incident_id)
        if previous is not None and previous.revision >= incident.revision:
            self.delivery_counts["duplicate_or_older"] += 1
            return
        if previous is None and isinstance(payload, dict) and payload.get("state") == "active":
            incident = replace(incident, state="new")
        details = {
            **incident.details,
            "image_url": previous.details.get("image_url") if previous else None,
            "initial_image_url": previous.details.get("initial_image_url") if previous else None,
            "final_image_url": previous.details.get("final_image_url") if previous else None,
            "image_pending": bool(incident.details.get("image_available")),
            "image_available": bool(previous and previous.details.get("image_url")),
            "delivery": "lifecycle",
        }
        incident = replace(incident, details=details)
        self.incidents[incident.incident_id] = incident
        self.incidents.move_to_end(incident.incident_id)
        while len(self.incidents) > 512:
            key, _ = self.incidents.popitem(last=False)
            task = self._image_tasks.pop(key, None)
            if task:
                task.cancel()
        self._emit(incident, notify)
        # At most one fetch per incident; catch up after each download.
        if (details["image_pending"] and incident.representative_event_id and notify
                and incident.incident_id not in self._image_tasks):
            self._image_counts["queued"] += 1
            self._image_stage(incident.incident_id, "queued")
            self._image_tasks[incident.incident_id] = self.entry.async_create_background_task(
                self.hass, self._fetch_images(incident.incident_id), "SurvNG incident image", eager_start=False,
            )

    async def _download_image(self, event_id: int) -> bytes:
        for attempt in range(3):
            try:
                return await self.client.incident_snapshot(event_id)
            except SurvNGAuthError:
                raise
            except (SurvNGError, SurvNGPayloadError, OSError, TimeoutError):
                if attempt == 2:
                    raise
                await asyncio.sleep(2 if attempt == 0 else 5)
        raise AssertionError("unreachable")

    async def _fetch_images(self, key: str) -> None:
        try:
            async with self._image_slots:
                while (incident := self.incidents.get(key)) is not None:
                    if not incident.details.get("image_pending"):
                        return
                    self._image_stage(key, "downloading")
                    body = await self._download_image(incident.representative_event_id)
                    self._image_counts["downloaded"] += 1
                    self._image_stage(key, "saving")
                    save = asyncio.ensure_future(self.hass.async_add_executor_job(
                        self._images.save, key, incident.revision, body,
                    ))
                    try:
                        url = await asyncio.shield(save)
                    except asyncio.CancelledError:
                        # Executor writes cannot be cancelled. Drain them before
                        # unload/removal can purge the entry's attachments.
                        await save
                        raise
                    self._image_counts["saved"] += 1
                    self._image_error = False
                    current = self.incidents.get(key)
                    if current is None:
                        return
                    details = dict(current.details)
                    # This is the first image actually delivered to HA; do not
                    # label a historical startup snapshot as the initial frame.
                    details["initial_image_url"] = details.get("initial_image_url") or url
                    if current.revision != incident.revision:
                        self.incidents[key] = replace(current, details=details)
                        continue
                    details.update(image_url=url, image_available=True, image_pending=False,
                                   final_image_url=url if current.state == "complete" else None,
                                   changed_fields=["image"], delivery="image")
                    enriched = replace(current, details=details)
                    self.incidents[key] = enriched
                    self._image_stage(key, "publishing")
                    self._emit(enriched, True)
                    self._image_counts["delivered"] += 1
                    return
        except SurvNGAuthError as error:
            self._record_image_failure(key, error)
            if not self._image_error:
                LOGGER.warning("Incident image authorization failed; requesting reauthentication")
                self._image_error = True
            self.entry.async_start_reauth(self.hass)
        except (SurvNGError, SurvNGPayloadError, OSError, TimeoutError) as error:
            self._record_image_failure(key, error)
            if not self._image_error:
                LOGGER.warning("Incident image unavailable; text notifications remain active", exc_info=True)
                self._image_error = True
        except Exception as error:
            self._record_image_failure(key, error)
            if not self._image_error:
                LOGGER.exception("Unexpected incident image failure")
                self._image_error = True
            raise
        finally:
            self._image_tasks.pop(key, None)
            self._image_progress.pop(key, None)

    async def _run(self) -> None:
        delay = 3
        while True:
            try:
                async for cursor, kind, payload in self.client.incident_events(self._cursor):
                    if kind == "incident_notifications_state":
                        if not isinstance(payload, dict) or payload.get("schema_version") != 3:
                            raise SurvNGPayloadError("incompatible native incident snapshot")
                        for item in payload.get("incidents", []):
                            self.accept(item, notify=self._initialized, snapshot=True)
                        self._initialized = True
                    elif kind == "incident_lifecycle":
                        self.accept(payload)
                    elif kind == "zone_alert_replay":
                        # A compact recovery fact never replaces the incident or triggers image work.
                        if self._cursor and isinstance(payload, dict) and payload.get("schema_version") == 3:
                            incident = Incident.from_payload(payload)
                            self._accept_zone_alerts(payload.get("zone_alerts"), incident, notify=True)
                    elif kind == "doorbell" and self.connected:
                        # Never ring a chime for history preceding connected.
                        for listener in tuple(self._doorbell_listeners):
                            listener(payload)
                    elif kind == "zone_occupancy":
                        self._accept_occupancy(payload, live=self.connected)
                    elif kind in {"cameras_state", "camera_state", "system_state"}:
                        self._accept_state(kind, payload)
                    elif kind == "connected":
                        if not self._initialized:
                            raise SurvNGPayloadError("SurvNG server needs native incident notification support")
                        self.connected = True
                        delay = 3
                        resumed = self.connection.recovered("stream")
                        runtime = getattr(self.entry, "runtime_data", None)
                        if resumed and runtime is not None and runtime.coordinator.last_update_success is False:
                            # The stream cannot repair a failed settings poll. Do not wait
                            # for the slower streamed polling interval to restore availability.
                            self.hass.async_create_task(runtime.coordinator.async_request_refresh())
                    # Advance only after processing, including unrelated events.
                    if cursor:
                        self._cursor = cursor
                raise SurvNGStreamEnded("SurvNG event stream ended")
            except asyncio.CancelledError:
                raise
            except SurvNGAuthError:
                self.connected = False
                self._stream_state_lost()
                self.entry.async_start_reauth(self.hass)
                return
            except (SurvNGError, SurvNGPayloadError, OSError) as error:
                self.connected = False
                self.connection.failed("stream", error)
                self._stream_state_lost()
                self.delivery_counts["reconnects"] += 1
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)
