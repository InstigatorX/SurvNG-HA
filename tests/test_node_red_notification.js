const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");

const source = readFileSync(join(__dirname, "../examples/node-red-notification.js"), "utf8");

function flow(types = []) {
    const run = new Function("msg", "context",
        source.replace("const objectTypes = []", "const objectTypes = " + JSON.stringify(types)));
    const context = new Map();
    return overrides => run({ payload: {
        incident_id: "41", notification_tag: "gate-41", camera_name: "Gate", camera_id: "gate",
        delivery: "lifecycle", state: "updated", classes: ["person"], summary: "Visitor", ...overrides
    } }, context)?.notification;
}

test("only the first matching lifecycle asks for sound", () => {
    const notify = flow(["person"]);
    assert.equal(notify({ state: "new", classes: [] }), undefined);
    assert.equal(notify({ classes: ["car"] }), undefined);
    assert.equal(notify({ delivery: "image" }).data.push.sound, "none");
    const first = notify({});
    assert.equal(first.title, "Gate");
    assert.equal(first.data.push.sound, "default");
    assert.equal(notify({ state: "complete" }).data.push.sound, "none");
    assert.equal(notify({ notification_tag: "second-server-41", state: "complete" }).data.push.sound, "default");
});

test("completed baseline stays quiet after a context reset unless the class is new", () => {
    const completed = { state: "complete", camera_id: "gate", classes: ["person"] };
    assert.equal(flow()({ state: "complete", previous_matches: [completed] }).data.push.sound, "none");
    assert.equal(flow(["person"])({ state: "complete",
        previous_matches: [{ ...completed, classes: ["car"] }] }).data.push.sound, "default");
});
