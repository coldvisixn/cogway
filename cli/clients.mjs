// Client registration. Every writer is merge-only, idempotent and takes a
// backup first: a user's editor config is theirs, not ours.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { patchInstalledExtensions } from "../scripts/patch-codex-webview.mjs";
import { IS_WINDOWS, ROOT, accountFiles, say, settings } from "./config.mjs";

const ROOT_BEGIN = "# BEGIN cogway managed root";
const ROOT_END = "# END cogway managed root";
const TABLES_BEGIN = "# BEGIN cogway managed tables";
const TABLES_END = "# END cogway managed tables";
//: Markers written by earlier releases under the project's former names. They
//: must keep being stripped, or upgrading duplicates the whole managed block.
const LEGACY_MARKERS = [
  ["# BEGIN notioncode managed root", "# END notioncode managed root"],
  ["# BEGIN notioncode managed tables", "# END notioncode managed tables"],
  ["# BEGIN notioncode_mcp managed root", "# END notioncode_mcp managed root"],
  ["# BEGIN notioncode_mcp managed tables", "# END notioncode_mcp managed tables"],
];
const ROOT_KEYS = new Set([
  "model",
  "model_provider",
  "model_reasoning_effort",
  "model_context_window",
  "model_auto_compact_token_limit",
  "model_auto_compact_token_limit_scope",
  "tool_output_token_limit",
  "model_catalog_json",
]);
const MANAGED_TABLES = new Set([
  "model_providers.notion-ai",
  "mcp_servers.notion-private",
  "mcp_servers.notion-private.env",
]);

//: Env keys the Claude Code writer owns. Anything else in the user's settings
//: is preserved untouched, and uninstall removes exactly this set.
const CLAUDE_ENV_KEYS = [
  "ANTHROPIC_BASE_URL",
  "ANTHROPIC_AUTH_TOKEN",
  "ANTHROPIC_DEFAULT_SONNET_MODEL",
  "ANTHROPIC_DEFAULT_OPUS_MODEL",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL",
  "ANTHROPIC_SMALL_FAST_MODEL",
  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
];

/** Forward-slash form of a path, safe to embed in TOML and JSON.
 *
 * A path that is already absolute in either convention is left alone. Running
 * `path.resolve` on a POSIX path from a Windows host would rewrite
 * `/home/u/...` into `D:/home/u/...`, which matters whenever the configured
 * directories come from WSL, a container or a remote host.
 */
export function portable(value) {
  const normalized = String(value).replaceAll("\\", "/");
  if (/^[A-Za-z]:\//.test(normalized) || normalized.startsWith("/")) return normalized;
  return path.resolve(value).replaceAll("\\", "/");
}

function backup(file) {
  if (!fs.existsSync(file)) return;
  const stamp = new Date().toISOString().replaceAll(":", "-").replace(/\.\d{3}Z$/, "Z");
  fs.copyFileSync(file, `${file}.cogway-backup-${stamp}`);
}

function writePrivate(file, body) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, body, "utf8");
  if (!IS_WINDOWS) fs.chmodSync(file, 0o600);
}

export function hasCredentials(accountHome) {
  return accountFiles(accountHome).length > 0;
}

// -- Codex ----------------------------------------------------------------

export function renderCodexConfig({ bridgePort, mcpEnabled, accountHome }) {
  return `model = "gpt-5.5"
model_provider = "notion-ai"
model_reasoning_effort = "high"
model_context_window = 210000
model_auto_compact_token_limit = 200000
model_auto_compact_token_limit_scope = "total"
tool_output_token_limit = 12000
model_catalog_json = "${portable(path.join(ROOT, "config", "codex-models.json"))}"

[model_providers.notion-ai]
name = "Notion AI"
base_url = "http://127.0.0.1:${bridgePort}/v1"
wire_api = "responses"
experimental_bearer_token = "local-notion-bridge"
requires_openai_auth = false

[mcp_servers.notion-private]
command = "node"
args = ["${portable(path.join(ROOT, "notion-private-api-mcp", "run-from-account.js"))}"]
startup_timeout_sec = 20
tool_timeout_sec = 120
enabled = ${mcpEnabled ? "true" : "false"}

# The MCP server is spawned by the client, which does not inherit our .env.
[mcp_servers.notion-private.env]
NOTION_AGENT_HOME = "${portable(accountHome)}"
`;
}

function stripManagedBlocks(value) {
  let result = value;
  for (const [begin, end] of [[ROOT_BEGIN, ROOT_END], [TABLES_BEGIN, TABLES_END], ...LEGACY_MARKERS]) {
    const start = result.indexOf(begin);
    if (start === -1) continue;
    const finish = result.indexOf(end, start);
    if (finish === -1) throw new Error(`Malformed Codex config: ${begin} without ${end}`);
    result = result.slice(0, start) + result.slice(finish + end.length);
  }
  return result;
}

export function cleanCodexConfig(value) {
  const lines = stripManagedBlocks(value).split(/\r?\n/);
  const kept = [];
  let currentTable = null;
  let skipping = false;
  for (const line of lines) {
    const table = line.match(/^\s*\[([^\]]+)]\s*(?:#.*)?$/);
    if (table) {
      currentTable = table[1].trim();
      skipping = MANAGED_TABLES.has(currentTable);
      if (!skipping) kept.push(line);
      continue;
    }
    if (skipping) continue;
    const assignment = line.match(/^\s*([A-Za-z0-9_-]+)\s*=/);
    if (currentTable === null && assignment && ROOT_KEYS.has(assignment[1])) continue;
    kept.push(line);
  }
  return kept.join("\n").trim();
}

export function composeCodexConfig(existing, managed) {
  const rendered = managed.trim();
  const firstTable = rendered.search(/^\s*\[/m);
  if (firstTable === -1) throw new Error("Codex template has no provider table");
  const managedRoot = rendered.slice(0, firstTable).trim();
  const managedTables = rendered.slice(firstTable).trim();
  const cleaned = cleanCodexConfig(existing);
  const firstExisting = cleaned.search(/^\s*\[/m);
  const existingRoot = firstExisting === -1 ? cleaned : cleaned.slice(0, firstExisting).trim();
  const existingTables = firstExisting === -1 ? "" : cleaned.slice(firstExisting).trim();
  return `${[
    existingRoot,
    `${ROOT_BEGIN}\n${managedRoot}\n${ROOT_END}`,
    existingTables,
    `${TABLES_BEGIN}\n${managedTables}\n${TABLES_END}`,
  ].filter(Boolean).join("\n\n")}\n`;
}

function installCodex(options) {
  const file = path.join(os.homedir(), ".codex", "config.toml");
  const existing = fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "";
  const next = composeCodexConfig(existing, renderCodexConfig(options));
  if (existing === next) {
    say.ok(`Codex already configured (${file})`);
    return;
  }
  backup(file);
  writePrivate(file, next);
  say.ok(`Codex configured (${file})`);
  patchVsCodeModelPicker();
}

/** Some builds of the official VS Code extension hide unknown transport ids,
 * which drops `Opus 5 (Notion)` from the picker. The patch is idempotent and
 * silently does nothing when the extension is absent or already compatible. */
function patchVsCodeModelPicker() {
  try {
    const summary = patchInstalledExtensions(os.homedir());
    if (summary?.patched) say.ok(`Patched ${summary.patched} Codex extension bundle(s)`);
  } catch {
    // Optional step: a missing or restructured extension must not fail setup.
  }
}

function uninstallCodex() {
  const file = path.join(os.homedir(), ".codex", "config.toml");
  if (!fs.existsSync(file)) return say.info("Codex config not present");
  backup(file);
  writePrivate(file, `${cleanCodexConfig(fs.readFileSync(file, "utf8"))}\n`);
  say.ok("Codex managed blocks removed");
}

// -- Claude Code ----------------------------------------------------------

export function claudeEnv({ bridgePort }) {
  return {
    ANTHROPIC_BASE_URL: `http://127.0.0.1:${bridgePort}`,
    ANTHROPIC_AUTH_TOKEN: "local-notion-bridge",
    ANTHROPIC_DEFAULT_SONNET_MODEL: "fable-5",
    ANTHROPIC_DEFAULT_OPUS_MODEL: "opus-5",
    ANTHROPIC_DEFAULT_HAIKU_MODEL: "fable-5",
    ANTHROPIC_SMALL_FAST_MODEL: "fable-5",
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
  };
}

export function mergeClaudeSettings(existing, managed) {
  const next = { ...existing };
  next.env = { ...(existing.env || {}), ...managed };
  return next;
}

export function stripClaudeSettings(existing) {
  const next = { ...existing };
  if (!next.env) return next;
  next.env = Object.fromEntries(
    Object.entries(next.env).filter(([key]) => !CLAUDE_ENV_KEYS.includes(key)),
  );
  if (Object.keys(next.env).length === 0) delete next.env;
  return next;
}

function readJson(file) {
  if (!fs.existsSync(file)) return {};
  const text = fs.readFileSync(file, "utf8").trim();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch (error) {
    throw new Error(`${file} is not valid JSON, refusing to overwrite it: ${error.message}`);
  }
}

function claudeSettingsPath() {
  return path.join(os.homedir(), ".claude", "settings.json");
}

function installClaude(options) {
  const file = claudeSettingsPath();
  const existing = readJson(file);
  const next = mergeClaudeSettings(existing, claudeEnv(options));
  const body = `${JSON.stringify(next, null, 2)}\n`;
  if (fs.existsSync(file) && fs.readFileSync(file, "utf8") === body) {
    say.ok(`Claude Code already configured (${file})`);
    return;
  }
  backup(file);
  writePrivate(file, body);
  say.ok(`Claude Code configured (${file})`);
  say.info("Restart Claude Code, then check with /status that the base URL is local.");
}

function uninstallClaude() {
  const file = claudeSettingsPath();
  if (!fs.existsSync(file)) return say.info("Claude Code settings not present");
  backup(file);
  writePrivate(file, `${JSON.stringify(stripClaudeSettings(readJson(file)), null, 2)}\n`);
  say.ok("Claude Code settings restored");
}

// -- OpenCode -------------------------------------------------------------

export function renderOpenCodeConfig({ bridgePort, mcpEnabled, accountHome }) {
  return {
    $schema: "https://opencode.ai/config.json",
    model: "notion/fable-5",
    provider: {
      notion: {
        npm: "@ai-sdk/openai-compatible",
        name: "Notion AI",
        options: { baseURL: `http://127.0.0.1:${bridgePort}/v1`, apiKey: "local" },
        models: {
          "fable-5": { name: "Fable 5 (Notion)", limit: { context: 100000, output: 40000 } },
          "gpt-5.6-sol": { name: "GPT-5.6 Sol (Notion)", limit: { context: 100000, output: 40000 } },
          "opus-5": { name: "Opus 5 (Notion)", limit: { context: 100000, output: 40000 } },
        },
      },
    },
    mcp: {
      "notion-private": {
        type: "local",
        command: ["node", portable(path.join(ROOT, "notion-private-api-mcp", "run-from-account.js"))],
        environment: { NOTION_AGENT_HOME: portable(accountHome) },
        enabled: mcpEnabled,
        timeout: 10000,
      },
    },
  };
}

export function openCodeProfileDir() {
  return path.join(ROOT, ".runtime", "opencode");
}

function installOpenCode(options) {
  const dir = openCodeProfileDir();
  const file = path.join(dir, "opencode.json");
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(renderOpenCodeConfig(options), null, 2)}\n`, "utf8");
  say.ok(`OpenCode profile written (${file})`);
  say.info("Launch it with `cogway opencode` so the global profile stays untouched.");
}

function uninstallOpenCode() {
  const file = path.join(openCodeProfileDir(), "opencode.json");
  if (fs.existsSync(file)) fs.rmSync(file, { force: true });
  say.ok("OpenCode profile removed");
}

// -- registry -------------------------------------------------------------

export const CLIENTS = {
  codex: { label: "Codex CLI / Codex for VS Code", install: installCodex, uninstall: uninstallCodex },
  claude: { label: "Claude Code", install: installClaude, uninstall: uninstallClaude },
  opencode: { label: "OpenCode", install: installOpenCode, uninstall: uninstallOpenCode },
};

export function clientOptions() {
  const config = settings();
  return {
    bridgePort: config.COGWAY_BRIDGE_PORT,
    accountHome: config.NOTION_AGENT_HOME,
    mcpEnabled: hasCredentials(config.NOTION_AGENT_HOME),
  };
}

export function applyClients(names, action = "install") {
  const options = clientOptions();
  for (const name of names) {
    const client = CLIENTS[name];
    if (!client) {
      say.bad(`Unknown client: ${name}. Known: ${Object.keys(CLIENTS).join(", ")}`);
      continue;
    }
    client[action](options);
  }
  if (action === "install" && !options.mcpEnabled) {
    say.warn(
      "No Notion credentials yet, so the notion-private MCP server stays disabled. "
      + "Run `cogway login`, then rerun `cogway install` to enable it.",
    );
  }
}
