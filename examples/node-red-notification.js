// Paste into a Node-RED Function node. Configure Events: all to put its
// "event data" output in msg.payload. An explicit msg.incident is also accepted.
const event = msg.incident || msg.payload?.event || msg.payload;
const incident = event?.data || event;
if (!incident?.incident_id || incident.reconciled) return null;

// "exclude": objects/people only; "only": motion-only; "include": all incidents.
const motionFilter = String("exclude");
// Empty means all object types. Example: ["person", "car", "dog"].
const objectTypes = [];
const normalize = value => String(value || "").trim().toLowerCase();
const allowedTypes = new Set(objectTypes.map(normalize).filter(Boolean));
function matches(item) {
    const classes = [
        ...(Array.isArray(item.classes) ? item.classes : []),
        ...(Array.isArray(item.objects) ? item.objects.map(object => object?.label) : [])
    ].map(normalize).filter(Boolean);
    const hasObjects = item.has_objects === true || classes.length > 0;
    if (!hasObjects) return motionFilter !== "exclude";
    return motionFilter !== "only" && (!allowedTypes.size || classes.some(type => allowedTypes.has(type)));
}
if (!matches(incident)) return null;

// Put optional camera/recognized-person/zone filters here, before notification mapping.
// Remember matches only after this node's filters. Images never consume the first alert.
const tag = incident.notification_tag || JSON.stringify([incident.server_id, incident.incident_id]);
const recent = context.get("survngMatchedTags") || [];
// A metadata revision after restart can refer to an already completed incident.
const completed = incident.state === "complete" && Array.isArray(incident.previous_matches)
    && incident.previous_matches.some(item => item.state === "complete"
        && item.camera_id === incident.camera_id && matches(item));
const initial = incident.delivery === "lifecycle" && !completed && !recent.includes(tag);
if (incident.delivery === "lifecycle") {
    context.set("survngMatchedTags", [...recent.filter(item => item !== tag), tag].slice(-512));
}
const data = {
    tag,
    alert_once: true,
    url: incident.event_url,
    clickAction: incident.event_url,
    push: { sound: initial ? "default" : "none" },
    actions: [{ action: "URI", title: "View incident", uri: incident.event_url }]
};
if (incident.image_url) data.image = incident.image_url;
msg.incident = incident;
msg.notification = {
    title: incident.title || incident.ai_title || incident.camera_name || incident.camera_id,
    message: incident.summary + (incident.state === "complete" ? " Incident complete." : ""),
    data
};
return msg;
