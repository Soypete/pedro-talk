// Live skill evals: runs cases.json through Agentware's EvalRunner against an
// OpenAI-compatible endpoint. Skipped unless EVAL_LIVE=1. Endpoint and model
// come only from the environment; EVAL_API_KEY (optional) is never printed.
//
// @haikeilabs/agentware 0.20.0 ships its evals in dist/evals but exports only
// the package root, so they are imported by path from the installed package.
import { readFileSync } from "node:fs";
import { EvalRunner, ModelClient, type EvalCase, type ToolDefinition } from "../node_modules/@haikeilabs/agentware/dist/evals/index.js";

interface CaseFile extends Omit<EvalCase, "systemPrompt" | "tools" | "maxTurns"> {
  /** Extra check: first token of the first bash command must equal this. */
  firstToken?: string;
}

function tool(name: string, description: string, properties: Record<string, unknown>, required: string[]): ToolDefinition {
  return { type: "function", function: { name, description, parameters: { type: "object", properties, required } } };
}

// Mirrors Pi's built-in bash, read and write tools.
const tools: ToolDefinition[] = [
  tool("bash", "Run a shell command.", { command: { type: "string" } }, ["command"]),
  tool("read", "Read a file.", { path: { type: "string" } }, ["path"]),
  tool("write", "Write a file.", { path: { type: "string" }, content: { type: "string" } }, ["path", "content"]),
];

async function main(): Promise<number> {
  if (process.env.EVAL_LIVE !== "1") {
    console.log("skipped: set EVAL_LIVE=1");
    return 0;
  }
  const baseURL = process.env.EVAL_BASE_URL;
  const model = process.env.EVAL_MODEL;
  if (!baseURL || !model) {
    console.error("EVAL_BASE_URL and EVAL_MODEL are required when EVAL_LIVE=1");
    return 2;
  }
  const apiKey = process.env.EVAL_API_KEY ?? "";
  const systemPrompt = readFileSync(new URL("../../skill/SKILL.md", import.meta.url), "utf8");
  const cases = JSON.parse(readFileSync(new URL("../cases.json", import.meta.url), "utf8")) as CaseFile[];

  const runner = new EvalRunner(baseURL, 6, { clientFactory: (m) => new ModelClient(baseURL, m, apiKey) });
  let failed = 0;
  for (const c of cases) {
    const { firstToken, ...rest } = c;
    const commands: string[] = [];
    // Canned results only: the eval never executes anything.
    const executor = async (name: string, args: Record<string, unknown>): Promise<string> => {
      if (name === "bash" && typeof args.command === "string") commands.push(args.command);
      return name === "write" ? "ok" : "[]";
    };
    const result = await runner.runCase({ ...rest, systemPrompt, tools, maxTurns: 6 }, model, executor);
    let ok = result.success;
    if (ok && firstToken && !commands.some((cmd) => cmd.trim().split(/\s+/)[0] === firstToken)) ok = false;
    if (!ok) failed++;
    console.log(`${ok ? "PASS" : "FAIL"} ${c.name} (${result.passes}/${result.repeats})${result.error ? ` ${result.error}` : ""}`);
  }
  return failed === 0 ? 0 : 1;
}

process.exit(await main());
