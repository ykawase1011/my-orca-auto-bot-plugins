import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import plugin from "../slack-reporting/opencode2/index.js";

test("OpenCode context and idle hooks use only prompted sessions and leave replies alone", async (t) => {
  const root = mkdtempSync(join(tmpdir(), "slack-reporting-test-"));
  const saved = { ...process.env };
  t.after(() => {
    for (const key of ["ORCA_AGENT_SESSION_ID", "ORCA_BOT_TOOLS_TOKEN", "ORCA_SLACK_REPORT_CONFIG"]) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
    rmSync(root, { recursive: true });
  });
  const config = join(root, "config.json");
  writeFileSync(config, JSON.stringify({
    enabled: true, channel: "slack:TFIXTURE:CFIXTURE", app_author: "Fixture Bot",
    state_dir: join(root, "state"),
  }), { mode: 0o600 });
  Object.assign(process.env, {
    ORCA_AGENT_SESSION_ID: "fixture", ORCA_BOT_TOOLS_TOKEN: "fixture",
    ORCA_SLACK_REPORT_CONFIG: config,
  });
  const hooks = new Map();
  await plugin.setup({
    location: { directory: root },
    session: { hook(name, callback) { hooks.set(name, callback); } },
  });
  assert.deepEqual([...hooks.keys()], ["prompt", "context", "experimental.idle"]);
  const event = { sessionID: "session-a", system: [] };
  await hooks.get("context")(event);
  assert.equal(event.system.length, 0);
  await hooks.get("prompt")(event);
  await hooks.get("context")(event);
  await hooks.get("context")(event);
  assert.equal(event.system.length, 1);
  assert.match(event.system[0].text, /Slack reporting is loaded/);
  await hooks.get("experimental.idle")({ ...event, background: [{ sessionID: "session-a" }] });
  const continued = { ...event, system: [] };
  await hooks.get("context")(continued);
  assert.equal(continued.system.length, 1);
  await hooks.get("experimental.idle")({ ...event, background: [{ sessionID: "session-b" }] });
  const stopped = { ...event, system: [] };
  await hooks.get("context")(stopped);
  assert.equal(stopped.system.length, 0);
});
