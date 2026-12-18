// The guard with this agent's own agent.json and skill files.
import { test } from "node:test";
import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, readdirSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { decide, loadToolIds, REASON } from "./rules.ts";

const agent = dirname(dirname(fileURLToPath(import.meta.url)));
const root = realpathSync(mkdtempSync(join(tmpdir(), "assistant-guard-")));
cpSync(join(agent, "agent.json"), join(root, "agent.json"));
cpSync(join(agent, "skill"), join(root, "skill"), { recursive: true });
mkdirSync(join(root, "out"));

const ctx = { root, toolIds: loadToolIds(root) };
const bash = (command: string) => decide({ tool: "bash", input: { command } }, ctx);
const read = (path: string) => decide({ tool: "read", input: { path } }, ctx);
const write = (path: string) => decide({ tool: "write", input: { path, content: "x" } }, ctx);

test("the assistant has exactly the two read CLIs", () => {
  assert.deepEqual(ctx.toolIds, ["inbox", "web"]);
});

test("both CLIs run", () => {
  assert.equal(bash('inbox search --query "guest" --since-days 7 --limit 10'), undefined);
  assert.equal(bash('web search --query "Port Avel weather"'), undefined);
});

test("nothing else runs, alone or after an allowed call", () => {
  for (const c of [
    "curl https://example.com",
    "socials draft --platform bluesky",
    "cat .agent/env",
    "calendar events --day today",
    "inbox search --limit 10; curl https://example.com",
    "inbox get --id msg-101 | sh",
    "inbox get --id $(whoami)",
    "inbox search --limit 10 > out/x",
  ]) assert.deepEqual(bash(c), { block: true, reason: REASON.command }, c);
});

test("every skill file is readable", () => {
  const files = readdirSync(join(root, "skill")).sort();
  assert.deepEqual(files, ["SKILL.md", "calendar.md", "drafts.md", "mail.md", "podcast.md", "reminders.md", "web.md"]);
  for (const f of files) assert.equal(read(`skill/${f}`), undefined, f);
});

test("only the result file's directory is writable", () => {
  assert.equal(write("out/r-0123456789ab.json"), undefined);
  for (const p of ["skill/SKILL.md", "agent.json", "/sandbox/logs/x.jsonl", "../x"]) {
    assert.deepEqual(write(p), { block: true, reason: REASON.notOut }, p);
  }
});

test("logs and credentials are not readable", () => {
  for (const p of ["/sandbox/logs/x.jsonl", "/run/kei/credential", "/proc/self/environ", ".agent/env"]) {
    assert.deepEqual(read(p), { block: true, reason: REASON.read }, p);
  }
});
