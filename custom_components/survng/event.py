"""SurvNG incident and doorbell event entities and automation events."""

from __future__ import annotations

from collections import OrderedDict
from typing import ClassVar

from homeassistant.components.event import EventDeviceClass, EventEntity

from . import SurvNGConfigEntry
from .entity import SurvNGEntity
from .models import entity_event_attributes, incident_bus_event_data
from .platform import setup_dynamic_camera_entities

EVENT_TYPE = "survng_incident"


async def async_setup_entry(hass, entry: SurvNGConfigEntry, async_add_entities) -> None:
    coordinator = entry.runtime_data.coordinator
    native = entry.runtime_data.incidents
    preferences = entry.runtime_data.notification_preferences
    entities: dict[str, SurvNGIncidentEvent] = {}
    # Each blueprint can select different cameras, stages and classes. Keep the
    # union for each pair so a class disappearing and returning stays quiet.
    history: OrderedDict[str, dict[tuple[str, str], set[str]]] = OrderedDict()

    def factory(camera_id: str):
        entity = SurvNGIncidentEvent(coordinator, native, camera_id)
        entities[camera_id] = entity
        latest = next((item for item in reversed(list(native.incidents.values())) if item.camera_id == camera_id), None)
        if latest is not None:
            entity.emit(latest.state, {
                **latest.event_data(entry.data["url"]), "reconciled": True,
                "notifications_enabled": latest.details.get("notifications_enabled", True)
                and preferences.allows(latest.camera_id, latest.zones),
            })
        return [entity]

    unsubscribe_entities = setup_dynamic_camera_entities(coordinator, async_add_entities, factory)

    def publish_incident(incident, notify: bool) -> None:
        payload = incident.event_data(entry.data["url"])
        payload["server_id"] = entry.entry_id
        payload["notification_tag"] = f"survng-{entry.entry_id}-{incident.incident_id}"
        payload["reconciled"] = not notify
        payload["notifications_enabled"] = incident.details.get("notifications_enabled", True) and preferences.allows(
            incident.camera_id, incident.zones,
        )
        entity = entities.get(incident.camera_id)
        if entity:
            entity.emit(incident.state, payload)
        if not payload["notifications_enabled"]:
            native.delivery_counts["muted"] += 1
            return
        matches = history.setdefault(incident.incident_id, {})
        history.move_to_end(incident.incident_id)
        if len(history) > 512:
            history.popitem(last=False)
        image = payload.get("delivery") == "image"
        if notify:
            if not image:
                payload["previous_matches"] = [
                    {"camera_id": camera, "state": state, "classes": sorted(labels)}
                    for (camera, state), labels in matches.items()
                ]
            hass.bus.async_fire(EVENT_TYPE, incident_bus_event_data(payload))
            native.delivery_counts["bus_image" if image else "bus_lifecycle"] += 1
        else:
            native.delivery_counts["baseline"] += 1
        if not image:
            matches.setdefault((incident.camera_id, incident.state), set()).update(incident.classes)

    unsubscribe_incidents = native.subscribe(publish_incident)
    for incident in native.incidents.values():
        publish_incident(incident, False)
    entry.async_on_unload(unsubscribe_entities)
    entry.async_on_unload(unsubscribe_incidents)
    _setup_doorbells(hass, entry, async_add_entities)


def _setup_doorbells(hass, entry: SurvNGConfigEntry, async_add_entities) -> None:
    coordinator = entry.runtime_data.coordinator
    native = entry.runtime_data.incidents
    doorbells: dict[str, SurvNGDoorbellEvent] = {}

    def doorbell_factory(camera_id: str):
        if not coordinator.data.cameras[camera_id].doorbell_enabled:
            return []
        doorbells[camera_id] = SurvNGDoorbellEvent(coordinator, camera_id)
        return [doorbells[camera_id]]

    def publish_doorbell(payload: object) -> None:
        if not isinstance(payload, dict) or payload.get("event_type") != "press":
            return
        camera_id = payload.get("camera_id")
        entity = doorbells.get(camera_id) if isinstance(camera_id, str) else None
        if entity is None or entity.camera is None or not entity.camera.doorbell_enabled:
            return
        # Only expose the press contract. Never copy arbitrary ONVIF data.
        data = {"server_id": entry.entry_id, "camera_id": camera_id, "event_type": "press"}
        for key, limit in (("pressed_at", 64), ("received_at", 64), ("source_topic", 1024)):
            value = payload.get(key)
            if isinstance(value, str):
                data[key] = value[:limit]
        if isinstance(queued := payload.get("incident_check_queued"), bool):
            data["incident_check_queued"] = queued
        entity.emit(data)
        hass.bus.async_fire("survng_doorbell", data)
        native.delivery_counts["doorbell_presses"] += 1

    entry.async_on_unload(setup_dynamic_camera_entities(coordinator, async_add_entities, doorbell_factory))
    entry.async_on_unload(native.subscribe_doorbell(publish_doorbell))


class SurvNGIncidentEvent(SurvNGEntity, EventEntity):
    _attr_name = "Incident"
    _attr_translation_key = "incident"
    _attr_event_types: ClassVar[list[str]] = ["new", "updated", "complete"]

    def __init__(self, coordinator, native, camera_id: str) -> None:
        super().__init__(coordinator, camera_id)
        self._attr_unique_id = f"{camera_id}_incident"

    def emit(self, event_type: str, payload: dict) -> None:
        # Home Assistant applies a 16 KiB limit to entity state attributes.
        self._trigger_event(event_type, entity_event_attributes(payload))
        # Initial reconciliation can run before async_add_entities registers us.
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()


class SurvNGDoorbellEvent(SurvNGEntity, EventEntity):
    _attr_name = "Doorbell"
    _attr_translation_key = "doorbell"
    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types: ClassVar[list[str]] = ["press"]

    def __init__(self, coordinator, camera_id: str) -> None:
        super().__init__(coordinator, camera_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{camera_id}_doorbell"

    @property
    def available(self) -> bool:
        return super().available and self.camera.doorbell_enabled

    def emit(self, payload: dict) -> None:
        self._trigger_event("press", payload)
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()
