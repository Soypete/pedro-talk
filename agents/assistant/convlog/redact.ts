// Redaction for conversation logs. Applied to every value before it is
// written: known credential values first, then token patterns. Only the
// secret is replaced; the text around it stays. redaction-cases.jsonl holds
// the test cases; the Mac-side transcript log should pass the same cases.

/** A pattern whose capture group `group` is the secret (0: the whole match). */
type Rule = { name: string; re: RegExp; group: number };

export const RULES: readonly Rule[] = [
  { name: "private_key", re: /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g, group: 0 },
  { name: "kei_token", re: /\bkh_(?:live|test)_[A-Za-z0-9_-]{8,}/g, group: 0 },
  { name: "jwt", re: /\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g, group: 0 },
  { name: "bearer", re: /\b(bearer\s+)([A-Za-z0-9._~+/-]{7,}[A-Za-z0-9_~+/-]=*)/gi, group: 2 },
  { name: "api_key", re: /\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}/g, group: 0 },
  { name: "github_token", re: /\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})/g, group: 0 },
  { name: "slack_token", re: /\bxox[abposr]-[A-Za-z0-9-]{10,}/g, group: 0 },
  { name: "aws_key_id", re: /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, group: 0 },
  { name: "google_token", re: /\bya29\.[A-Za-z0-9_-]{20,}/g, group: 0 },
  { name: "google_api_key", re: /\bAIza[0-9A-Za-z_-]{35}/g, group: 0 },
  {
    name: "assignment",
    re: /\b((?:password|passwd|secret|client[_-]?secret|api[_-]?key|access[_-]?token|refresh[_-]?token)["']?\s*[:=]\s*["']?)([^\s"'&,;}]{6,})/gi,
    group: 2,
  },
];

/** Object keys whose string value is a secret as a whole. */
const SECRET_KEY = /^(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[_-]?key|apikey|password|passwd|secret|client[_-]?secret|access[_-]?token|refresh[_-]?token|token)$/i;

const MIN_KNOWN = 8;

export function mark(name: string): string {
  return `[REDACTED:${name}]`;
}

/** Replace each known value (at least 8 characters), then each rule's secret. */
export function redactText(s: string, known: readonly string[] = []): string {
  let out = s;
  for (const k of [...known].filter((k) => k.length >= MIN_KNOWN).sort((a, b) => b.length - a.length)) {
    out = out.split(k).join(mark("known"));
  }
  for (const r of RULES) {
    // A group rule is (prefix)(secret) and ends with the secret: keep the prefix.
    out = out.replace(r.re, (_match: string, prefix: unknown) =>
      r.group === 0 ? mark(r.name) : String(prefix) + mark(r.name));
  }
  return out;
}

/** Redact every string in v, and every string value under a secret key. */
export function redactValue(v: unknown, known: readonly string[] = [], depth = 0): unknown {
  if (depth > 64) return mark("too_deep");
  if (typeof v === "string") return redactText(v, known);
  if (Array.isArray(v)) return v.map((x) => redactValue(x, known, depth + 1));
  if (v !== null && typeof v === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, x] of Object.entries(v as Record<string, unknown>)) {
      out[k] = SECRET_KEY.test(k) && typeof x === "string" && x !== "" ? mark("field") : redactValue(x, known, depth + 1);
    }
    return out;
  }
  return v;
}

/** Credential values in an environment: variables named like a secret. */
export function knownSecrets(env: NodeJS.ProcessEnv): string[] {
  const out: string[] = [];
  for (const [k, v] of Object.entries(env)) {
    if (v && v.length >= MIN_KNOWN && /(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|CREDENTIAL|PRIVATE_KEY)/i.test(k)) {
      out.push(v);
    }
  }
  return out;
}
