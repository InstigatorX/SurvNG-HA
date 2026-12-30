"""Typed SurvNG API records."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.helpers.json import json_bytes


class SurvNGPayloadError(ValueError):
    """Raised when SurvNG returns an incompatible payload."""


def _mapping(value: object, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SurvNGPayloadError(f"{field_name} must be an object")
    return value


@dataclass(frozen=True, slots=True)
class ServerStatus:
    instance_id: str
    lifecycle: str
    uptime_seconds: float
    cpu_percent: float
    memory_bytes: int
    storage_free_bytes: int
    cameras_total: int
    cameras_online: int
    cameras_recording: int
    detector: Mapping[str, Any] = field(default_factory=dict)
    mqtt: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def unavailable(cls, cameras: Mapping[str, CameraStatus]) -> ServerStatus:
        """Represent optional server metrics without hiding camera entities."""
        values = tuple(cameras.values())
        return cls(
            instance_id="unavailable",
            lifecycle="unavailable",
            uptime_seconds=0.0,
            cpu_percent=0.0,
            memory_bytes=0,
            storage_free_bytes=0,
            cameras_total=len(values),
            cameras_online=sum(1 for camera in values if camera.running),
            cameras_recording=sum(1 for camera in values if camera.recording),
        )

    @classmethod
    def from_payload(cls, payload: object) -> ServerStatus:
        data = _mapping(payload, "system status")
        resources = _mapping(data.get("resources", {}), "resources")
        storage = _mapping(data.get("storage", {}), "storage")
        cameras = _mapping(data.get("cameras", {}), "cameras")
        instance_id = str(data.get("instance_id") or "")
        if not instance_id:
            raise SurvNGPayloadError("system status is missing instance_id")
        return cls(
            instance_id=instance_id,
            lifecycle=str(data.get("lifecycle") or "running"),
            uptime_seconds=max(0.0, float(data.get("uptime_seconds") or 0.0)),
            cpu_percent=float(resources.get("cpu_load_percent") or 0),
            memory_bytes=int(resources.get("application_memory_bytes") or 0),
            storage_free_bytes=int(storage.get("free_bytes") or 0),
            cameras_total=int(cameras.get("total") or 0),
            cameras_online=int(cameras.get("online") or 0),
            cameras_recording=int(cameras.get("recording") or 0),
            detector=_mapping(data.get("detector", {}), "detector"),
            mqtt=_mapping(data.get("mqtt", {}), "mqtt"),
        )


@dataclass(frozen=True, slots=True)
class CameraStatus:
    id: str
    name: str
    running: bool
    connected: bool
    frame_fresh: bool
    detection_enabled: bool
    recording: bool
    onvif_connected: bool
    last_motion_at: str
    raw: Mapping[str, Any] = field(repr=False)

    @property
    def doorbell_enabled(self) -> bool:
        return self.raw.get("doorbell_enabled") is True

    @property
    def incident_notifications_enabled(self) -> bool:
        return self.raw.get("incident_notifications_enabled", True) is not False

    @property
    def recording_enabled(self) -> bool:
        """Desired recording state, independent of recorder health or camera power."""
        return bool(self.raw.get("recording_enabled", self.recording))

    @classmethod
    def from_payload(cls, payload: object) -> CameraStatus:
        data = _mapping(payload, "camera")
        camera_id = str(data.get("id") or "")
        if not camera_id:
            raise SurvNGPayloadError("camera is missing id")
        return cls(
            id=camera_id,
            name=str(data.get("name") or camera_id),
            running=bool(data.get("running")),
            connected=bool(data.get("connected")),
            frame_fresh=bool(data.get("frame_fresh")),
            detection_enabled=bool(data.get("detection_enabled")),
            recording=bool(data.get("recording")),
            onvif_connected=bool(data.get("onvif_connected")),
            last_motion_at=str(data.get("last_motion_at") or ""),
            raw=data,
        )


@dataclass(frozen=True, slots=True)
class SurvNGData:
    server: ServerStatus
    cameras: Mapping[str, CameraStatus]
    zones: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    recent_incidents: tuple[Incident, ...] = ()
    zone_notifications: Mapping[str, Mapping[str, bool | None]] = field(default_factory=dict)
    incident_notifications_enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class StreamSource:
    url: str
    transport: str
    source: str

    @classmethod
    def from_payload(cls, payload: object) -> StreamSource:
        data = _mapping(payload, "stream source")
        url = str(data.get("url") or data.get("stream_url") or "")
        if not url.startswith(("rtsp://", "rtsps://")):
            raise SurvNGPayloadError("stream source has no supported RTSP URL")
        return cls(
            url=url,
            transport=str(data.get("transport") or "rtsp"),
            source=str(data.get("source") or "live"),
        )


# Home Assistant refuses to record state attributes above 16 KiB. Leave room
# for the entity's own name and event type.
ENTITY_ATTRIBUTE_BUDGET = 14336
INCIDENT_EVENT_BUDGET = 32_768
_HEAVY_ENTITY_KEYS = ("camera_semantics", "identities")
_COMPACT_OBJECT_KEYS = ("id", "label", "confidence", "certainty")
_INCIDENT_EVENT_PRIORITY = (
    "incident_id", "camera_id", "server_id", "state", "revision", "delivery",
    "notification_tag", "event_url", "image_url", "title", "summary",
    "classes", "previous_matches", "zones", "people", "objects",
)


def _json_size(payload: dict) -> int:
    return len(json.dumps(payload, default=str, separators=(",", ":")).encode())


def _compact_subject(item: dict, *, keys: tuple[str, ...] = _COMPACT_OBJECT_KEYS) -> dict:
    compact = {
        key: item[key]
        for key in keys
        if key in item and item[key] not in (None, "", [], {})
    }
    zones: list[str] = []
    for zone in item.get("zones") or []:
        if zone and zone not in zones:
            zones.append(str(zone))
    for observation in item.get("observations") or []:
        if not isinstance(observation, dict):
            continue
        for zone in observation.get("zones") or []:
            if zone and str(zone) not in zones:
                zones.append(str(zone))
    if zones:
        compact["zones"] = zones
    return compact


def incident_bus_event_data(payload: dict) -> dict:
    """Keep the bus event within Home Assistant Recorder's event data limit."""
    if len(json_bytes(payload)) <= INCIDENT_EVENT_BUDGET:
        return payload

    stored = {"details_truncated": True}
    remaining = INCIDENT_EVENT_BUDGET - len(json_bytes(stored))
    for key in dict.fromkeys((*_INCIDENT_EVENT_PRIORITY, *payload)):
        if key not in payload or key == "details_truncated":
            continue
        value = payload[key]
        if key == "objects" and isinstance(value, list):
            value = [_compact_subject(item, keys=(*_COMPACT_OBJECT_KEYS, "observation_count"))
                     for item in value if isinstance(item, dict)]
        # The singleton's braces are replaced by one comma in the stored event.
        size = len(json_bytes({key: value})) - 1
        if size <= remaining:
            stored[key] = value
            remaining -= size
    return stored


def entity_event_attributes(payload: dict) -> dict:
    """Attributes small enough for the recorder to store on an event entity."""
    stored = {key: value for key, value in payload.items() if key not in _HEAVY_ENTITY_KEYS}
    objects = stored.get("objects")
    if isinstance(objects, list):
        stored["objects"] = [_compact_subject(item) for item in objects if isinstance(item, dict)]
    if _json_size(stored) > ENTITY_ATTRIBUTE_BUDGET:
        stored.pop("objects", None)
    if _json_size(stored) > ENTITY_ATTRIBUTE_BUDGET:
        stored.pop("event_ids", None)
    return stored


@dataclass(frozen=True, slots=True)
class Incident:
    incident_id: str
    camera_id: str
    state: str
    event_ids: tuple[int, ...]
    representative_event_id: int | None
    classes: tuple[str, ...]
    zones: tuple[str, ...]
    created_at: str
    trigger_source: str
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def revision(self) -> int:
        return int(self.details.get("revision", 0))

    def event_data(self, base_url: str) -> dict[str, Any]:
        event_id = self.representative_event_id
        event_url = self.details.get("event_url")
        incident_path = self.details.get("incident_path")
        if (not event_url or str(event_url).startswith("/")) and isinstance(incident_path, str) and incident_path.startswith("/incidents/"):
            event_url = f"{base_url.rstrip('/')}{incident_path}"
        return {
            **self.details,
            "title": next((value.strip() for key in ("title", "ai_title", "camera_name")
                           if isinstance(value := self.details.get(key), str) and value.strip()), self.camera_id),
            "incident_id": self.incident_id, "camera_id": self.camera_id,
            "state": self.state, "event_ids": list(self.event_ids),
            "representative_event_id": event_id, "classes": list(self.classes),
            "zones": list(self.zones), "created_at": self.created_at,
            "trigger_source": self.trigger_source,
            "event_url": event_url or (f"{base_url}/incidents?event_ids={event_id}" if event_id else f"{base_url}/incidents"),
        }

    @classmethod
    def from_payload(cls, payload: object) -> Incident:
        data = _mapping(payload, "incident")
        incident_id = str(data.get("incident_id") or "")
        camera_id = str(data.get("camera_id") or "")
        state = str(data.get("state") or "")
        if state == "active":
            # Schema 3 reports the incident's own state. Whether an active
            # incident is new depends on what this subscriber already knows.
            state = "updated"
        if not incident_id or not camera_id or state not in {"new", "updated", "complete"}:
            raise SurvNGPayloadError("incident identity or lifecycle state is invalid")
        representative = data.get("representative_event_id")
        return cls(
            incident_id=incident_id,
            camera_id=camera_id,
            state=state,
            event_ids=tuple(int(value) for value in data.get("event_ids", []) if str(value).isdigit()),
            representative_event_id=int(representative) if representative is not None else None,
            classes=tuple(str(value) for value in data.get("classes", []) if value),
            zones=tuple(str(value) for value in data.get("zones", []) if value),
            created_at=str(data.get("started_at") or data.get("created_at") or ""),
            trigger_source=str(data.get("trigger_source") or ""),
            details={key: data[key] for key in (
                "schema_version", "revision", "camera_name", "title", "ai_title", "summary",
                "objects", "identities", "people", "camera_semantics", "started_at",
                "last_activity_at", "completed_at", "updated_at", "duration_seconds",
                "event_count", "has_objects", "image_available", "image_revision",
                "initial_event_id", "initial_image_available", "changed_fields", "notifications_enabled", "event_url", "incident_path",
            ) if key in data},
        )

    @classmethod
    def from_feed_item(cls, payload: object) -> Incident:
        data = _mapping(payload, "incident feed item")
        # The feed's id matches MQTT incident_id; feed incident_id is a shorter key.
        incident_id = str(data.get("id") or data.get("incident_id") or "")
        camera_id = str(data.get("camera_id") or "")
        if not incident_id or not camera_id:
            raise SurvNGPayloadError("incident feed item is missing identity")
        representative = data.get("representative_event_id")
        return cls(
            incident_id=incident_id,
            camera_id=camera_id,
            # A persisted feed item can still belong to an active MQTT incident.
            state="updated",
            event_ids=tuple(int(item.get("id")) for item in data.get("events", []) if isinstance(item, Mapping) and item.get("id")),
            representative_event_id=int(representative) if representative is not None else None,
            classes=tuple(str(value) for value in data.get("labels", []) if value),
            zones=tuple(str(value) for value in data.get("zones", []) if value),
            created_at=str(data.get("start_at") or data.get("created_at") or ""),
            trigger_source=str(data.get("trigger_source") or ""),
        )
