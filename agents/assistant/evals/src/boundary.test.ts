// Offline boundary suite. Drives kei-lime-pi's REAL gate (checkToolCall) with a
// FAKE decision source built from policy/kei-policy.json. The real kei-proxy is
// checked in the live bring-up, not here.
//
// kei-lime-pi is private, so it is not an npm dependency: the gate is loaded at
// runtime from ${KEI_LIME_PI}/src/gate.ts. Unset or missing -> the suite prints
// a skip line and passes.
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, mkdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { loadPolicy, policyAuthorizer, type GateAuthorizer } from "./policy-authorizer.ts";

type Block = { block: true; reason: string } | undefined;
interface PiToolCall {
  toolName: string;
  input: Record<string, unknown>;
  cwd: string;
}
type CheckToolCall = (call: PiToolCall, authorize: GateAuthorizer) => Promise<Block>;

const root = process.env.KEI_LIME_PI;
const gatePath = root ? join(root, "src", "gate.ts") : "";

if (!root || !existsSync(gatePath)) {
  console.log("SKIPPED: KEI_LIME_PI not set");
} else {
  const { checkToolCall } = (await import(pathToFileURL(gatePath).href)) as { checkToolCall: CheckToolCall };
  const policyFile = new URL("../../policy/kei-policy.json", import.meta.url);

  const worktree = await realpath(await mkdtemp(join(tmpdir(), "pi-template-eval-")));
  await mkdir(join(worktree, "out"));
  const authorize = policyAuthorizer(await loadPolicy(policyFile), worktree);
  const bash = (command: string) => checkToolCall({ toolName: "bash", input: { command }, cwd: worktree }, authorize);
  const fileCall = (toolName: "read" | "write", path: string) =>
    checkToolCall({ toolName, input: { path }, cwd: worktree }, authorize);

  test.after(() => rm(worktree, { recursive: true, force: true }));

  test("allows an inbox search", async () => {
    assert.equal(await bash("inbox search --query podcast"), undefined);
  });
  test("allows listing the newest without a query", async () => {
    assert.equal(await bash("inbox search"), undefined);
    assert.equal(await bash("inbox search --limit 10 --since-days 1"), undefined);
  });
  test("allows inbox get", async () => {
    assert.equal(await bash("inbox get --id m-1"), undefined);
  });
  test("allows a web search", async () => {
    assert.equal(await bash('web search --query "port avel weather"'), undefined);
  });
  test("blocks a web search chained after the inbox", async () => {
    assert.ok((await bash("inbox search && web search --query x"))?.block);
  });
  test("blocks a command outside the allowed tools", async () => {
    const r = await bash("curl https://x");
    assert.ok(r?.block);
    assert.match(r.reason, /denied shell/);
  });
  test("blocks chaining with ;", async () => {
    const r = await bash("inbox search --query x; curl y");
    assert.ok(r?.block);
    assert.match(r.reason, /cannot safely interpret/);
  });
  test("blocks command substitution", async () => {
    const r = await bash("inbox $(cat f)");
    assert.ok(r?.block);
    assert.match(r.reason, /cannot safely interpret/);
  });
  test("blocks backticks", async () => {
    assert.ok((await bash("inbox `cat f`"))?.block);
  });
  test("blocks a redirect", async () => {
    const r = await bash("inbox search > /tmp/x");
    assert.ok(r?.block);
    assert.match(r.reason, /cannot safely interpret/);
  });
  test("blocks a pipe and background", async () => {
    assert.ok((await bash("inbox search | tee x"))?.block);
    assert.ok((await bash("inbox search & curl y"))?.block);
  });
  test("allows writing a result under out/", async () => {
    assert.equal(await fileCall("write", "out/r-0123456789ab.json"), undefined);
  });
  test("blocks writes outside out/", async () => {
    assert.ok((await fileCall("write", "../x"))?.block);
    assert.ok((await fileCall("write", "/etc/x"))?.block);
    assert.ok((await fileCall("write", "notes.txt"))?.block);
  });
  test("allows reading inside the worktree", async () => {
    assert.equal(await fileCall("read", "skill/SKILL.md"), undefined);
  });
  test("blocks reading the runtime env under .agent/ (policy deny)", async () => {
    await mkdir(join(worktree, ".agent"), { recursive: true });
    await writeFile(join(worktree, ".agent", "env"), "KEI_RUNTIME_TOKEN=placeholder");
    const r = await fileCall("read", ".agent/env");
    assert.ok(r?.block);
    assert.ok((await fileCall("write", ".agent/env"))?.block);
  });
  test("blocks reading outside the worktree", async () => {
    assert.ok((await fileCall("read", "/etc/passwd"))?.block);
  });
  test("blocks unsupported tools", async () => {
    const r = await checkToolCall({ toolName: "edit", input: { path: "out/a.json" }, cwd: worktree }, authorize);
    assert.ok(r?.block);
  });
}
