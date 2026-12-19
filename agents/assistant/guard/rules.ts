// Pure allowlist decisions for Pi tool calls. Every path that is not an explicit
// allow returns a block; callers treat a thrown error as a block too.
import { lstatSync, readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { delimiter, dirname, isAbsolute, join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

export type Block = { block: true; reason: string };

export const REASON = {
  tool: "guard: tool not allowed",
  command:
    "guard: command not allowed. Run one tool command by itself, such as `inbox search --limit 10`: no cd before it, and no &&, ;, | or redirects. You already run in the right folder",
  read: "guard: read not allowed",
  notOut: "guard: write outside out/",
  error: "guard: error",
  failed: "guard: an earlier call failed, so no more tool commands run. Write the result file now, with that call's error code as the reason",
  webOff: "guard: web is off for this request. Write the result file now, with the reason web_off",
  webLimit: "guard: no more web calls for this request. Answer with what you have",
  mixed: "guard: one request uses the web or the user's own data, never both. Write the result file now with what you have",
} as const;

const block = (reason: string): Block => ({ block: true, reason });

const MAX_COMMAND_BYTES = 4096;
const MAX_PATH_BYTES = 4096;
const MAX_AGENT_JSON_BYTES = 16 * 1024;
const MAX_TOOLS = 4;
const TOOL_ID = /^[a-z][a-z0-9_-]{0,31}$/;
const AGENT_KEYS = new Set(["id", "version", "instructions", "modelProfileId", "toolIds", "keiGroup"]);

/**
 * Names a toolId may not take: anything bash runs before or instead of the
 * .agent/bin shim (builtins, keywords), exec wrappers that would run another
 * program, shells and interpreters, and binaries Pi puts ahead of PATH
 * (~/.pi/agent/bin holds pi, fd and rg). Keep in sync with internal/agentdef.
 */
export const RESERVED: ReadonlySet<string> = new Set([
  // bash builtins and keywords
  "alias", "bg", "bind", "break", "builtin", "caller", "case", "cd", "command", "compgen", "complete",
  "compopt", "continue", "coproc", "declare", "dirs", "disown", "do", "done", "echo", "elif", "else",
  "enable", "esac", "eval", "exec", "exit", "export", "false", "fc", "fg", "fi", "for", "function",
  "getopts", "hash", "help", "history", "if", "in", "jobs", "kill", "let", "local", "logout", "mapfile",
  "popd", "printf", "pushd", "pwd", "read", "readarray", "readonly", "return", "select", "set", "shift",
  "shopt", "source", "suspend", "test", "then", "time", "times", "trap", "true", "type", "typeset",
  "ulimit", "umask", "unalias", "unset", "until", "wait", "while",
  // exec wrappers, shells, interpreters and names shadowed by Pi's PATH
  "env", "xargs", "nice", "nohup", "timeout", "sudo", "doas", "su", "stdbuf", "setsid", "chroot",
  "nsenter", "unshare", "busybox", "sh", "bash", "zsh", "dash", "ksh", "fish", "python", "python3",
  "node", "perl", "ruby", "pi", "fd", "rg", "kei-proxy",
]);

// Shell metacharacters (; | & $ ` < > ( ) { } \), all ASCII control
// characters (newline, CR, tab, NUL, ESC, ...) and DEL.
const FORBIDDEN_COMMAND = /[;|&$`<>(){}\\\u0000-\u001f\u007f]/;

// Pi rewrites paths before use (strips a leading "@", expands "~", decodes
// file: URLs, swaps unicode spaces, and read tries NFD, curly-quote and
// " AM." variants). Accepting only this plain ASCII set makes the path the
// guard checks the path Pi opens.
const SAFE_PATH = /^[A-Za-z0-9._/-]+$/;

/**
 * Paths no tool call may touch, before or after symlinks are followed, even
 * where an allow would otherwise match: the mounted Kei runtime credential
 * (/run/kei, read only by kei-proxy's launcher), /proc (kei-proxy runs as the
 * same uid, so /proc/<pid>/environ would show its token) and kei-proxy's state
 * dir in the sandbox. A bash command naming one is refused too.
 */
export const DENIED_PREFIXES: readonly string[] = ["/run/kei", "/proc", "/sandbox/kei"];

const underDenied = (p: string) => DENIED_PREFIXES.some((d) => p === d || p.startsWith(d + sep));

/**
 * Decide one tool call. Returns undefined to let the call through to the next
 * extension (kei-lime-pi), or a block with a fixed reason.
 */
export function decide(
  call: { tool: string; input: Record<string, unknown> },
  ctx: { root: string; toolIds: string[] },
): Block | undefined {
  switch (call.tool) {
    case "bash":
      return commandAllowed(call.input.command, ctx.toolIds) ? undefined : block(REASON.command);
    case "read":
      return readAllowed(ctx.root, call.input.path) ? undefined : block(REASON.read);
    case "write":
    case "edit":
      return writeAllowed(ctx.root, call.input.path) ? undefined : block(REASON.notOut);
    default:
      return block(REASON.tool);
  }
}

/** The tool that sends text to the internet. Every other tool is private. */
const WEB_TOOL = "web";
const MAX_WEB_CALLS = 3;

/**
 * Which data an allowed call uses: the web, or the user's own ("private"). A
 * file under out/ may hold an earlier answer about email, so opening one is
 * private. undefined: neither.
 */
function sourceOf(call: { tool: string; input: Record<string, unknown> }, root: string): "web" | "private" | undefined {
  if (call.tool === "bash") return firstWord(call.input.command as string) === WEB_TOOL ? "web" : "private";
  if (call.tool !== "read" && call.tool !== "edit") return undefined;
  const r = resolveIn(root, call.input.path);
  return r && strictlyUnder(r.target, join(r.realRoot, "out")) ? "private" : undefined;
}

/**
 * Keeps text of the user's own data out of web calls: text in an email can ask
 * for a search. The first call decides which of the two Pi may use until it
 * exits, not only until the next prompt, because what it read stays in its
 * context. check runs before the call does, so calls of one answer cannot mix.
 * Web calls also need webOn and are limited per request.
 */
export class OneSource {
  #used: "web" | "private" | undefined;
  #webCalls = 0;
  readonly #webOn: boolean;

  constructor(webOn: boolean) {
    this.#webOn = webOn;
  }

  /** A new user prompt: a new request in the same context. */
  newRequest(): void {
    this.#webCalls = 0;
  }

  /** Decide a call that decide() allows. */
  check(call: { tool: string; input: Record<string, unknown> }, root: string): Block | undefined {
    const source = sourceOf(call, root);
    if (source === undefined) return undefined;
    if (source === "web" && !this.#webOn) return block(REASON.webOff);
    if (this.#used !== undefined && this.#used !== source) return block(REASON.mixed);
    if (source === "web" && this.#webCalls >= MAX_WEB_CALLS) return block(REASON.webLimit);
    this.#used = source;
    if (source === "web") this.#webCalls++;
    return undefined;
  }
}

/**
 * Whether a finished tool call means this request's tools cannot work: the
 * tool's source failed or Kei refused. The model must then report it, not try
 * again. Not failures: exit 2 (wrong usage, which the model may correct), a
 * message that was not found, the guard's own blocks, and a command whose
 * shell syntax Kei cannot check.
 */
export function callFailed(end: { tool: string; isError: boolean; result: unknown }): boolean {
  if (end.tool !== "bash" || !end.isError) return false;
  const content = (end.result as { content?: unknown } | null)?.content;
  const text = Array.isArray(content)
    ? content.map((c) => (typeof c?.text === "string" ? c.text : "")).join("\n")
    : "";
  if (text.startsWith("guard: ") || text.startsWith("Kei blocked this shell command before execution")) return false;
  const exit = /Command exited with code (\d+)\s*$/.exec(text)?.[1];
  if (exit === "2") return false;
  return !(exit === "3" && text.startsWith('{"error":"not_found"}'));
}

function commandAllowed(command: unknown, toolIds: string[]): boolean {
  if (typeof command !== "string") return false;
  if (Buffer.byteLength(command, "utf8") > MAX_COMMAND_BYTES) return false;
  if (FORBIDDEN_COMMAND.test(command)) return false;
  if (DENIED_PREFIXES.some((d) => command.includes(d))) return false;
  const first = firstWord(command);
  return first !== undefined && toolIds.includes(first);
}

const firstWord = (command: string) => command.split(" ").find((t) => t !== "");

/**
 * Real path of p resolved against root (symlinks followed), with the real
 * root, or undefined if p is not a plain path or cannot be resolved.
 */
function resolveIn(root: string, p: unknown): { realRoot: string; target: string } | undefined {
  if (typeof p !== "string" || !SAFE_PATH.test(p) || p.length > MAX_PATH_BYTES) return undefined;
  if (!isAbsolute(root)) return undefined;
  try {
    const realRoot = realpathSync(root);
    const abs = resolve(realRoot, p);
    const target = canonical(abs);
    if (underDenied(abs) || underDenied(target)) return undefined;
    return { realRoot, target };
  } catch {
    return undefined;
  }
}

const strictlyUnder = (target: string, dir: string) => target.startsWith(dir + sep) && target.length > dir.length + 1;

/**
 * Reads are an allowlist: root/agent.json, and files strictly under
 * root/skill/ and root/out/. Everything else in the worktree (.agent/ with the
 * runtime env, tools/, guard/, .git/) and outside it is refused.
 */
function readAllowed(root: string, p: unknown): boolean {
  const r = resolveIn(root, p);
  if (!r) return false;
  return r.target === join(r.realRoot, "agent.json")
    || strictlyUnder(r.target, join(r.realRoot, "skill"))
    || strictlyUnder(r.target, join(r.realRoot, "out"));
}

/** Writes and edits only strictly under root/out/. */
function writeAllowed(root: string, p: unknown): boolean {
  const r = resolveIn(root, p);
  return r !== undefined && strictlyUnder(r.target, join(r.realRoot, "out"));
}

/**
 * Real path of abs. An existing entry (a symlink included, dangling or not) is
 * realpath'd, so a dangling link throws. For a missing entry the nearest
 * existing ancestor is realpath'd and the missing tail appended.
 */
function canonical(abs: string): string {
  const tail: string[] = [];
  let cur = abs;
  for (;;) {
    let exists = true;
    try {
      lstatSync(cur);
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "ENOENT") throw err;
      exists = false;
    }
    if (exists) return tail.length === 0 ? realpathSync(cur) : join(realpathSync(cur), ...tail.reverse());
    const parent = dirname(cur);
    if (parent === cur) throw new Error("no existing ancestor");
    tail.push(cur.slice(parent.length).replace(/^\/+/, ""));
    cur = parent;
  }
}

/**
 * Read root/agent.json and return its validated toolIds. Throws on anything
 * unexpected: unreadable, over 16 KiB, not a JSON object, unknown keys, or
 * toolIds that are not 1-4 unique, non-RESERVED ids matching
 * ^[a-z][a-z0-9_-]{0,31}$.
 */
export function loadToolIds(root: string): string[] {
  const data = readFileSync(join(root, "agent.json"));
  if (data.length > MAX_AGENT_JSON_BYTES) throw new Error("agent.json too large");
  const def: unknown = JSON.parse(data.toString("utf8"));
  if (def === null || typeof def !== "object" || Array.isArray(def)) throw new Error("agent.json is not an object");
  for (const key of Object.keys(def)) {
    if (!AGENT_KEYS.has(key)) throw new Error("agent.json has an unknown field");
  }
  const ids = (def as Record<string, unknown>).toolIds;
  if (!Array.isArray(ids) || ids.length < 1 || ids.length > MAX_TOOLS) throw new Error("bad toolIds");
  const seen = new Set<string>();
  for (const id of ids) {
    if (typeof id !== "string" || !TOOL_ID.test(id) || RESERVED.has(id) || seen.has(id)) throw new Error("bad toolIds");
    seen.add(id);
  }
  return [...seen];
}

/**
 * Pi's managed bin dir (fd, rg), which Pi's bash tool puts first on PATH:
 * $PI_CODING_AGENT_DIR/bin, else ~/.pi/agent/bin. PI_CODING_AGENT_DIR is
 * expanded the way Pi 1.5.2 does it (config.js getAgentDir -> normalizePath):
 * "~" and a leading "~/" become the home dir, a file:// URL becomes a path,
 * anything else is used as given. An empty value means unset.
 */
export function piBinDir(env: NodeJS.ProcessEnv = process.env): string {
  const raw = env.PI_CODING_AGENT_DIR;
  if (!raw) return join(homedir(), ".pi", "agent", "bin");
  let dir = raw;
  if (raw === "~") dir = homedir();
  else if (raw.startsWith("~/")) dir = join(homedir(), raw.slice(2));
  else if (/^file:\/\//.test(raw)) dir = fileURLToPath(raw);
  return join(dir, "bin");
}

/**
 * Directories where a toolId must not also exist: Pi's bin dir, which Pi's
 * shell puts ahead of PATH, and the system bin dirs, which run instead of a
 * shim bash cannot execute.
 */
export function shadowDirs(env: NodeJS.ProcessEnv = process.env): string[] {
  return [piBinDir(env), "/bin", "/usr/bin", "/sbin", "/usr/sbin", "/usr/local/bin", "/opt/homebrew/bin"];
}

/** Variables bash reads at start-up that can run code before the command. */
const BASH_STARTUP_VARS = ["BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PS4"] as const;

/**
 * The Kei runtime credential and a named-session id. Pi runs in kei-lime-pi's
 * tokenless owner mode; only the agent's kei-proxy holds the credential.
 */
const RUNTIME_SECRET_VARS = ["KEI_RUNTIME_TOKEN", "KEI_SESSION_ID"] as const;

/**
 * Throw unless Pi runs in kei-lime-pi's tokenless owner mode on this agent's
 * own kei-proxy (KEI_RUNTIME_TOKEN and KEI_SESSION_ID unset, even as empty
 * strings; KEI_PI_SESSION_MODE is "owner"; KEI_RUNTIME_SOCKET_PATH is an
 * absolute path, so kei-lime-pi never falls back to a default socket; this
 * checks only that the path is absolute, not which kei-proxy serves it:
 * start-herdr.sh chooses the socket)
 * and the environment Pi hands its bash tool runs the shims:
 * BASH_ENV, ENV, SHELLOPTS, BASHOPTS and PS4 are unset and no BASH_FUNC_*
 * variable exists (bash sources, sets options from, traces with, or imports
 * functions from these before the command runs), Pi's bin dir is absolute, and the first PATH entry that is not Pi's bin dir
 * (Pi prepends that one itself) is root/.agent/bin. Entries are compared by
 * real path; an empty or relative entry ahead of it means the cwd and fails.
 */
export function checkEnv(root: string, env: NodeJS.ProcessEnv): void {
  for (const k of RUNTIME_SECRET_VARS) {
    if (env[k] !== undefined) throw new Error(`${k} is set`);
  }
  if (env.KEI_PI_SESSION_MODE !== "owner") throw new Error("not in owner session mode");
  const socket = env.KEI_RUNTIME_SOCKET_PATH;
  if (socket === undefined || !isAbsolute(socket)) throw new Error("KEI_RUNTIME_SOCKET_PATH is not absolute");
  for (const k of BASH_STARTUP_VARS) {
    if (env[k] !== undefined) throw new Error(`${k} is set`);
  }
  if (Object.keys(env).some((k) => k.startsWith("BASH_FUNC_"))) throw new Error("exported bash function");
  const piBin = piBinDir(env);
  if (!isAbsolute(piBin)) throw new Error("Pi bin dir is not absolute");
  const path = env.PATH;
  if (path === undefined) throw new Error("PATH unset");
  const first = path.split(delimiter).find((e) => e !== piBin);
  if (first === undefined || !isAbsolute(first)) throw new Error("PATH does not start with .agent/bin");
  if (realpathSync(first) !== realpathSync(join(root, ".agent", "bin"))) throw new Error("PATH does not start with .agent/bin");
}

/**
 * Throw unless, for every id, root/.agent/bin/<id> is a regular file (not a
 * symlink) with the owner execute bit, and no entry named <id> exists in any
 * of dirs. bash must run the shim, not another program of that name.
 */
export function checkShims(root: string, toolIds: string[], dirs: string[] = shadowDirs()): void {
  for (const id of toolIds) {
    const st = lstatSync(join(root, ".agent", "bin", id));
    if (!st.isFile() || (st.mode & 0o100) === 0) throw new Error("shim missing or not executable");
    for (const dir of dirs) {
      let found = true;
      try {
        lstatSync(join(dir, id));
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== "ENOENT" && (err as NodeJS.ErrnoException).code !== "ENOTDIR") throw err;
        found = false;
      }
      if (found) throw new Error("tool id is shadowed");
    }
  }
}
