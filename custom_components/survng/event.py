"""SurvNG incident event entities and automation events."""

from __future__ import annotations

from collections import OrderedDict
from typing import ClassVar

from homeassistant.components.event import EventEntity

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
