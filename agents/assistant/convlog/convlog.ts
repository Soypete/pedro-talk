// Pi extension: the conversation log. cmd/runtask loads it last (after the
// guard and kei-lime-pi) and runs Pi with --no-session, so this file replaces
// Pi's session file. It appends one JSON line per event to CONVLOG_FILE
// (/sandbox/logs/<correlation_id>.jsonl), outside the run's worktree, where
// the guard lets Pi neither read nor write. Every line carries
// CONVLOG_CORRELATION_ID. The directory must be 0700 and the file is 0600,
// set explicitly whatever the umask. Every value is redacted (redact.ts)
// before it is written. Each line is written synchronously, so a run that is
// killed keeps every event up to the kill.
//
// Logged: each provider request payload as sent (before_provider_request),
// the response status, every message at its end (the user prompt, assistant
// messages with reasoning, text, tool calls, usage and stop reason, and tool
// results, including the guard's blocks), each tool execution with its
// arguments, result and duration, turn boundaries and shutdown. Pi's hooks
// give the parsed assistant message, not the raw response bytes; nothing the
// log needs is only in the raw bytes. The text of web search results is not
// kept (web.ts).
//
// Fails closed: if the log cannot be opened, loading throws and Pi exits; if
// a later write fails, every further tool call is blocked.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { closeSync, constants, fchmodSync, fstatSync, lstatSync, mkdirSync, openSync, writeSync } from "node:fs";
import { dirname, isAbsolute } from "node:path";
import { knownSecrets, redactValue } from "./redact.ts";
import { withoutWebResults } from "./web.ts";

const CORRELATION_ID = /^[a-z0-9][a-z0-9-]{0,63}$/;

export type Logger = { write(event: string, data?: Record<string, unknown>): void; close(): void; broken(): boolean };

/** Check (or create) the 0700 directory that holds path. */
function privateDir(dir: string): void {
  try {
    mkdirSync(dir, { mode: 0o700 });
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== "EEXIST") throw e;
  }
  const st = lstatSync(dir);
  if (!st.isDirectory()) throw new Error("convlog: log directory is not a directory");
  if (typeof process.getuid === "function" && st.uid !== process.getuid()) throw new Error("convlog: log directory has another owner");
  if ((st.mode & 0o777) !== 0o700) throw new Error("convlog: log directory is not 0700");
}

/**
 * Open path for appending (created 0600, never through a symlink) and return
 * a logger whose lines carry correlationId.
 */
export function openLog(path: string, correlationId: string, known: readonly string[] = [], now: () => Date = () => new Date()): Logger {
  if (!isAbsolute(path) || !path.endsWith(".jsonl")) throw new Error("convlog: CONVLOG_FILE must be an absolute .jsonl path");
  if (!CORRELATION_ID.test(correlationId)) throw new Error("convlog: bad CONVLOG_CORRELATION_ID");
  privateDir(dirname(path));
  const fd = openSync(path, constants.O_WRONLY | constants.O_APPEND | constants.O_CREAT | constants.O_NOFOLLOW, 0o600);
  try {
    fchmodSync(fd, 0o600);
    if (!fstatSync(fd).isFile()) throw new Error("convlog: log is not a regular file");
  } catch (e) {
    closeSync(fd);
    throw e;
  }
  let seq = 0;
  let failed = false;
  let open = true;
  return {
    write(event, data = {}) {
      if (!open || failed) return;
      seq++;
      const line = JSON.stringify({
        correlation_id: correlationId,
        source: "pi",
        seq,
        ts: now().toISOString(),
        event,
        data: redactValue(data, known),
      }) + "\n";
      try {
        const buf = Buffer.from(line, "utf8");
        let off = 0;
        while (off < buf.length) off += writeSync(fd, buf, off);
      } catch {
        failed = true;
      }
    },
    close() {
      if (open) {
        open = false;
        closeSync(fd);
      }
    },
    broken: () => failed,
  };
}

/** Register the logging handlers on pi. */
export function attach(pi: ExtensionAPI, plain: Logger): void {
  const log = withoutWebResults(plain);
  log.write("log_open", { pid: process.pid });
  pi.on("tool_call", async () => (log.broken() ? { block: true, reason: "convlog: the conversation log cannot be written" } : undefined));
  pi.on("before_provider_request", async (e) => {
    log.write("provider_request", { payload: e.payload });
    return undefined;
  });
  pi.on("after_provider_response", async (e) => log.write("provider_response", { status: e.status }));
  pi.on("turn_start", async (e) => log.write("turn_start", { turn: e.turnIndex }));
  pi.on("turn_end", async (e) => log.write("turn_end", { turn: e.turnIndex }));
  pi.on("message_end", async (e) => {
    log.write("message", { message: e.message });
    return undefined;
  });
  pi.on("tool_execution_start", async (e) =>
    log.write("tool_start", { tool_call_id: e.toolCallId, tool: e.toolName, args: e.args }));
  pi.on("tool_execution_end", async (e) =>
    log.write("tool_end", { tool_call_id: e.toolCallId, tool: e.toolName, is_error: e.isError, duration_ms: e.durationMs ?? null, result: e.result }));
  pi.on("agent_end", async () => log.write("agent_end"));
  pi.on("session_shutdown", async (e) => {
    log.write("shutdown", { reason: e.reason });
    log.close();
  });
}

export default function (pi: ExtensionAPI) {
  const path = process.env.CONVLOG_FILE;
  const cid = process.env.CONVLOG_CORRELATION_ID;
  if (!path || !cid) throw new Error("convlog: CONVLOG_FILE and CONVLOG_CORRELATION_ID are required");
  attach(pi, openLog(path, cid, knownSecrets(process.env)));
}
