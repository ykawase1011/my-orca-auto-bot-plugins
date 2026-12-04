import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execute = promisify(execFile);
const report = fileURLToPath(new URL("../report.py", import.meta.url));

export default {
  id: "slack-reporting",
  async setup(ctx) {
    const active = new Set();
    async function hook(phase, cwd) {
      try {
        const { stdout } = await execute(
          "python3", [report, "hook", "opencode2", phase], { cwd, timeout: 58_000 },
        );
        return stdout.trim() ? JSON.parse(stdout) : undefined;
      } catch {
        console.warn("slack-reporting: hook could not run, check local configuration and Python");
      }
    }
    await ctx.session.hook("prompt", ({ sessionID }) => {
      active.add(sessionID);
    });
    await ctx.session.hook("context", async (event) => {
      if (!active.has(event.sessionID)) return;
      const context = await hook("context", event.directory ?? ctx.location.directory);
      if (context && !event.system.some((part) => part.type === "text" && part.text === context)) {
        event.system.push({ type: "text", text: context });
      }
    });
    await ctx.session.hook("experimental.idle", async ({ sessionID, directory, background }) => {
      if (background.some((job) => job.sessionID === sessionID) || !active.delete(sessionID)) return;
      await hook("stop", directory ?? ctx.location.directory);
    });
  },
};
