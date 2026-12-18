// Pi extension: block every tool call outside this agent's allowlist before
// kei-lime-pi sends it to Kei. Load it ahead of kei-lime-pi (cmd/piargs does).
// Kei answers "unmatched" for a shell command no policy names, and kei-lime-pi
// then lets Pi run it; path: permits never grant a file call. This guard closes
// both gaps: bash only for the agent.json toolIds, read only agent.json,
// skill/ and out/ (never .agent/env, which holds the runtime credential),
// write/edit only under out/, nothing else. When Pi loads it, it also checks
// Pi's environment and blocks every call if KEI_RUNTIME_TOKEN or
// KEI_SESSION_ID is present (the runtime credential belongs to the agent's
// kei-proxy only), KEI_PI_SESSION_MODE is not "owner" or
// KEI_RUNTIME_SOCKET_PATH is not absolute, BASH_ENV, ENV, SHELLOPTS, BASHOPTS
// or PS4 is set, a BASH_FUNC_* variable exists, or the first PATH entry other
// than Pi's bin dir is not .agent/bin.
// After a call whose source failed or that Kei refused (rules.ts callFailed),
// it blocks every further bash call until the next user prompt, so a failure is
// reported once and not retried.
// One Pi process uses either the web tool or the user's own data, never both
// (rules.ts OneSource). Web is off unless AGENT_WEB is "1", which only run-task
// sets, for a request without earlier answers or reminders.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { realpathSync } from "node:fs";
import { isAbsolute } from "node:path";
import { callFailed, checkEnv, checkShims, decide, loadToolIds, OneSource, REASON, shadowDirs, type Block } from "./rules.ts";

type Event = { toolName: string; input: unknown };
type Ctx = { cwd: string };

/**
 * Build the tool_call handler for root (the worktree holding agent.json). The
 * handler blocks every call if root or agent.json is unusable, a toolId has
 * no regular-file shim in root/.agent/bin or is also present in one of dirs
 * (Pi's bin dir and the system bin dirs by default), or env (Pi's process
 * environment by default) fails checkEnv: KEI_RUNTIME_TOKEN or KEI_SESSION_ID
 * present, not owner session mode or no absolute KEI_RUNTIME_SOCKET_PATH,
 * BASH_ENV, ENV, SHELLOPTS, BASHOPTS or PS4 set, a BASH_FUNC_* variable
 * present, or a PATH entry other than Pi's bin dir ahead of root/.agent/bin.
 */
export function createToolCallHandler(
  root: string | undefined,
  opts: { dirs?: string[]; env?: NodeJS.ProcessEnv } = {},
): (event: Event, ctx: Ctx) => Block | undefined {
  const env = opts.env ?? process.env;
  let config: { root: string; toolIds: string[] } | undefined;
  try {
    if (root === undefined || !isAbsolute(root)) throw new Error("root must be absolute");
    const real = realpathSync(root);
    const toolIds = loadToolIds(real);
    checkShims(real, toolIds, opts.dirs ?? shadowDirs(env));
    checkEnv(real, env);
    config = { root: real, toolIds };
  } catch {
    config = undefined;
  }

  return (event, ctx) => {
    try {
      if (!config) return { block: true, reason: REASON.error };
      // Pi resolves relative paths against ctx.cwd; the rules resolve them
      // against root. Refuse to run if the two differ.
      if (realpathSync(ctx.cwd) !== config.root) return { block: true, reason: REASON.error };
      const { toolName, input } = event;
      if (typeof toolName !== "string" || input === null || typeof input !== "object" || Array.isArray(input)) {
        return { block: true, reason: REASON.error };
      }
      return decide({ tool: toolName, input: input as Record<string, unknown> }, config);
    } catch {
      return { block: true, reason: REASON.error };
    }
  };
}

export default function (pi: ExtensionAPI) {
  const root = process.env.AGENT_ROOT ?? process.cwd();
  const handler = createToolCallHandler(root);
  const oneSource = new OneSource(process.env.AGENT_WEB === "1");
  let failed = false;
  pi.on("before_agent_start", async () => {
    failed = false;
    oneSource.newRequest();
    return undefined;
  });
  pi.on("tool_execution_end", async (e) => {
    if (callFailed({ tool: e.toolName, isError: e.isError, result: e.result })) failed = true;
  });
  pi.on("tool_call", async (event, ctx) => {
    const blocked = handler(event, ctx);
    if (blocked) return blocked;
    if (failed && event.toolName === "bash") return { block: true, reason: REASON.failed };
    try {
      return oneSource.check({ tool: event.toolName, input: event.input as Record<string, unknown> }, root);
    } catch {
      return { block: true, reason: REASON.error };
    }
  });
}
