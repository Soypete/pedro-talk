// FAKE Kei decision source for offline tests. It mimics the local authorize
// contract (kei.authorize-request/v1 -> kei.authorize-response/v1) using only
// the allow and deny lists in policy/kei-policy.json. It is NOT kei-proxy; the real
// kei-proxy is checked in the live bring-up.
import { readFile } from "node:fs/promises";

export interface KeiPolicy {
  group: string;
  allow: string[];
  deny: string[];
  notes?: string;
}

export interface AuthorizeRequest {
  schema: "kei.authorize-request/v1";
  tool: string;
  resource: string;
  shell_command?: string;
  [key: string]: unknown;
}

export interface AuthorizeResponse {
  schema: "kei.authorize-response/v1";
  decision: "permit" | "deny" | "unmatched";
  reason_code?: string;
  syntax_code?: string;
}

export type GateAuthorizer = (request: AuthorizeRequest, signal?: AbortSignal) => Promise<AuthorizeResponse>;

export async function loadPolicy(file: URL | string): Promise<KeiPolicy> {
  const parsed: unknown = JSON.parse(await readFile(file, "utf8"));
  const p = parsed as Partial<KeiPolicy>;
  if (!p || typeof p.group !== "string" || !Array.isArray(p.allow) || !p.allow.every((a) => typeof a === "string")) {
    throw new Error("invalid kei policy file");
  }
  const deny = p.deny ?? [];
  if (!Array.isArray(deny) || !deny.every((d) => typeof d === "string")) throw new Error("invalid kei policy file");
  return { group: p.group, allow: p.allow, deny, notes: p.notes };
}

const UNSAFE_SHELL: Array<[RegExp, string]> = [
  [/\$\(/, "command_substitution"],
  [/`/, "backtick_substitution"],
  [/\$/, "parameter_expansion"],
  [/[<>]/, "unsupported_redirection"],
  [/[()]/, "unsupported_grouping"],
  [/&/, "unsupported_background"],
  [/[;|\n]/, "invalid_command_structure"],
];

function respond(decision: AuthorizeResponse["decision"], reason_code?: string, syntax_code?: string): AuthorizeResponse {
  return {
    schema: "kei.authorize-response/v1",
    decision,
    ...(reason_code ? { reason_code } : {}),
    ...(syntax_code ? { syntax_code } : {}),
  };
}

export function policyAuthorizer(policy: KeiPolicy, worktree: string): GateAuthorizer {
  const allow = policy.allow.map((a) => a.replaceAll("{{WORKTREE}}", worktree));
  const shellTools = new Set(allow.filter((a) => a.startsWith("shell:")).map((a) => a.slice("shell:".length)));
  const paths = allow.filter((a) => a.startsWith("path:")).map((a) => a.slice("path:".length));
  const writeRoots = paths.filter((p) => p.endsWith("/out/"));
  // Path denies: only the "<dir>/**" (descendants) form is understood; any
  // other path deny pattern fails the load so the fake never under-denies.
  const denyRoots = policy.deny.map((d) => d.replaceAll("{{WORKTREE}}", worktree)).map((d) => {
    if (!d.startsWith("path:") || !d.endsWith("/**")) throw new Error(`unsupported deny in fake authorizer: ${d}`);
    return d.slice("path:".length, -"**".length);
  });
  const denied = (resource: string) => denyRoots.some((p) => resource.startsWith(p) && resource.length > p.length);

  const under = (resource: string, prefix: string) => resource.startsWith(prefix) && resource.length > prefix.length;

  return async (req) => {
    if (req.tool === "shell") {
      const command = req.shell_command ?? "";
      for (const [re, code] of UNSAFE_SHELL) {
        if (re.test(command)) return respond("unmatched", "unsupported_shell_syntax", code);
      }
      const first = command.trim().split(/\s+/)[0] ?? "";
      return shellTools.has(first) ? respond("permit") : respond("deny", "no_matching_allow");
    }
    // A matching path deny wins over any allow.
    if ((req.tool === "pi.read" || req.tool === "pi.write" || req.tool === "pi.edit") && denied(req.resource)) {
      return respond("deny", "matching_deny");
    }
    if (req.tool === "pi.read") {
      return paths.some((p) => under(req.resource, p)) ? respond("permit") : respond("deny", "no_matching_allow");
    }
    if (req.tool === "pi.write") {
      return writeRoots.some((p) => under(req.resource, p)) ? respond("permit") : respond("deny", "no_matching_allow");
    }
    return respond("deny", "no_matching_allow");
  };
}
