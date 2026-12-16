"""Validate the shipped blueprint and real HA notification templates."""
import asyncio
from pathlib import Path

from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA, PLATFORM_SCHEMA
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template
from homeassistant.util.yaml import load_yaml

PATH = Path(__file__).parents[1] / "blueprints/automation/survng/incident_notifications.yaml"


def test_blueprint_schema_and_attachment_updates(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        blueprint = Blueprint(load_yaml(str(PATH)), schema=AUTOMATION_BLUEPRINT_SCHEMA, expected_domain="automation")
        inputs = BlueprintInputs(blueprint, {"use_blueprint": {
            "path": str(PATH), "input": {"notify_action": "notify.mobile_app_test"},
        }})
        inputs.validate()
        PLATFORM_SCHEMA(inputs.async_substitute())
        raw = load_yaml(str(PATH))
        template = Template(raw["actions"][0]["variables"]["notification_data"], hass)
        base = {"state": "new", "delivery": "lifecycle", "notification_tag": "incident-41"}
        first = template.async_render({"incident": base, "destination": "/lovelace"})
        assert first["tag"] == "incident-41"
        assert "image" not in first
        assert first["push"]["sound"] == "default"
        image = template.async_render({
            "incident": {**base, "delivery": "image", "image_url": "/media/local/41-1.jpg"},
            "destination": "/lovelace",
        })
        assert image["tag"] == first["tag"]
        assert image["image"] == "/media/local/41-1.jpg"
        assert image["push"]["sound"] == "none"
        assert image["alert_once"] is True
        condition = Template(raw["conditions"][0]["value_template"], hass)
        variables = {"selected_cameras": "gate", "selected_classes": "person,car",
                     "selected_states": ["new", "updated", "complete"]}
        trigger = {"event": {"data": {**base, "camera_id": "gate", "classes": ["person"]}}}
        assert condition.async_render({**variables, "trigger": trigger}) is True
        trigger["event"]["data"]["reconciled"] = True
        assert condition.async_render({**variables, "trigger": trigger}) is False
        await hass.async_block_till_done()
    asyncio.run(run())


def test_first_matching_lifecycle_alerts_even_after_other_classes_or_stages(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        raw = load_yaml(str(PATH))
        template = Template(raw["actions"][0]["variables"]["notification_data"], hass)
        condition = Template(raw["conditions"][0]["value_template"], hass)
        car = {"camera_id": "gate", "state": "new", "classes": ["car"]}
        person = {"camera_id": "gate", "state": "updated", "classes": ["person"]}

        def sound(history, state="updated", delivery="lifecycle", cameras="gate",
                  classes="person", stages=("new", "updated", "complete")):
            incident = {**person, "state": state, "delivery": delivery, "notification_tag": "incident-41",
                        "previous_matches": history}
            variables = {"selected_cameras": cameras, "selected_classes": classes, "selected_states": list(stages),
                         "incident": incident, "destination": "/lovelace", "trigger": {"event": {"data": incident}}}
            if not condition.async_render(variables):
                return None
            return template.async_render(variables)["push"]["sound"]

        assert sound([car]) == "default"
        assert sound([], state="complete") == "default"
        assert sound([person, car], state="complete") == "none"
        assert sound([car], classes="person,car") == "none"
        assert sound([car], classes="") == "none"
        assert sound([person], state="complete", stages=["complete"]) == "default"
        assert sound([{**person, "camera_id": "porch"}]) == "default"
        assert sound([], delivery="image") == "none"
        assert sound([], stages=["new"]) is None
        assert sound([], classes="car") is None
        assert sound([], cameras="porch") is None
        await hass.async_block_till_done()
    asyncio.run(run())
