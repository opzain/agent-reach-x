import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { EventEmitter } from "node:events";
import { registerHooks, syncBuiltinESMExports } from "node:module";
import { after, mock, test } from "node:test";

// Run with node --test on Node 22.15+ or 24+. No DSH host or Python required.
const hooks = registerHooks({
  resolve(name, context, next) {
    if (name === "@deepseek-ai/dsh-tools") {
      return { shortCircuit: true, url: "data:text/javascript,export const defineTool = x => x" };
    }
    return next(name, context);
  }
});
const { apply } = await import("../index.js");
hooks.deregister();
const tool = apply({ tools: { register: (definition) => definition } });

const spawn = mock.method(childProcess, "spawn", (file, [script, ...args], options) => {
  assert.equal(file, "python");
  assert.ok(script);
  assert.equal(options.shell ?? false, false);
  const proc = new EventEmitter();
  proc.stdout = new EventEmitter();
  proc.stderr = new EventEmitter();
  queueMicrotask(() => {
    proc.stdout.emit("data", JSON.stringify({ ok: true, result: { args } }));
    proc.emit("close", 0);
  });
  return proc;
});
syncBuiltinESMExports();
after(() => {
  spawn.mock.restore();
  syncBuiltinESMExports();
});

const cases = [
  ["quoted query and following limit", 'web search --query "deepseek harness" --limit 5',
    ["web", "search", "--query", "deepseek harness", "--limit", "5"]],
  ["single quotes and internal whitespace", "  web\tsearch --query='two  words'  ",
    ["web", "search", "--query=two  words"]],
  ["escaped single quote", "web search --query 'it\\'s ready'",
    ["web", "search", "--query", "it's ready"]],
  ["JSON argument", '--args \'{"query":"two words"}\' web search',
    ["--args", '{"query":"two words"}', "web", "search"]],
  ["unquoted compact JSON", '--args {"limit":5} web search example',
    ["--args", '{"limit":5}', "web", "search", "example"]],
  ["escaped quotes and unquoted spaces", String.raw`web search "say \"hi\"" a\ b it\'s`,
    ["web", "search", 'say "hi"', "a b", "it's"]],
  ["empty quoted value", 'web search --query "" --limit 1',
    ["web", "search", "--query", "", "--limit", "1"]],
  ["URL punctuation", 'web fetch "https://example.org/a%20b?q=x+y&n=2#top"',
    ["web", "fetch", "https://example.org/a%20b?q=x+y&n=2#top"]],
  ["unquoted URL and apostrophe", "web fetch https://example.org/what's-new?a=1&b=2",
    ["web", "fetch", "https://example.org/what's-new?a=1&b=2"]],
  ["Windows paths", '--state-root "C:\\Users\\Test User\\ARX" web search C:\\temp\\notes',
    ["--state-root", "C:\\Users\\Test User\\ARX", "web", "search", "C:\\temp\\notes"]],
  ["UNC path", '--state-root "\\\\server\\shared folder" doctor',
    ["--state-root", "\\\\server\\shared folder", "doctor"]],
  ["trailing Windows separator", '--state-root "D:\\my files\\\\" channels',
    ["--state-root", "D:\\my files\\", "channels"]],
  ["shell syntax remains literal", 'web search --query "$(whoami) ; $HOME | * && echo"',
    ["web", "search", "--query", "$(whoami) ; $HOME | * && echo"]],
  ["plain positional arguments", "github search python --limit 10",
    ["github", "search", "python", "--limit", "10"]]
];

for (const [name, command, expected] of cases) {
  test(name, async () => {
    const value = await tool.execute({ command });
    assert.deepEqual(value.result.args, expected);
  });
}

test("tool options precede the command and retain their values", async () => {
  const stateRoot = "C:\\My State";
  const value = await tool.execute({ command: "channels", stateRoot, timeout: 30, pretty: true });
  assert.deepEqual(value.result.args, ["--state-root", stateRoot, "--timeout", "30", "--pretty", "channels"]);
  assert.equal(spawn.mock.calls.at(-1).arguments[2].timeout, 30_000);
});

test("invalid input returns BAD_INPUT without starting Python", async () => {
  const before = spawn.mock.callCount();
  for (const command of ['web search "open', "web search 'open", "  ", "web search a\0b"]) {
    const value = await tool.execute({ command });
    assert.equal(value.ok, false);
    assert.equal(value.error.code, "BAD_INPUT");
  }
  assert.equal(spawn.mock.callCount(), before);
});
