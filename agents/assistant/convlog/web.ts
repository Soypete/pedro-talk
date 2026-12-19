// The one place that decides what the conversation log keeps of a web search.
// The search provider allows only transient storage of its results, so the log
// keeps the query, the number of results and Pi's answer, and says
// web_results_not_kept where their text would be. To keep the results, log
// with the plain Logger in convlog.ts attach().
import type { Logger } from "./convlog.ts";

const NOT_KEPT = "web_results_not_kept";

type Data = Record<string, any>;

const isWebCall = (d: Data) => d.tool === "bash" && /^ *web( |$)/.test(String(d.args?.command ?? ""));

function textOf(content: unknown): string {
  return typeof content === "string" ? content : JSON.stringify(content) ?? "";
}

/** How many results the web tool printed; null when that can't be read. */
function count(content: any): number | null {
  try {
    const text = Array.isArray(content) ? content.map((c) => c.text ?? "").join("") : String(content);
    const items = JSON.parse(text).items;
    return Array.isArray(items) ? items.length : null;
  } catch {
    return null;
  }
}

/**
 * A logger that leaves web results out. After a result, Pi's requests repeat
 * it and its reasoning can quote it, so those are left out too; the messages
 * of a request are in the log as their own events. A failed or blocked call
 * has no results and is logged whole.
 */
export function withoutWebResults(log: Logger): Logger {
  const webCalls = new Set<string>();
  let seen = false;
  const strip = (content: unknown, isError: boolean) => {
    if (isError && !textOf(content).includes("items")) return undefined;
    seen = true;
    return { not_kept: NOT_KEPT, results: count(content) };
  };
  const change = (event: string, d: Data): Data => {
    if (event === "tool_start" && isWebCall(d)) webCalls.add(d.tool_call_id);
    if (event === "tool_end" && webCalls.has(d.tool_call_id)) {
      const result = strip(d.result?.content, d.is_error);
      return result ? { ...d, result } : d;
    }
    if (event === "message" && d.message?.role === "toolResult" && webCalls.has(d.message.toolCallId)) {
      const { details: _, ...message } = d.message;
      const content = strip(message.content, message.isError);
      return content ? { ...d, message: { ...message, content } } : d;
    }
    if (!seen) return d;
    if (event === "provider_request") return { payload: { model: d.payload?.model, not_kept: NOT_KEPT } };
    if (event === "message" && Array.isArray(d.message?.content)) {
      const content = d.message.content.map((c: Data) => (c.type === "thinking" ? { type: "thinking", not_kept: NOT_KEPT } : c));
      return { ...d, message: { ...d.message, content } };
    }
    return d;
  };
  return { ...log, write: (event, data = {}) => log.write(event, change(event, data)) };
}
