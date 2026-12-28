/**
 * Agent Reach X — Host plugin.
 *
 * Registers the `agent_reach_x` tool that wraps the bundled Agent Reach X
 * Python CLI (`.dsh/skills/agent-reach-x/scripts/arx.py`).
 *
 * The tool exposes eight read-only channels (web, github, youtube, reddit,
 * x, linkedin, instagram, rss) with ordered fallbacks, JSON envelopes,
 * and strict read-only safety. Browser sessions are isolated under
 * ~/.agent-reach-x/sessions/; the CLI never reads the main browser profile,
 * password store, or cookies.
 */

import { defineTool } from "@deepseek-ai/dsh-tools";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

// Path to the Python CLI wrapper script.
// Resolved relative to the repository/bundle layout so the plugin is portable:
//   <root>/agent-reach-x-plugin/index.js
//   <root>/.dsh/skills/agent-reach-x/scripts/arx.py
// Override with AGENT_REACH_X_CLI to point at another installation.
const CLI_SCRIPT =
  process.env.AGENT_REACH_X_CLI ||
  join(__dirname, "..", ".dsh", "skills", "agent-reach-x", "scripts", "arx.py");

// Group quoted arguments without evaluating shell syntax. Only start quotes
// at argument boundaries or after --key= so apostrophes and raw JSON survive.
function parseCommand(command) {
  if (typeof command !== "string" || command.includes("\0")) {
    throw new SyntaxError("Expected a command string without NUL characters.");
  }

  const args = [];
  let word = null; // Distinguish no argument from an explicitly quoted "".
  let quote = null;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    if (!quote && /\s/.test(ch)) {
      if (word !== null) args.push(word);
      word = null;
      continue;
    }
    if (ch === quote) {
      quote = null;
      continue;
    }
    if (!quote && (ch === '"' || ch === "'") &&
        (word === null || /^--[\w.-]+=$/.test(word))) {
      quote = ch;
      word ??= "";
      continue;
    }

    word ??= "";
    if (ch === "\\") {
      const next = command[i + 1] ?? "";
      // Keep path separators and UNC prefixes. A doubled backslash just
      // before the closing quote represents a trailing path separator.
      const escaped = quote
        ? next === quote || (next === "\\" && command[i + 2] === quote)
        : /[\s'"]/.test(next);
      if (escaped) {
        word += command[++i];
        continue;
      }
    }
    word += ch;
  }
  if (quote) throw new SyntaxError("Unterminated quoted argument.");
  if (word !== null) args.push(word);
  if (!args[0]) throw new SyntaxError("A command is required.");
  return args;
}

/**
 * Execute the Python CLI with given arguments and return parsed JSON.
 * Returns the raw JSON envelope from the CLI (ok/true or ok/false).
 */
async function runCli(args, timeoutMs = 120_000) {
  return new Promise((resolve, reject) => {
    const proc = spawn("python", [CLI_SCRIPT, ...args], {
      shell: false,
      windowsHide: true,
      timeout: timeoutMs,
    });

    let stdout = "";
    let stderr = "";

    proc.stdout.on("data", (chunk) => {
      stdout += chunk.toString();
    });

    proc.stderr.on("data", (chunk) => {
      stderr += chunk.toString();
    });

    proc.on("close", (code) => {
      if (code !== 0 && code !== 1) {
        // Non-zero exit that's not a clean error envelope
        reject(new Error(`CLI exited with code ${code}: ${stderr || stdout}`));
        return;
      }

      // The CLI always outputs exactly one JSON object on stdout
      const output = stdout.trim();
      if (!output) {
        reject(new Error("CLI produced no output"));
        return;
      }

      try {
        const result = JSON.parse(output);
        resolve(result);
      } catch (err) {
        reject(new Error(`Failed to parse CLI JSON output: ${err.message}\nOutput: ${output.slice(0, 500)}`));
      }
    });

    proc.on("error", (err) => {
      reject(new Error(`Failed to spawn CLI: ${err.message}`));
    });
  });
}

/**
 * Build the tool definition.
 */
function makeToolDefinition() {
  return defineTool({
    name: "agent_reach_x",
    description: "Agent Reach X — Read-only internet research through eight channels (web, github, youtube, reddit, x, linkedin, instagram, rss) with ordered fallbacks, JSON envelopes, and strict read-only safety. Never posts, likes, comments, follows, applies, sends messages, or requests passwords. Browser sessions isolated under ~/.agent-reach-x/sessions/.",
    parameters: {
      command: {
        type: "string",
        required: true,
        description: "Full CLI command line. Use single or double quotes for values with spaces, e.g., 'web search --query \"deepseek harness\" --limit 5'. Supports management commands: 'channels', 'doctor', 'config [show|set KEY VALUE]', 'add-session <channel>'."
      },
      timeout: {
        type: "number",
        description: "Optional timeout in seconds (max 300). Defaults to the skill's configured timeout."
      },
      stateRoot: {
        type: "string",
        description: "Optional state root directory (or use AGENT_REACH_X_HOME / ARX_STATE_ROOT environment variable)."
      },
      pretty: {
        type: "boolean",
        description: "Pretty-print the JSON response.",
        default: false
      }
    },
    output: {
      schema: {
        type: "object",
        additionalProperties: true,
        properties: {
          ok: { type: "boolean" },
          result: { type: "object", additionalProperties: true },
          error: {
            type: "object",
            additionalProperties: true,
            properties: {
              code: { type: "string" },
              message: { type: "string" },
              hint: { type: "string" }
            }
          },
          meta: { type: "object", additionalProperties: true }
        }
      },
      render: (args, value) => {
        if (value.ok) {
          const ch = value.result?.channel ?? args.command?.split(" ")[0] ?? "unknown";
          const act = value.result?.action ?? args.command?.split(" ")[1] ?? "unknown";
          const backend = value.meta?.attempts?.[0] ?? "unknown";
          return [{
            type: "text",
            text: `✅ ${ch} ${act} via ${backend} — OK`
          }];
        } else {
          const err = value.error ?? {};
          return [{
            type: "text",
            text: `❌ ${err.code ?? "ERROR"}: ${err.message ?? "Unknown error"}${err.hint ? ` (${err.hint})` : ""}`
          }];
        }
      }
    },
    async execute(args, exec) {
      const { command, timeout, stateRoot, pretty } = args;

      const cliArgs = [];
      if (stateRoot) {
        cliArgs.push("--state-root", stateRoot);
      }
      if (timeout) {
        cliArgs.push("--timeout", String(timeout));
      }
      if (pretty) {
        cliArgs.push("--pretty");
      }

      let parts;
      try {
        parts = parseCommand(command);
      } catch (err) {
        if (!(err instanceof SyntaxError)) throw err;
        return {
          ok: false,
          error: { code: "BAD_INPUT", message: err.message },
          meta: { api_version: "1", read_only: true, attempts: ["plugin.parse"] }
        };
      }

      const timeoutMs = (timeout ?? 120) * 1000;
      return runCli(cliArgs.concat(parts), timeoutMs);
    },
    presentCall: (args) => ({
      card: "generic",
      title: "Agent Reach X",
      kind: "other",
      rawInput: { command: args.command }
    }),
    isConcurrencySafe: () => true
  });
}

export function apply(ctx) {
  const toolDef = makeToolDefinition();
  const disposer = ctx.tools.register(toolDef);
  return disposer;
}

export const inject = ["tools"];