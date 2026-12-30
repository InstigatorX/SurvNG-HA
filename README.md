# SurvNG for Home Assistant

Local Home Assistant integration for SurvNG cameras, clean snapshots, live
streams, controls, activity state and incident automations.

## Prerequisites

- Home Assistant 2025.12 or newer.
- A reachable SurvNG URL including its base path. Use the HTTPS endpoint when
  TLS is enabled, for example `https://survng.example.com/survng` (or
  `https://SERVER:8088/survng` for direct access).
- A SurvNG API token with `read` and `camera:control` scopes. Create it in
  **SurvNG → Admin → General → API** and copy the secret when shown.
- SurvNG with native incident notification schema 3 support (update both server
  and integration together). MQTT is optional for motion/object activity overlays;
  incident notifications do not require MQTT.
- A configured Home Assistant local media directory for notification attachments.

Disable SurvNG's legacy Home Assistant MQTT discovery before enabling this
integration, otherwise Home Assistant will show duplicate devices.

## Install

Copy `custom_components/survng` into Home Assistant's `config/custom_components`
directory and restart Home Assistant. Then open **Settings → Devices & services
→ Add integration**, search for **SurvNG**, and enter the server URL and API
token. HACS custom-repository installation can use this repository's root.

## Behavior

An authenticated native event stream supplies incident lifecycle notifications
and, on servers that support it, live camera and server state. HTTP polling then
only refreshes zone and notification settings every 5 minutes; without stream
state (older servers, or while the stream reconnects) it reconciles server and
camera state at the configured interval (30 seconds by default).
Optional MQTT supplies motion/object activity overlays. Clean camera images are
fetched on demand; live streams use SurvNG's credential-safe go2rtc descriptor.

Each incident updates its camera's event entity. When its zone notifications are
enabled, it also fires `survng_incident` with:

- Stable `incident_id`, `camera_id`, `server_id`, `notification_tag`, and `revision`.
- `state`: `new`, `updated`, or `complete`; readable `title` and factual `summary`.
- `objects` (class, confidence, zones, observation count), `people`, and `identities`
  (recognition confidence/status). Observation counts are not unique person counts.
- `started_at`, `last_activity_at`, `completed_at`, and `duration_seconds`.
- `image_url`, `initial_image_url`, `final_image_url`, `image_pending`, and
  `image_available`. These are authenticated HA media URLs, not SurvNG credentials.
- `event_url`, `changed_fields`, and `delivery` (`lifecycle` or `image`).
- `notifications_enabled`, evaluated against the HA zone switches at delivery.

When an incident event exceeds Home Assistant Recorder's 32 KiB limit, the
integration compacts detection details, prioritizes notification fields, and
sets `details_truncated`. Use `event_url` to open the full incident in SurvNG.

Text is delivered immediately. Image download completion fires another event
with the same incident revision and notification tag, with `delivery: image`.
`initial_image_url` preserves the first image fetched during live delivery;
`final_image_url` is supplied once a completed revision's image is fetched.
A cover is fetched from the representative event at download time; a delayed
fetch can therefore see a refinement that already replaced the original cover.
Cached attachment files themselves are immutable per revision. Images are limited
to 10 MiB each; the per-entry cache retains at most 512 files / 128 MiB / seven
days, with cleanup on startup, hourly, and when new images arrive. Expiry may
lag by up to one hour while HA is running. Removing the integration deletes its
cached attachments. Older attachment links may expire.
Images unavailable during a storage/network outage do not prevent text delivery.

Reconnect uses the last processed stream cursor. SurvNG journals recent lifecycle
state in its local database directory, allowing a recovery snapshot after server
restart or replay-history expiry. Revisions suppress duplicate delivery. The
first connection after HA setup/reload populates event entities without sending
historical notifications; later reconnects deliver changed/missed incidents.
SurvNG v3 selects the 200 most recent incidents before applying notification filters.
Incidents outside that retained window cannot be recovered by this stream.

The event entity's “What happened” value identifies the lifecycle stage; its
`summary` attribute describes the detections. For notification automations, use
`survng_incident` rather than entity state changes, which also reflect baseline
reconciliation.

## Doorbell presses

On SurvNG v3.1 servers with native doorbell support, open **Admin → Cameras**,
select the camera, enable ONVIF and tick **This camera is a doorbell**. Its
Home Assistant device gains a **Doorbell** event entity. Leave MQTT discovery
off. Older servers continue to deliver incidents without a doorbell entity.

For a chime automation, use this Home Assistant trigger with your camera ID.

```yaml
triggers:
  - trigger: event
    event_type: survng_doorbell
    event_data:
      camera_id: front-door
      event_type: press
```

Each live press fires once, including presses during the incident cooldown
or while incident notifications are muted. The event also includes `server_id`,
`pressed_at`, `received_at`, `source_topic` and `incident_check_queued`. Filter
by `server_id` as well if several servers share a camera ID. Reconnecting
skips missed presses so old events cannot ring the chime.

## Server notification settings

SurvNG's **API & MQTT/HA → MQTT/HA → General** settings apply to both native HA
and MQTT incident delivery. **Exclude motion-only incidents** filters live,
replayed, and recovered motion-only notifications before they reach HA; subsequent
person/object updates still arrive. **Notification URL** supplies the public
SurvNG base URL used for incident links, including a reverse-proxy path prefix.
Leave it blank to use the integration's configured API URL. Image downloads keep
using the API connection; attachments remain authenticated HA media URLs.

## Zone notification switches

Each configured zone gets a **Zone - {name} notifications** switch on its camera
device. Switches default to on and share the setting saved in SurvNG under
Zone config → **HA/MQTT Notifications**, below **Exclude from EMA**.
Changes made in SurvNG appear in HA on its next metadata refresh.
Existing HA-local muted zones are migrated when the integration loads against a
server supporting this setting; older servers retain HA-local controls.
Toggle them from the camera device page, a dashboard, or a Node-RED HA Action
node using `switch.turn_on` / `switch.turn_off` with the switch entity as target.

- If all zones matched by an incident are off, the integration suppresses its
  `survng_incident` bus deliveries, including image updates and completion.
- If any matched zone is on, the whole incident passes. Matching uses the
  incident's aggregate zone list.
- Incidents with no matched zone still pass; use the motion/object filters in
  the Node-RED function to narrow those notifications.
- Each zone preference belongs to its camera, even when zone names are repeated.
- The camera's Incident entity still updates while muted. Detection and recording
  continue normally. Switches also apply to the optional notification blueprint.

Existing Node-RED flows listening for `survng_incident` need no extra switch
check. Turning a zone back on permits future deliveries without replaying past
ones. Turning it off does not retract notifications already sent to a phone.
New zones are discovered during HTTP reconciliation. Removed zones become
unavailable, and retain their preference if re-added with the same camera/name.

## Zone alert automations

On SurvNG servers that supply confirmed zone alerts, Home Assistant fires
`survng_zone_alert` when incident detection confirms a matching camera, zone,
and object class. This works with on-demand tracking. The camera and zone
notification switches apply. Use the occupancy sensor to check current presence.

```yaml
triggers:
  - trigger: event
    event_type: survng_zone_alert
    event_data:
      camera_id: lower-garage
      zone: Driveway
      label: car
```

The event data also includes `alert_id`, `server_id`, `incident_id`, `event_url`,
`observed_at`, and `confirmed_at`. Use `server_id` to select a specific SurvNG
config entry when multiple servers have the same camera name. SurvNG records
the first qualifying alert for each zone and class in a camera episode. Home
Assistant deduplicates recent alerts by ID. Resumed stream delivery can include
alerts confirmed within the last two minutes. Startup and recovery snapshots
establish the incident baseline silently.

Use the **Zone** binary sensor for current presence. It can stay on across
several detections, so a second object may produce no state change. Use
`survng_zone_alert` for a confirmed detection. The native stream supplies
both without MQTT. The separate per-camera Motion and Object activity sensors
use MQTT.

With a server supporting zone recovery, a full snapshot restores fresh occupancy
for the remaining fail-safe interval. If the ordinary replay buffer rolls over
during a disconnect, the same server process can also send missed zone alerts
from the last two minutes. Starting HA or restarting the server does not replay
old alerts. Download integration diagnostics and check
`native_incidents.delivery_counts` for occupancy updates, reconnects, muted
or duplicate alerts and HA bus events since the integration loaded. A bus event
does not confirm that a phone received a notification.

## Node-RED notifications

Use the Home Assistant WebSocket nodes in Node-RED; no MQTT node is required:

1. Add **Events: all**, select your HA server, and set **Event Type** to
   `survng_incident`. Set its **event data** output to `msg.payload`.
2. Add a **Function** node with [the notification mapper](examples/node-red-notification.js).
   Set `motionFilter` to `"exclude"` (default) for object/person detections,
   `"only"` for motion-only incidents, or `"include"` for all incidents.
   Set `objectTypes` to an allowlist such as `["person", "car"]`; leave it `[]`
   to allow all object classes. A match on any class passes the whole incident.
   Labels are case-insensitive. Add camera/recognized-person/zone filters before
   the notification mapping as desired.
3. Add a Home Assistant **Action** node, select your `notify.mobile_app_*` action,
   and set **Data** to the JSONata expression `notification`. This reads the
   object prepared in `msg.notification`; no JSON string interpolation is needed.
   Keep **Block Input Overrides** enabled so the incoming HA event payload cannot
   override the configured action or notification data. The **Action** field must
   contain your actual notification action; selecting a device alone is not enough.
4. Use a Debug node on `msg.incident` to inspect the detection information in the event.

If Node-RED reports `ValidationError: "action" is not allowed to be empty`, open
the Action node and select a valid action such as `notify.mobile_app_your_phone`.
The Function node supplies notification content; it does not select the phone or
set `msg.payload.action`. Deploy the flow after changing the Action node.

Motion filtering uses detection evidence (`has_objects` / `classes`), not the
trigger source: motion can initiate an incident that later detects a person.
Each update is evaluated independently, so excluding an initial motion-only
event still allows a later object detection and its image through. Apply the
same Function node to lifecycle and image deliveries. The Function requests
sound on the first matching lifecycle delivery and remembers up to 512 tags
in node context. Clearing that context can cause a later update to sound again.
The object allowlist applies to incidents with detected objects. Motion-only
incidents are controlled separately by `motionFilter`; for people and cars only,
use `motionFilter = "exclude"` and `objectTypes = ["person", "car"]`.

Both lifecycle and image deliveries matter: an image delivery can share the same
`revision` as its preceding text delivery. Do not discard it merely because the
revision matches. Use `notification_tag` for replacement, and if your flow adds
its own deduplication, include `delivery` and `image_url` alongside the revision.

The HA integration repairs its connection to SurvNG. A separate Node-RED-to-HA
WebSocket outage can still miss event-bus messages; those messages are not a
persistent notification queue. Node-RED can inspect the latest incident entity
attributes on reconnect if your flow needs additional reconciliation.

The [Events: all](https://zachowj.github.io/node-red-contrib-home-assistant-websocket/node/events-all.html)
and [Action](https://zachowj.github.io/node-red-contrib-home-assistant-websocket/node/action.html)
node documentation describes these settings. The flow remains yours to route
notifications, select devices, and apply presence or time-of-day rules.

## Device notifications

Copy `blueprints/automation/survng/incident_notifications.yaml` into the matching
Home Assistant blueprints directory, reload automations, and create an automation
from **SurvNG incident notifications**. Select your `notify.mobile_app_*` action;
optionally filter cameras, classes, and stages. The blueprint replaces one
notification per incident. It requests sound on the first lifecycle event
matching the selected cameras, classes and stages, even if that event is an
update or completion. Keep all stages selected to catch late detections.
The integration supplies `previous_matches` grouped by camera and stage for
up to 512 recent incidents. Startup history, image updates and subsequent
matches stay quiet. To upgrade existing automations, replace the blueprint
and reload automations. Update any copied Node-RED Function code separately.

HA must be reachable by the Companion app for attachments to load away from home.
The default click target is the configured SurvNG incident URL; use the blueprint's
URL override for a HA dashboard or externally reachable destination if needed.

The attachment and replacement behavior follows the Companion app's
[attachment](https://companion.home-assistant.io/docs/notifications/notification-attachments/)
and [notification](https://companion.home-assistant.io/docs/notifications/notifications-basic/)
contracts. Actual phone delivery still needs acceptance testing on your devices.

## Connection diagnostics

After setup, the integration records connection outages separately for each
SurvNG server. Overlapping transport failures from polling and the incident
stream that start within 30 seconds share one warning and outage number.
Authentication uses Home Assistant's reauthentication flow.

Download the integration diagnostics and look under `connection` for active
outages and the last 32 recoveries since the entry loaded. Each record includes
UTC timestamps, elapsed seconds, pending sources, attempt counts and the first
and latest failure categories. Duration measures the time from HA observing
the first failure until every affected source succeeds, including retry delays.
The records exclude URLs, tokens and exception text.

To include successful reconnections in the Home Assistant log during a soak
test, set `custom_components.survng.connection` to `info` under `logger.logs`.
A stream reconnect requests a prompt refresh if polling is still unavailable.

## Troubleshooting

- **Invalid authentication:** create a replacement token with both `read` and
  `camera:control`, then use Home Assistant's reauthentication prompt.
- **TLS certificate error:** Home Assistant verifies HTTPS certificates by
  default. Install the CA that issued a private/self-signed SurvNG certificate
  in the Home Assistant host/container, then keep **Verify TLS certificate**
  enabled. Disable it only on a trusted private network when installing the CA
  is not practical; this weakens protection against man-in-the-middle attacks.
- **Still image works but video does not:** verify Home Assistant can reach the
  RTSP address returned by SurvNG's go2rtc stream-source endpoint.
- **Duplicate devices:** disable legacy MQTT discovery in SurvNG and remove its
  old retained discovery entities.
- **Camera unavailable:** camera power and current-frame availability are
  independent of the SurvNG server's overall availability.

Removing the config entry stops the native stream and image tasks, unsubscribes
optional MQTT listeners, and unloads every entity platform. Removing files alone is not sufficient; remove the entry first.

Notification links from updated SurvNG servers open a dedicated responsive
incident page with evidence, summary, playback, and an ongoing incident's live
camera link. The stable incident path preserves the original incident identity
when its representative event changes. Public Notification URL settings take
precedence; otherwise the integration resolves the path against its API base URL.

### Camera incident notification switch

Each camera has an **Incident notifications** switch. It controls the server's
**Motion/Object → HA/MQTT Options → Send incident notifications** setting for
both native HA and MQTT incident lifecycle messages. Detection and recording
continue while notifications are disabled. Update SurvNG to a version supporting
`/api/cameras/{camera_id}/incident-notifications`; the token requires
`camera:control` to change the switch.

The **SurvNG server device** also has an **Incident notifications** switch that
controls all cameras together. It mirrors the global setting under
**API & MQTT/HA → MQTT/HA → General** and leaves per-camera and zone preferences
intact. It requires the same `camera:control` scope and an updated SurvNG server;
on older servers the switch is unavailable.
