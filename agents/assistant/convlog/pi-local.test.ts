// End to end with the real Pi (this package's pinned devDependency): Pi loads
// convlog.ts with --no-session and talks to a loopback stub model. This is
// the only way to run Pi locally in this repo's tests:
//
//   - a clean environment: Pi gets only the variables listed in cleanEnv
//     (like `env -i`), so no key, token or proxy setting from the developer's
//     shell can reach it;
//   - a loopback stub model on 127.0.0.1, so no request leaves the machine.
//
// Invented conversation, temporary directories, dummy token only.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, statSync, writeFileSync } from "node:fs";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const piCli = join(here, "node_modules", "@earendil-works", "pi-coding-agent", "dist", "cli.js");
const CID = "0123456789abcdef";
const DUMMY = "kh_live_DUMMYdummy00";
const REPLY = `Three podcast emails. The token ${DUMMY} was in one.`;

type Stub = { url: string; requests: unknown[]; close: () => Promise<void> };

/** An OpenAI-compatible chat model on 127.0.0.1 that always gives REPLY. */
async function stubModel(): Promise<Stub> {
  const requests: unknown[] = [];
  const server = createServer((req: IncomingMessage, res: ServerResponse) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      if (req.method === "GET" && req.url?.endsWith("/models")) {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ object: "list", data: [{ id: "stub-model", object: "model" }] }));
        return;
      }
      if (req.method !== "POST" || !req.url?.endsWith("/chat/completions")) {
        res.writeHead(404).end();
        return;
      }
      const parsed = JSON.parse(body);
      requests.push(parsed);
      const base = { id: "stub-1", object: "chat.completion.chunk", created: 0, model: "stub-model" };
      if (parsed.stream) {
        res.writeHead(200, { "content-type": "text/event-stream" });
        res.write(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: { role: "assistant", content: REPLY }, finish_reason: null }] })}\n\n`);
        res.write(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: {}, finish_reason: "stop" }], usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 } })}\n\n`);
        res.end("data: [DONE]\n\n");
        return;
      }
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({
        ...base, object: "chat.completion",
        choices: [{ index: 0, message: { role: "assistant", content: REPLY }, finish_reason: "stop" }],
        usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
      }));
    });
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const port = (server.address() as AddressInfo).port;
  return { url: `http://127.0.0.1:${port}/v1`, requests, close: () => new Promise((r) => server.close(() => r())) };
}

/** Pi's whole environment: nothing inherited from the developer's shell. */
function cleanEnv(home: string, agentDir: string, logFile: string): NodeJS.ProcessEnv {
  return {
    HOME: home,
    PATH: dirname(process.execPath) + ":/usr/bin:/bin",
    TMPDIR: home,
    LANG: "C.UTF-8",
    TZ: "America/Denver",
    PI_CODING_AGENT_DIR: agentDir,
    PI_OFFLINE: "1",
    CONVLOG_FILE: logFile,
    CONVLOG_CORRELATION_ID: CID,
  };
}

test("real Pi, clean environment, loopback stub model: the log is written and redacted", { skip: !existsSync(piCli) && "npm ci first" }, async () => {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "convlog-pi-")));
  const home = join(base, "home");
  const agentDir = join(base, "pi");
  const work = join(base, "work");
  const logs = join(base, "logs");
  for (const d of [home, agentDir, work]) mkdirSync(d);
  mkdirSync(logs, { mode: 0o700 });
  chmodSync(logs, 0o700);
  const stub = await stubModel();
  try {
    writeFileSync(join(agentDir, "models.json"), JSON.stringify({
      providers: { "kei-model-profile": { baseUrl: stub.url, api: "openai-completions", apiKey: "kei-no-auth", models: [{ id: "stub-model" }] } },
    }), { mode: 0o600 });
    const logFile = join(logs, `${CID}.jsonl`);
    const env = cleanEnv(home, agentDir, logFile);
    const child = spawn(process.execPath, [
      piCli, "--no-extensions", "-e", join(here, "convlog.ts"), "--no-session",
      "--no-skills", "--no-context-files", "--no-mcp", "--tools", "read",
      "--provider", "kei-model-profile", "--model", "stub-model",
      "--print", "--", "what's in my inbox",
    ], { cwd: work, env, stdio: ["ignore", "pipe", "pipe"] });
    let out = "";
    let err = "";
    child.stdout.on("data", (b: Buffer) => (out += b));
    child.stderr.on("data", (b: Buffer) => (err += b));
    const code = await new Promise<number | null>((r) => child.on("exit", r));
    assert.equal(code, 0, `pi exited ${code}\n${err}`);
    assert.ok(out.includes("Three podcast emails."), out);

    assert.ok(stub.requests.length >= 1, "Pi asked the stub");
    const sent = JSON.stringify(stub.requests[0]);
    assert.ok(sent.includes("what's in my inbox"));

    assert.equal(statSync(logFile).mode & 0o777, 0o600);
    const lines = readFileSync(logFile, "utf8").trim().split("\n").map((l) => JSON.parse(l));
    for (const l of lines) assert.equal(l.correlation_id, CID);
    const events = lines.map((l) => l.event);
    for (const e of ["log_open", "provider_request", "message", "shutdown"]) assert.ok(events.includes(e), `${e} in ${events}`);
    const request = lines.find((l) => l.event === "provider_request");
    assert.ok(JSON.stringify(request.data.payload).includes("what's in my inbox"), "the payload as sent");
    const text = readFileSync(logFile, "utf8");
    assert.ok(text.includes("Three podcast emails."), "the model's reply");
    assert.ok(!text.includes(DUMMY), "the token in the reply is redacted");
    assert.ok(text.includes("[REDACTED:kei_token]"));
  } finally {
    await stub.close();
  }
});
