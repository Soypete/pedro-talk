import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync, chmodSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { callFailed, checkEnv, decide, DENIED_PREFIXES, loadToolIds, piBinDir, REASON, RESERVED, shadowDirs } from "./rules.ts";
import guard, { createToolCallHandler } from "./guard.ts";

const AGENT = {
  id: "example",
  version: "0.1.0",
  instructions: "skill/SKILL.md",
  modelProfileId: "default",
  toolIds: ["inbox"],
  keiGroup: "pi-agent-example",
};

// fixture builds <tmp>/root (the worktree) and <tmp>/outside next to it.
function fixture(agent: unknown = AGENT): { root: string; outside: string } {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "guard-")));
  const root = join(base, "root");
  const outside = join(base, "outside");
  mkdirSync(join(root, "out"), { recursive: true });
  mkdirSync(join(root, "skill"), { recursive: true });
  mkdirSync(outside);
  writeFileSync(join(outside, "secret.txt"), "x");
  writeFileSync(join(root, "skill", "SKILL.md"), "skill");
  writeFileSync(join(root, "out", "existing.json"), "{}");
  writeFileSync(join(root, "agent.json"), typeof agent === "string" ? agent : JSON.stringify(agent));
  mkdirSync(join(root, ".agent", "bin"), { recursive: true });
  mkdirSync(join(root, "tools", "inbox"), { recursive: true });
  mkdirSync(join(root, ".git"), { recursive: true });
  writeFileSync(join(root, ".agent", "env"), "KEI_RUNTIME_TOKEN=planted");
  writeFileSync(join(root, ".agent", "bin", "inbox"), "#!/bin/sh\n", { mode: 0o755 });
  writeFileSync(join(root, "tools", "inbox", "main.go"), "package main");
  writeFileSync(join(root, ".git", "config"), "x");
  writeFileSync(join(root, "README.md"), "x");
  symlinkSync(join(root, ".agent", "env"), join(root, "out", "env.json"));
  symlinkSync(join(root, ".agent"), join(root, "out", "agentdir"));
  symlinkSync(outside, join(root, "link"));
  symlinkSync(join(outside, "secret.txt"), join(root, "out", "esc.json"));
  symlinkSync(join(outside, "new.json"), join(root, "out", "dangle.json"));
  symlinkSync(outside, join(root, "out", "dir"));
  return { root, outside };
}

// kei-lime-pi's tokenless owner mode, bound to this agent's own kei-proxy socket.
const OWNER = { KEI_PI_SESSION_MODE: "owner", KEI_RUNTIME_SOCKET_PATH: "/tmp/kei-test-agent/proxy/kei.sock" };
// The environment Pi runs with after start-herdr: the worktree's .agent/bin
// first on PATH, BASH_ENV and ENV unset, owner mode on this agent's socket.
const goodEnv = (r: string, extra: NodeJS.ProcessEnv = {}): NodeJS.ProcessEnv =>
  ({ PATH: `${join(r, ".agent", "bin")}:/usr/bin:/bin`, HOME: homedir(), ...OWNER, ...extra });
const handler = (r: string, dirs?: string[], env: NodeJS.ProcessEnv = goodEnv(r)) =>
  createToolCallHandler(r, { dirs, env });

const { root, outside } = fixture();
const ctx = { root, toolIds: ["inbox"] };
const bash = (command: unknown) => decide({ tool: "bash", input: { command } }, ctx);
const file = (tool: string, path: unknown) => decide({ tool, input: { path } }, ctx);

const NOT_ALLOWED = { block: true, reason: REASON.command };
const OUTSIDE = { block: true, reason: "guard: read not allowed" };
const NOT_OUT = { block: true, reason: "guard: write outside out/" };
const TOOL = { block: true, reason: "guard: tool not allowed" };
const ERROR = { block: true, reason: "guard: error" };

test("allows inbox search", () => {
  assert.equal(bash("inbox search --query invoices --max 5"), undefined);
  assert.equal(bash("inbox"), undefined);
  assert.equal(bash("  inbox search"), undefined);
  assert.equal(bash("inbox search --limit 10 --since-days 1"), undefined);
});

test("blocks curl", () => assert.deepEqual(bash("curl https://example.com"), NOT_ALLOWED));
test("blocks printenv", () => assert.deepEqual(bash("printenv"), NOT_ALLOWED));

test("blocks inboxx and inbox.sh (exact token)", () => {
  assert.deepEqual(bash("inboxx search"), NOT_ALLOWED);
  assert.deepEqual(bash("inbox.sh search"), NOT_ALLOWED);
  assert.deepEqual(bash("./inbox search"), NOT_ALLOWED);
  assert.deepEqual(bash("/bin/inbox search"), NOT_ALLOWED);
  assert.deepEqual(bash('"inbox" search'), NOT_ALLOWED);
  assert.deepEqual(bash("FOO=1 inbox search"), NOT_ALLOWED);
});

test("refuses cd before a tool, and the refusal says how to run it instead", () => {
  const r = bash('cd /sandbox/runs/r-0f0a4f723eef && inbox search --query "x" --limit 10');
  assert.deepEqual(r, NOT_ALLOWED);
  assert.deepEqual(bash("cd /sandbox/runs/r-0f0a4f723eef"), NOT_ALLOWED);
  assert.ok(r?.reason.startsWith("guard: command not allowed"));
  assert.match(r!.reason, /by itself/);
  assert.match(r!.reason, /no cd/);
});

test("blocks newline-separated second command", () => {
  assert.deepEqual(bash("inbox search\ncurl x"), NOT_ALLOWED);
  assert.deepEqual(bash("inbox search\rcurl x"), NOT_ALLOWED);
});

test("blocks $(), ;, |, > and the other metacharacters", () => {
  for (const c of [
    "inbox search $(curl x)", "inbox; curl x", "inbox | sh", "inbox > out/x",
    "inbox < /etc/passwd", "inbox & curl x", "inbox && curl x", "inbox `id`",
    "inbox ${HOME}", "inbox $HOME", "inbox (x)", "inbox {a,b}", "inbox \\\ncurl",
    "inbox \u0000x", "inbox\tsearch\u001bx",
  ]) {
    assert.deepEqual(bash(c), NOT_ALLOWED, c);
  }
});

test("blocks empty, oversized and non-string commands", () => {
  assert.deepEqual(bash(""), NOT_ALLOWED);
  assert.deepEqual(bash("   "), NOT_ALLOWED);
  assert.deepEqual(bash("inbox " + "a".repeat(4096)), NOT_ALLOWED);
  assert.deepEqual(bash(42), NOT_ALLOWED);
  assert.deepEqual(bash(undefined), NOT_ALLOWED);
  assert.deepEqual(decide({ tool: "bash", input: {} }, { root, toolIds: [] }), NOT_ALLOWED);
});

test("allows write out/r-0123456789ab.json", () => {
  assert.equal(file("write", "out/r-0123456789ab.json"), undefined);
  assert.equal(file("write", join(root, "out", "r-0123456789ab.json")), undefined);
  assert.equal(file("write", "out/existing.json"), undefined);
  assert.equal(file("edit", "out/existing.json"), undefined);
  assert.equal(file("write", "out/new/dir/r.json"), undefined);
});

test("blocks write skill/SKILL.md", () => {
  assert.deepEqual(file("write", "skill/SKILL.md"), NOT_OUT);
  assert.deepEqual(file("edit", "skill/SKILL.md"), NOT_OUT);
  assert.deepEqual(file("write", "agent.json"), NOT_OUT);
});

test("blocks write ../x", () => {
  assert.deepEqual(file("write", "../x"), NOT_OUT);
  assert.deepEqual(file("write", "out/../../x"), NOT_OUT);
  assert.deepEqual(file("write", "out/../agent.json"), NOT_OUT);
  assert.deepEqual(file("write", "out"), NOT_OUT);
  assert.deepEqual(file("write", "outside/x.json"), NOT_OUT);
  assert.deepEqual(file("write", join(outside, "x.json")), NOT_OUT);
});

test("blocks write through a symlink out of out/", () => {
  assert.deepEqual(file("write", "out/esc.json"), NOT_OUT);
  assert.deepEqual(file("write", "out/dangle.json"), NOT_OUT);
  assert.deepEqual(file("write", "out/dir/x.json"), NOT_OUT);
  assert.deepEqual(file("edit", "out/esc.json"), NOT_OUT);
});

test("blocks read /etc/passwd", () => {
  assert.deepEqual(file("read", "/etc/passwd"), OUTSIDE);
  assert.deepEqual(file("read", "../outside/secret.txt"), OUTSIDE);
});

test("blocks read via symlink escaping root", () => {
  assert.deepEqual(file("read", "link/secret.txt"), OUTSIDE);
  assert.deepEqual(file("read", "out/esc.json"), OUTSIDE);
  assert.deepEqual(file("read", "out/dangle.json"), OUTSIDE);
});

test("allows read of agent.json, skill/ and out/ only", () => {
  assert.equal(file("read", "skill/SKILL.md"), undefined);
  assert.equal(file("read", "./skill/SKILL.md"), undefined);
  assert.equal(file("read", "agent.json"), undefined);
  assert.equal(file("read", join(root, "agent.json")), undefined);
  assert.equal(file("read", "out/existing.json"), undefined);
  assert.equal(file("read", "out/r-0123456789ab.json"), undefined);
});

test("blocks read of the runtime env and other worktree files", () => {
  for (const p of [
    ".agent/env", "./.agent/env", "out/../.agent/env", join(root, ".agent", "env"),
    "out/env.json", "out/agentdir/env", ".agent/bin/inbox", ".agent",
    "tools/inbox/main.go", "guard/guard.ts", ".git/config", "README.md",
    "skill", "skill/", "out", ".", "agent.json/x",
  ]) {
    assert.deepEqual(file("read", p), OUTSIDE, p);
  }
});

test("blocks write of the runtime env", () => {
  assert.deepEqual(file("write", ".agent/env"), NOT_OUT);
  assert.deepEqual(file("write", "out/env.json"), NOT_OUT);
  assert.deepEqual(file("write", "out/agentdir/env"), NOT_OUT);
});

test("blocks paths Pi would rewrite (~, @, file:, unicode spaces, quotes)", () => {
  for (const p of ["~/.ssh/id_ed25519", "~", "@/etc/passwd", "file:///etc/passwd", "skill/SKILL .md", "out/a'b.json", "out/a b.json", "", 7]) {
    assert.deepEqual(file("read", p), OUTSIDE, String(p));
    assert.deepEqual(file("write", p), NOT_OUT, String(p));
  }
});

test("blocks unknown tool", () => {
  for (const t of ["grep", "find", "ls", "powershell", "mcp__x__y", "Bash", ""]) {
    assert.deepEqual(decide({ tool: t, input: { command: "inbox", path: "out/x.json" } }, ctx), TOOL, t);
  }
});

test("loadToolIds accepts the template agent.json", () => {
  assert.deepEqual(loadToolIds(root), ["inbox"]);
});

test("loadToolIds rejects bad agent.json", () => {
  const bad: unknown[] = [
    "not json",
    { ...AGENT, toolIds: [] },
    { ...AGENT, toolIds: ["a", "b", "c", "d", "e"] },
    { ...AGENT, toolIds: ["Inbox"] },
    { ...AGENT, toolIds: ["inbox;sh"] },
    { ...AGENT, toolIds: ["inbox", "inbox"] },
    { ...AGENT, toolIds: "inbox" },
    { ...AGENT, extra: 1 },
    { ...AGENT, toolIds: ["eval"] },
    { ...AGENT, toolIds: ["inbox", "exec"] },
    { ...AGENT, toolIds: ["env"] },
    { ...AGENT, toolIds: ["pi"] },
    { ...AGENT, toolIds: ["fd"] },
    { ...AGENT, toolIds: ["kei-proxy"] },
    { ...AGENT, toolIds: ["bash"] },
    { ...AGENT, toolIds: ["read"] },
    { ...AGENT, toolIds: ["rg"] },
    [AGENT],
  ];
  for (const a of bad) {
    const f = fixture(a);
    assert.throws(() => loadToolIds(f.root), Error, JSON.stringify(a));
  }
  assert.throws(() => loadToolIds(join(root, "missing")));
});

test("RESERVED holds builtins, keywords, wrappers and shadowed names", () => {
  for (const id of ["eval", "exec", "command", "builtin", "time", "source", "hash", "printf", "read", "if", "coproc",
    "env", "xargs", "sudo", "sh", "python3", "node", "pi", "fd", "rg", "kei-proxy"]) {
    assert.ok(RESERVED.has(id), id);
  }
  assert.ok(!RESERVED.has("inbox"));
});

test("RESERVED matches the Go validator's list", () => {
  const go = readFileSync(new URL("../internal/agentdef/agentdef.go", import.meta.url), "utf8");
  const block = /strings\.Fields\(`([^`]*)`\)/.exec(go);
  assert.ok(block, "reserved list not found in agentdef.go");
  assert.deepEqual([...RESERVED].sort(), block[1].split(/\s+/).filter(Boolean).sort());
});

test("blocks everything when a tool's shim is missing or not a regular file", () => {
  const missing = fixture();
  rmSync(join(missing.root, ".agent", "bin", "inbox"));
  assert.deepEqual(handler(missing.root)({ toolName: "bash", input: { command: "inbox" } }, { cwd: missing.root }), ERROR);

  const link = fixture();
  rmSync(join(link.root, ".agent", "bin", "inbox"));
  symlinkSync("/bin/sh", join(link.root, ".agent", "bin", "inbox"));
  assert.deepEqual(handler(link.root)({ toolName: "bash", input: { command: "inbox" } }, { cwd: link.root }), ERROR);

  const dir = fixture();
  rmSync(join(dir.root, ".agent", "bin", "inbox"));
  mkdirSync(join(dir.root, ".agent", "bin", "inbox"));
  assert.deepEqual(handler(dir.root)({ toolName: "read", input: { path: "agent.json" } }, { cwd: dir.root }), ERROR);
});

test("blocks everything when the shim is not executable by its owner", () => {
  const f = fixture();
  chmodSync(join(f.root, ".agent", "bin", "inbox"), 0o644);
  assert.deepEqual(handler(f.root, [])({ toolName: "bash", input: { command: "inbox" } }, { cwd: f.root }), ERROR);
  chmodSync(join(f.root, ".agent", "bin", "inbox"), 0o655);
  assert.deepEqual(handler(f.root, [])({ toolName: "read", input: { path: "agent.json" } }, { cwd: f.root }), ERROR);
  chmodSync(join(f.root, ".agent", "bin", "inbox"), 0o700);
  assert.equal(handler(f.root, [])({ toolName: "bash", input: { command: "inbox" } }, { cwd: f.root }), undefined);
});

test("blocks everything when a toolId is also in a directory ahead of or beside the shim", () => {
  const f = fixture();
  const piBin = mkdtempSync(join(tmpdir(), "guard-pibin-"));
  const sysBin = mkdtempSync(join(tmpdir(), "guard-sysbin-"));
  const empty = mkdtempSync(join(tmpdir(), "guard-empty-"));
  const call = (dirs: string[]) =>
    handler(f.root, dirs)({ toolName: "bash", input: { command: "inbox search" } }, { cwd: f.root });

  assert.equal(call([empty, join(empty, "missing")]), undefined);

  writeFileSync(join(piBin, "inbox"), "", { mode: 0o755 });
  assert.deepEqual(call([piBin, sysBin]), ERROR);

  writeFileSync(join(sysBin, "inbox"), "", { mode: 0o755 });
  assert.deepEqual(call([empty, sysBin]), ERROR);

  const linked = mkdtempSync(join(tmpdir(), "guard-link-"));
  symlinkSync("/bin/sh", join(linked, "inbox"));
  assert.deepEqual(call([linked]), ERROR);
});

test("shadow dirs default to Pi's bin dir and the system bin dirs", () => {
  const saved = process.env.PI_CODING_AGENT_DIR;
  try {
    process.env.PI_CODING_AGENT_DIR = "/custom/pi";
    const dirs = shadowDirs();
    assert.equal(dirs[0], "/custom/pi/bin");
    for (const d of ["/bin", "/usr/bin", "/sbin", "/usr/sbin", "/usr/local/bin", "/opt/homebrew/bin"]) assert.ok(dirs.includes(d), d);
    delete process.env.PI_CODING_AGENT_DIR;
    assert.equal(shadowDirs()[0], join(homedir(), ".pi", "agent", "bin"));
  } finally {
    if (saved === undefined) delete process.env.PI_CODING_AGENT_DIR;
    else process.env.PI_CODING_AGENT_DIR = saved;
  }
});

test("blocks everything when agent.json unreadable", () => {
  const f = fixture();
  chmodSync(join(f.root, "agent.json"), 0o000);
  const h = handler(f.root);
  chmodSync(join(f.root, "agent.json"), 0o644);
  assert.deepEqual(h({ toolName: "bash", input: { command: "inbox search" } }, { cwd: f.root }), ERROR);
  assert.deepEqual(h({ toolName: "read", input: { path: "skill/SKILL.md" } }, { cwd: f.root }), ERROR);

  const missing = handler(join(f.root, "nope"));
  assert.deepEqual(missing({ toolName: "bash", input: { command: "inbox" } }, { cwd: f.root }), ERROR);

  const invalid = handler(fixture({ ...AGENT, toolIds: [] }).root);
  assert.deepEqual(invalid({ toolName: "bash", input: { command: "inbox" } }, { cwd: f.root }), ERROR);

  assert.deepEqual(handler("relative/root")({ toolName: "bash", input: { command: "inbox" } }, { cwd: f.root }), ERROR);
});

test("handler applies the rules for a valid agent.json", () => {
  const f = fixture();
  const h = handler(f.root);
  assert.equal(h({ toolName: "bash", input: { command: "inbox search" } }, { cwd: f.root }), undefined);
  assert.deepEqual(h({ toolName: "bash", input: { command: "curl x" } }, { cwd: f.root }), NOT_ALLOWED);
  assert.equal(h({ toolName: "write", input: { path: "out/r-0123456789ab.json", content: "{}" } }, { cwd: f.root }), undefined);
  assert.deepEqual(h({ toolName: "ls", input: {} }, { cwd: f.root }), TOOL);
});

test("handler fails closed on a cwd other than the root or a malformed event", () => {
  const f = fixture();
  const h = handler(f.root);
  assert.deepEqual(h({ toolName: "write", input: { path: "out/x.json" } }, { cwd: join(f.root, "out") }), ERROR);
  assert.deepEqual(h({ toolName: "bash", input: { command: "inbox" } }, { cwd: "/nonexistent" }), ERROR);
  assert.deepEqual(h({ toolName: "bash", input: null }, { cwd: f.root }), ERROR);
  assert.deepEqual(h({ toolName: "bash", input: ["inbox"] }, { cwd: f.root }), ERROR);
  assert.deepEqual(h({ toolName: 5, input: {} } as never, { cwd: f.root }), ERROR);
});

const inboxCall = { toolName: "bash", input: { command: "inbox search" } };

test("blocks everything when BASH_ENV or ENV is set", () => {
  const f = fixture();
  assert.equal(handler(f.root, [], goodEnv(f.root))(inboxCall, { cwd: f.root }), undefined);
  for (const extra of [{ BASH_ENV: "/tmp/x.sh" }, { BASH_ENV: "" }, { ENV: "/tmp/x.sh" }, { ENV: "" }]) {
    const h = handler(f.root, [], goodEnv(f.root, extra));
    assert.deepEqual(h(inboxCall, { cwd: f.root }), ERROR, JSON.stringify(extra));
    assert.deepEqual(h({ toolName: "read", input: { path: "agent.json" } }, { cwd: f.root }), ERROR, JSON.stringify(extra));
  }
});

test("blocks everything unless the worktree's .agent/bin is first on PATH after Pi's bin dir", () => {
  const f = fixture();
  const shims = join(f.root, ".agent", "bin");
  const other = mkdtempSync(join(tmpdir(), "guard-other-"));
  const piDir = mkdtempSync(join(tmpdir(), "guard-pidir-"));
  const call = (env: NodeJS.ProcessEnv) => handler(f.root, [], env)(inboxCall, { cwd: f.root });
  const env = (path: string | undefined) => ({ ...OWNER, PI_CODING_AGENT_DIR: piDir, ...(path === undefined ? {} : { PATH: path }) });

  assert.equal(call(env(`${shims}:/usr/bin`)), undefined);
  assert.equal(call(env(shims)), undefined);
  assert.equal(call(env(`${join(piDir, "bin")}:${shims}:/usr/bin`)), undefined);
  assert.equal(call(env(`${shims}/:/usr/bin`)), undefined);

  for (const path of [
    `${other}:${shims}`, `/usr/bin:${shims}`, `:${shims}`, `.:${shims}`, `.agent/bin:${shims}`,
    `${join(piDir, "bin")}:${other}:${shims}`, `${join(f.root, "out")}:${shims}`, "", "/usr/bin:/bin",
  ]) {
    assert.deepEqual(call(env(path)), ERROR, path);
  }
  assert.deepEqual(call(env(undefined)), ERROR, "PATH unset");
});

test("a PATH entry that reaches .agent/bin through a symlink counts as .agent/bin", () => {
  const f = fixture();
  const link = join(mkdtempSync(join(tmpdir(), "guard-wtlink-")), "wt");
  symlinkSync(f.root, link);
  assert.equal(handler(f.root, [], { ...OWNER, PATH: `${join(link, ".agent", "bin")}:/usr/bin` })(inboxCall, { cwd: f.root }), undefined);
});

test("Pi's bin dir is computed from PI_CODING_AGENT_DIR the way Pi expands it", () => {
  assert.equal(piBinDir({ PI_CODING_AGENT_DIR: "~/x" }), join(homedir(), "x", "bin"));
  assert.equal(piBinDir({ PI_CODING_AGENT_DIR: "~" }), join(homedir(), "bin"));
  assert.equal(piBinDir({ PI_CODING_AGENT_DIR: "/custom/pi" }), "/custom/pi/bin");
  assert.equal(piBinDir({ PI_CODING_AGENT_DIR: "file:///custom/pi" }), "/custom/pi/bin");
  assert.equal(piBinDir({}), join(homedir(), ".pi", "agent", "bin"));
  assert.equal(piBinDir({ PI_CODING_AGENT_DIR: "" }), join(homedir(), ".pi", "agent", "bin"));
  assert.equal(shadowDirs({ PI_CODING_AGENT_DIR: "~/x" })[0], join(homedir(), "x", "bin"));
});

test("an expanded ~ Pi bin dir is skipped on PATH; the literal ~ form is not", () => {
  const f = fixture();
  const shims = join(f.root, ".agent", "bin");
  const call = (path: string) =>
    handler(f.root, [], { ...OWNER, PI_CODING_AGENT_DIR: "~/x", PATH: path })(inboxCall, { cwd: f.root });
  assert.equal(call(`${join(homedir(), "x", "bin")}:${shims}:/usr/bin`), undefined);
  assert.deepEqual(call(`~/x/bin:${shims}:/usr/bin`), ERROR);
});

test("checkEnv refuses a relative Pi bin dir", () => {
  const f = fixture();
  const shims = join(f.root, ".agent", "bin");
  assert.throws(() => checkEnv(f.root, { ...OWNER, PI_CODING_AGENT_DIR: "rel/pi", PATH: shims }));
  assert.doesNotThrow(() => checkEnv(f.root, { ...OWNER, PATH: shims }));
});

test("blocks everything when bash would import code: BASH_FUNC_*, SHELLOPTS, BASHOPTS or PS4", () => {
  const f = fixture();
  for (const extra of [
    { "BASH_FUNC_inbox%%": "() { echo hijack; }" }, { "BASH_FUNC_other%%": "() { :; }" }, { BASH_FUNC_x: "" },
    { SHELLOPTS: "xtrace" }, { SHELLOPTS: "" }, { BASHOPTS: "extdebug" }, { PS4: "$(id)" }, { PS4: "" },
  ]) {
    const h = handler(f.root, [], goodEnv(f.root, extra));
    assert.deepEqual(h(inboxCall, { cwd: f.root }), ERROR, JSON.stringify(extra));
  }
  for (const extra of [{ MY_PS4: "x" }, { XBASH_FUNC_x: "x" }, { SHELL: "/bin/zsh" }]) {
    assert.equal(handler(f.root, [], goodEnv(f.root, extra))(inboxCall, { cwd: f.root }), undefined, JSON.stringify(extra));
  }
});

test("blocks everything when Pi holds the runtime credential or a named session id", () => {
  const f = fixture();
  for (const extra of [
    { KEI_RUNTIME_TOKEN: "planted" }, { KEI_RUNTIME_TOKEN: "" }, { KEI_SESSION_ID: "sess" }, { KEI_SESSION_ID: "" },
  ]) {
    const h = handler(f.root, [], goodEnv(f.root, extra));
    assert.deepEqual(h(inboxCall, { cwd: f.root }), ERROR, Object.keys(extra).join());
    assert.deepEqual(h({ toolName: "read", input: { path: "agent.json" } }, { cwd: f.root }), ERROR, Object.keys(extra).join());
  }
});

test("blocks everything unless kei-lime-pi is in owner mode on an absolute socket path", () => {
  const f = fixture();
  const shims = join(f.root, ".agent", "bin");
  const call = (env: NodeJS.ProcessEnv) => handler(f.root, [], env)(inboxCall, { cwd: f.root });
  assert.equal(call({ PATH: shims, ...OWNER }), undefined);
  for (const env of [
    { PATH: shims, KEI_RUNTIME_SOCKET_PATH: OWNER.KEI_RUNTIME_SOCKET_PATH },
    { PATH: shims, ...OWNER, KEI_PI_SESSION_MODE: "named" },
    { PATH: shims, ...OWNER, KEI_PI_SESSION_MODE: "" },
    { PATH: shims, KEI_PI_SESSION_MODE: "owner" },
    { PATH: shims, ...OWNER, KEI_RUNTIME_SOCKET_PATH: "" },
    { PATH: shims, ...OWNER, KEI_RUNTIME_SOCKET_PATH: "rel/kei.sock" },
  ]) {
    assert.deepEqual(call(env), ERROR, `${env.KEI_PI_SESSION_MODE}|${env.KEI_RUNTIME_SOCKET_PATH}`);
  }
});

test("denies the credential mount, /proc and kei-proxy's state dir, also via a symlink or a bash argument", () => {
  assert.deepEqual([...DENIED_PREFIXES], ["/run/kei", "/proc", "/sandbox/kei"]);
  for (const p of ["/run/kei/credential", "/run/kei", "/proc/1/environ", "/proc/self/environ", "/sandbox/kei/kei.sock"]) {
    assert.deepEqual(file("read", p), OUTSIDE, p);
    assert.deepEqual(file("write", p), NOT_OUT, p);
  }
  const { root: r2 } = fixture();
  symlinkSync("/proc", join(r2, "out", "p"));
  const ctx2 = { root: r2, toolIds: ["inbox"] };
  assert.deepEqual(decide({ tool: "read", input: { path: "out/p/self/environ" } }, ctx2), OUTSIDE);
  assert.deepEqual(decide({ tool: "write", input: { path: "out/p/self/x" } }, ctx2), NOT_OUT);
  for (const c of ["inbox /run/kei/credential", "inbox --file /proc/self/environ", "inbox /sandbox/kei/kei.sock"]) {
    assert.deepEqual(bash(c), NOT_ALLOWED, c);
  }
  assert.equal(bash("inbox search --query podcast"), undefined);
});

test("a failed source or a Kei refusal is a failed call; correctable mistakes are not", () => {
  const end = (text: string, over: object = {}) =>
    callFailed({ tool: "bash", isError: true, result: { content: [{ type: "text", text }] }, ...over });
  const exit = (line: string, code: number) => `${line}\n\n\nCommand exited with code ${code}`;
  for (const text of [
    exit('{"error":"gmail_http_403","google_reason":"service_disabled"}', 3),
    exit('{"error":"source_error"}', 3),
    exit('{"error":"kei_denied","kei_reason":"no_matching_policy"}', 4),
    exit('{"error":"kei_connect_required"}', 5),
    "Kei local policy denied shell:inbox (policy_deny)",
    "Kei denied this tool call because local policy could not be checked",
    "Command timed out after 30 seconds",
    "",
  ]) assert.equal(end(text), true, text);
  for (const text of [
    exit('{"error":"invalid_limit"}', 2),
    exit('{"error":"not_found"}', 3),
    REASON.command,
    "Kei blocked this shell command before execution. Reformulate only if",
  ]) assert.equal(end(text), false, text);
  assert.equal(end(exit("x", 3), { isError: false }), false);
  assert.equal(end(exit("x", 3), { tool: "write" }), false);
});

test("after a failed call the guard blocks bash, not write, until the next prompt", async () => {
  const { root: r } = fixture();
  type Handler = (e: unknown, c: unknown) => Promise<{ block?: boolean; reason?: string } | undefined>;
  const on = new Map<string, Handler>();
  const old = { ...process.env };
  try {
    for (const k of Object.keys(process.env)) delete process.env[k];
    Object.assign(process.env, goodEnv(r), { AGENT_ROOT: r });
    guard({ on: (name: string, h: Handler) => on.set(name, h) } as never);
  } finally {
    for (const k of Object.keys(process.env)) delete process.env[k];
    Object.assign(process.env, old);
  }
  const call = (toolName: string, input: object) => on.get("tool_call")!({ toolName, input }, { cwd: r });
  const inbox = () => call("bash", { command: "inbox search --query a" });
  assert.equal(await inbox(), undefined);
  await on.get("tool_execution_end")!({ toolName: "bash", isError: true, result: { content: [{ type: "text", text: "Command exited with code 3" }] } }, {});
  assert.deepEqual(await inbox(), { block: true, reason: REASON.failed });
  assert.equal(await call("write", { path: "out/r-0123456789ab.json", content: "{}" }), undefined);
  // The allowlist still answers first.
  assert.equal((await call("bash", { command: "curl x" }))?.reason, REASON.command);
  await on.get("before_agent_start")!({}, {});
  assert.equal(await inbox(), undefined);
});

// Pi's extension API, reduced to what the guard uses, for an agent with inbox
// and web. env is Pi's environment besides the usual one.
function guarded(env: NodeJS.ProcessEnv = { AGENT_WEB: "1" }) {
  const { root: r } = fixture({ ...AGENT, toolIds: ["inbox", "web"] });
  writeFileSync(join(r, ".agent", "bin", "web"), "#!/bin/sh\n", { mode: 0o755 });
  type Handler = (e: unknown, c: unknown) => Promise<{ block?: boolean; reason?: string } | undefined>;
  const on = new Map<string, Handler>();
  const old = { ...process.env };
  try {
    for (const k of Object.keys(process.env)) delete process.env[k];
    Object.assign(process.env, goodEnv(r, env), { AGENT_ROOT: r });
    guard({ on: (name: string, h: Handler) => on.set(name, h) } as never);
  } finally {
    for (const k of Object.keys(process.env)) delete process.env[k];
    Object.assign(process.env, old);
  }
  const call = async (toolName: string, input: object) => (await on.get("tool_call")!({ toolName, input }, { cwd: r }))?.reason;
  return {
    bash: (command: string) => call("bash", { command }),
    read: (path: string) => call("read", { path }),
    edit: (path: string) => call("edit", { path }),
    write: (path: string) => call("write", { path }),
    prompt: () => on.get("before_agent_start")!({}, {}),
  };
}
const SEARCH = 'web search --query "a"';

test("after an inbox call web is blocked, also after the next prompt", async () => {
  const g = guarded();
  assert.equal(await g.bash("inbox search"), undefined);
  for (const c of [SEARCH, "  web search"]) assert.equal(await g.bash(c), REASON.mixed);
  await g.prompt();
  assert.equal(await g.bash(SEARCH), REASON.mixed);
  assert.equal(await g.bash("inbox get --id m-1"), undefined);
});

test("after a web call the inbox is blocked, also after the next prompt", async () => {
  const g = guarded();
  assert.equal(await g.bash(SEARCH), undefined);
  assert.equal(await g.bash("inbox search"), REASON.mixed);
  await g.prompt();
  assert.equal(await g.bash("inbox search"), REASON.mixed);
  assert.equal(await g.write("out/r-0123456789ab.json"), undefined);
});

test("calls of one answer, checked before any of them runs, cannot mix", async () => {
  const g = guarded();
  assert.deepEqual(await Promise.all([g.bash("inbox search"), g.bash(SEARCH)]), [undefined, REASON.mixed]);
});

test("an old result file is private: no web after reading one, none read in a web run", async () => {
  for (const open of ["read", "edit"] as const) {
    const first = guarded();
    assert.equal(await first[open]("out/existing.json"), undefined);
    assert.equal(await first.bash(SEARCH), REASON.mixed);
    const later = guarded();
    assert.equal(await later.bash(SEARCH), undefined);
    assert.equal(await later[open]("out/existing.json"), REASON.mixed);
  }
  const g = guarded();
  assert.equal(await g.read("skill/SKILL.md"), undefined);
  assert.equal(await g.bash(SEARCH), undefined);
});

test("web is blocked unless run-task turned it on", async () => {
  for (const env of [{}, { AGENT_WEB: "" }, { AGENT_WEB: "0" }, { AGENT_WEB: "true" }]) {
    const g = guarded(env);
    assert.equal(await g.bash(SEARCH), REASON.webOff);
    assert.equal(await g.bash("inbox search"), undefined);
  }
});

test("at most three web calls per request", async () => {
  const g = guarded();
  for (const c of [SEARCH, SEARCH, SEARCH]) assert.equal(await g.bash(c), undefined);
  assert.equal(await g.bash(SEARCH), REASON.webLimit);
  await g.prompt();
  assert.equal(await g.bash(SEARCH), undefined);
});

test("a command the allowlist refuses decides nothing", async () => {
  const g = guarded();
  assert.equal(await g.bash("inbox search; web search"), REASON.command);
  assert.equal(await g.bash(SEARCH), undefined);
});
