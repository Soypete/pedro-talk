import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { attach, openLog, type Logger } from "./convlog.ts";
import { knownSecrets, mark, redactText, redactValue } from "./redact.ts";

const CID = "0123456789abcdef";

// Invented conversations in temporary directories only.
function logDir(): string {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "convlog-")));
  const dir = join(base, "logs");
  mkdirSync(dir, { mode: 0o700 });
  chmodSync(dir, 0o700);
  return dir;
}

function lines(path: string): Record<string, any>[] {
  const text = readFileSync(path, "utf8");
  assert.ok(text === "" || text.endsWith("\n"), "the log ends with a whole line");
  return text.split("\n").filter((l) => l !== "").map((l) => JSON.parse(l));
}

type Handler = (event: any, ctx?: any) => Promise<unknown> | unknown;

function fakePi(): { api: any; emit: (name: string, event: any) => Promise<unknown> } {
  const handlers = new Map<string, Handler[]>();
  return {
    api: { on: (name: string, h: Handler) => handlers.set(name, [...(handlers.get(name) ?? []), h]) },
    emit: async (name, event) => {
      let last: unknown;
      for (const h of handlers.get(name) ?? []) last = await h({ type: name, ...event }, {});
      return last;
    },
  };
}

test("redaction cases (redaction-cases.jsonl)", () => {
  const cases = readFileSync(new URL("./redaction-cases.jsonl", import.meta.url), "utf8")
    .split("\n").filter((l) => l !== "").map((l) => JSON.parse(l));
  assert.ok(cases.length >= 10);
  for (const c of cases) assert.equal(redactText(c.input, c.known), c.want, c.name);
});

test("a private key block is redacted whole", () => {
  const key = ["-----BEGIN RSA PRIVATE KEY-----", "MIIBOgIBAAJBAK", "-----END RSA PRIVATE KEY-----"].join("\n");
  assert.equal(redactText(`before\n${key}\nafter`), `before\n${mark("private_key")}\nafter`);
});

test("secret keys and nested values are redacted, the rest is kept", () => {
  const v = redactValue({
    headers: { Authorization: "Bearer abcdefghijklmnop", "content-type": "application/json" },
    api_key: "anything-at-all",
    max_tokens: 512,
    token: "",
    messages: [{ role: "tool", content: "found kh_live_DUMMYdummy00 in the mail" }],
  }) as any;
  assert.equal(v.headers.Authorization, mark("field"));
  assert.equal(v.headers["content-type"], "application/json");
  assert.equal(v.api_key, mark("field"));
  assert.equal(v.max_tokens, 512);
  assert.equal(v.token, "");
  assert.equal(v.messages[0].content, `found ${mark("kei_token")} in the mail`);
});

test("known secrets come from secret-named variables only", () => {
  const k = knownSecrets({ MY_API_KEY: "abcdefgh1234", HOME: "/home/someone-long", SHORT_TOKEN: "abc" });
  assert.deepEqual(k, ["abcdefgh1234"]);
});

test("modes: 0600 file in a 0700 directory, whatever the umask", () => {
  const dir = logDir();
  const old = process.umask(0);
  try {
    const log = openLog(join(dir, `${CID}.jsonl`), CID);
    log.write("x");
    log.close();
  } finally {
    process.umask(old);
  }
  assert.equal(statSync(join(dir, `${CID}.jsonl`)).mode & 0o777, 0o600);
  assert.equal(statSync(dir).mode & 0o777, 0o700);
});

test("an existing file is reset to 0600 and appended to", () => {
  const dir = logDir();
  const p = join(dir, `${CID}.jsonl`);
  writeFileSync(p, `{"correlation_id":"${CID}","source":"run-task","event":"run_start"}\n`, { mode: 0o644 });
  chmodSync(p, 0o644);
  const log = openLog(p, CID);
  log.write("log_open");
  log.close();
  assert.equal(statSync(p).mode & 0o777, 0o600);
  assert.deepEqual(lines(p).map((l) => l.event), ["run_start", "log_open"]);
});

test("refuses a symlink, a group-readable directory, a bad id or a relative path", () => {
  const dir = logDir();
  writeFileSync(join(dir, "target.jsonl"), "");
  symlinkSync(join(dir, "target.jsonl"), join(dir, `${CID}.jsonl`));
  assert.throws(() => openLog(join(dir, `${CID}.jsonl`), CID));
  const open = logDir();
  chmodSync(open, 0o755);
  assert.throws(() => openLog(join(open, `${CID}.jsonl`), CID), /0700/);
  assert.throws(() => openLog(join(logDir(), "x.jsonl"), "../etc"), /CORRELATION_ID/);
  assert.throws(() => openLog("logs/x.jsonl", CID), /absolute/);
});

test("content: every event, in order, each with the correlation id, redacted", async () => {
  const dir = logDir();
  const p = join(dir, `${CID}.jsonl`);
  const log = openLog(p, CID, ["known-secret-value"]);
  const pi = fakePi();
  attach(pi.api, log);
  const payload = { model: "m", messages: [{ role: "user", content: "what's on my calendar today" }] };
  assert.equal(await pi.emit("before_provider_request", { payload }), undefined, "the payload is not changed");
  await pi.emit("after_provider_response", { status: 200, headers: { "set-cookie": "x" } });
  await pi.emit("turn_start", { turnIndex: 0, timestamp: 1 });
  await pi.emit("message_end", {
    message: { role: "assistant", content: [{ type: "thinking", thinking: "check the calendar" }, { type: "toolCall", name: "bash", arguments: { command: "calendar today" } }] },
  });
  assert.equal(await pi.emit("tool_call", { toolName: "bash", input: {} }), undefined, "the log does not block when healthy");
  await pi.emit("tool_execution_start", { toolCallId: "c1", toolName: "bash", args: { command: "calendar today" } });
  await pi.emit("tool_execution_end", { toolCallId: "c1", toolName: "bash", isError: false, durationMs: 12, result: { content: "Recording at 4 (known-secret-value)" } });
  await pi.emit("turn_end", { turnIndex: 0 });
  await pi.emit("agent_end", { messages: [] });
  await pi.emit("session_shutdown", { reason: "quit" });
  const got = lines(p);
  assert.deepEqual(got.map((l) => l.event), [
    "log_open", "provider_request", "provider_response", "turn_start", "message", "tool_start", "tool_end", "turn_end", "agent_end", "shutdown",
  ]);
  for (const [i, l] of got.entries()) {
    assert.equal(l.correlation_id, CID);
    assert.equal(l.source, "pi");
    assert.equal(l.seq, i + 1);
    assert.ok(!Number.isNaN(Date.parse(l.ts)));
  }
  assert.deepEqual(got[1].data.payload, payload);
  assert.equal(got[2].data.status, 200);
  assert.equal(got[2].data.headers, undefined, "response headers are not logged");
  assert.equal(got[4].data.message.content[0].thinking, "check the calendar");
  assert.equal(got[6].data.duration_ms, 12);
  assert.equal(got[6].data.result.content, `Recording at 4 (${mark("known")})`);
  assert.ok(!readFileSync(p, "utf8").includes("known-secret-value"));
});

test("a data field cannot replace the line's correlation id", () => {
  const dir = logDir();
  const p = join(dir, `${CID}.jsonl`);
  const log = openLog(p, CID);
  log.write("x", { correlation_id: "someone-else" });
  log.close();
  assert.equal(lines(p)[0].correlation_id, CID);
});

test("fails closed: a broken log blocks every tool call", async () => {
  const broken: Logger = { write() {}, close() {}, broken: () => true };
  const pi = fakePi();
  attach(pi.api, broken);
  const r = (await pi.emit("tool_call", { toolName: "bash", input: {} })) as any;
  assert.equal(r?.block, true);
});

test("the extension refuses to load without its variables", async () => {
  const { default: factory } = await import("./convlog.ts");
  const saved = { f: process.env.CONVLOG_FILE, c: process.env.CONVLOG_CORRELATION_ID };
  delete process.env.CONVLOG_FILE;
  delete process.env.CONVLOG_CORRELATION_ID;
  try {
    assert.throws(() => factory(fakePi().api), /required/);
  } finally {
    if (saved.f !== undefined) process.env.CONVLOG_FILE = saved.f;
    if (saved.c !== undefined) process.env.CONVLOG_CORRELATION_ID = saved.c;
  }
});

test("a killed run keeps every whole line written before the kill", async () => {
  const dir = logDir();
  const p = join(dir, `${CID}.jsonl`);
  const child = spawn(process.execPath, [
    "--input-type=module", "-e",
    `import { openLog } from ${JSON.stringify(new URL("./convlog.ts", import.meta.url).href)};
     const log = openLog(${JSON.stringify(p)}, ${JSON.stringify(CID)});
     const big = "x".repeat(20000);
     for (let i = 0; ; i++) { log.write("message", { i, big }); if (i === 50) process.stdout.write("ready\\n"); }`,
  ], { stdio: ["ignore", "pipe", "inherit"] });
  await new Promise<void>((resolve, reject) => {
    child.stdout.on("data", (b: Buffer) => b.toString().includes("ready") && resolve());
    child.on("exit", () => reject(new Error("child exited early")));
  });
  child.kill("SIGKILL");
  await new Promise((r) => child.on("exit", r));
  const got = lines(p);
  assert.ok(got.length > 50, `${got.length} lines`);
  got.forEach((l, i) => {
    assert.equal(l.correlation_id, CID);
    assert.equal(l.data.i, i);
  });
});

// A web search as Pi reports it: the tool's events, then the result message,
// then the next request with the result in its payload.
const SECRET_TEXT = "Harbour bridge reopened after repairs";
async function webRun(command: string, text: string, isError: boolean) {
  const p = join(logDir(), `${CID}.jsonl`);
  const log = openLog(p, CID);
  const pi = fakePi();
  attach(pi.api, log);
  const content = [{ type: "text", text }];
  await pi.emit("before_provider_request", { payload: { model: "m", messages: [{ role: "user", content: "the question" }] } });
  await pi.emit("message_end", { message: { role: "assistant", content: [{ type: "thinking", thinking: "I will search" }] } });
  await pi.emit("tool_execution_start", { toolCallId: "c1", toolName: "bash", args: { command } });
  await pi.emit("tool_execution_end", { toolCallId: "c1", toolName: "bash", isError, durationMs: 5, result: { content, details: { copy: text } } });
  await pi.emit("message_end", { message: { role: "toolResult", toolCallId: "c1", toolName: "bash", isError, content, details: { copy: text } } });
  const payload = { model: "m", messages: [{ role: "tool", content: text }, { role: "assistant", reasoning_content: text }] };
  await pi.emit("before_provider_request", { payload });
  assert.equal(payload.messages[0]!.content, text, "the request itself is not changed");
  await pi.emit("message_end", {
    message: { role: "assistant", content: [{ type: "thinking", thinking: `It says: ${text}` }, { type: "toolCall", name: "write", arguments: { content: "Pi's answer" } }] },
  });
  await pi.emit("session_shutdown", { reason: "quit" });
  return { raw: readFileSync(p, "utf8"), got: lines(p) };
}

test("web results are not kept: the query, the number of results and the answer are", async () => {
  const text = JSON.stringify({ items: [{ title: SECRET_TEXT, snippet: "x" }, { title: "Second title", snippet: "y" }] }) + "\n";
  for (const command of ['web search --query "harbour bridge"', '  web search --query "harbour bridge"']) {
    const { raw, got } = await webRun(command, text, false);
    for (const part of [SECRET_TEXT, "Second title"]) assert.ok(!raw.includes(part), part);
    const end = got.find((l) => l.event === "tool_end")!;
    assert.deepEqual(end.data.result, { not_kept: "web_results_not_kept", results: 2 });
    const message = got.find((l) => l.data?.message?.role === "toolResult")!.data.message;
    assert.deepEqual(message.content, { not_kept: "web_results_not_kept", results: 2 });
    const requests = got.filter((l) => l.event === "provider_request");
    assert.equal(requests[0]!.data.payload.messages[0].content, "the question", "before the search all is kept");
    assert.deepEqual(requests[1]!.data.payload, { model: "m", not_kept: "web_results_not_kept" });
    for (const kept of ["harbour bridge", "I will search", "Pi's answer"]) assert.ok(raw.includes(kept), kept);
  }
});

test("web output that is not the expected JSON is not kept either", async () => {
  for (const isError of [false, true]) {
    const { raw, got } = await webRun("web search --query a", `{"items":[{"title":"${SECRET_TEXT}`, isError);
    assert.ok(!raw.includes(SECRET_TEXT));
    assert.equal(got.find((l) => l.event === "tool_end")!.data.result.results, null);
  }
});

test("a failed or blocked web call and other tools are logged whole", async () => {
  for (const [command, text] of [
    ["web search --query a", '{"error":"search_http_503"}\n\nCommand exited with code 3'],
    ["web search --query a", "guard: web is off for this request"],
  ] as const) {
    const { got } = await webRun(command, text, true);
    assert.equal(got.find((l) => l.event === "tool_end")!.data.result.content[0].text, text);
    assert.equal(got.filter((l) => l.event === "provider_request")[1]!.data.payload.messages[0].content, text);
  }
  const { raw } = await webRun("inbox search", JSON.stringify({ items: [{ subject: "Invoice" }] }), false);
  assert.ok(raw.includes("Invoice") && !raw.includes("not_kept"));
});
