// Paths, dotenv handling and toolchain discovery shared by every CLI command.

import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const ENV_FILE_OVERRIDE = process.env.COGWAY_ENV_FILE || process.env.NOTIONCODE_ENV_FILE;
export const ENV_FILE = ENV_FILE_OVERRIDE
  ? path.resolve(ENV_FILE_OVERRIDE)
  : path.join(ROOT, ".env");
export const RUNTIME_DIR = path.join(ROOT, ".runtime");
export const LOG_DIR = path.join(RUNTIME_DIR, "logs");
export const PID_DIR = path.join(RUNTIME_DIR, "pids");
export const VENV_DIR = path.join(RUNTIME_DIR, "notion-agent-cli-venv");

export const IS_WINDOWS = process.platform === "win32";

export const DEFAULTS = {
  COGWAY_BRIDGE_HOST: "127.0.0.1",
  COGWAY_BRIDGE_PORT: "8765",
  COGWAY_RUNTIME_PORT: "8787",
  NOTION_AGENT_HOME: path.join(os.homedir(), ".notionagents"),
  CODE_ROOT: os.homedir(),
  COGWAY_LOCAL_TOOLS: "off",
  COGWAY_INFERENCE_TIMEOUT_SECONDS: "180",
  COGWAY_REASONING_EFFORT: "high",
  COGWAY_MAX_ACCOUNTS: "10",
};

export function venvBin(name) {
  const file = IS_WINDOWS ? `${name}.exe` : name;
  return path.join(VENV_DIR, IS_WINDOWS ? "Scripts" : "bin", file);
}

export function parseEnv(text) {
  const values = {};
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#") || !trimmed.includes("=")) continue;
    const index = trimmed.indexOf("=");
    values[trimmed.slice(0, index).trim()] =
      trimmed.slice(index + 1).trim().replace(/^["']|["']$/g, "");
  }
  return values;
}

export function readEnv() {
  if (!fs.existsSync(ENV_FILE)) return {};
  return parseEnv(fs.readFileSync(ENV_FILE, "utf8"));
}

//: What each setting was called before the project was renamed. The bridge
//: honours these too; if only one side did, `cogway start` would launch on one
//: port while `cogway status` checked another.
const LEGACY_NAMES = {
  COGWAY_BRIDGE_HOST: ["NOTION_BRIDGE_HOST"],
  COGWAY_BRIDGE_PORT: ["NOTION_BRIDGE_PORT", "NOTION_FABLE_PORT"],
  COGWAY_RUNTIME_PORT: ["NOTION_RUNTIME_PORT", "PORT"],
  COGWAY_LOCAL_TOOLS: ["NOTION_LOCAL_TOOLS"],
  COGWAY_INFERENCE_TIMEOUT_SECONDS: ["NOTION_INFERENCE_TIMEOUT_SECONDS"],
  COGWAY_REASONING_EFFORT: ["NOTION_REASONING_EFFORT"],
  COGWAY_MAX_ACCOUNTS: ["NOTION_MAX_ACCOUNTS"],
  COGWAY_WORKFLOW_ID: ["NOTION_WORKFLOW_ID"],
};

/** Merge defaults, a dotenv mapping and the environment into final settings.
 *
 * Precedence, lowest first: defaults → former name in the file → former name
 * in the environment → current name in the file → current name in the
 * environment.
 */
export function resolveSettings(file, env) {
  const merged = { ...DEFAULTS };
  for (const [key, fallbacks] of Object.entries(LEGACY_NAMES)) {
    for (const name of [...fallbacks].reverse()) {
      if (file[name]) merged[key] = file[name];
      if (env[name]) merged[key] = env[name];
    }
  }
  for (const [key, value] of Object.entries(file)) {
    if (value) merged[key] = value;
  }
  for (const key of Object.keys(merged)) {
    if (env[key]) merged[key] = env[key];
  }
  return merged;
}

/** Settings as the bridge will see them: file values under real env vars. */
export function settings() {
  return resolveSettings(readEnv(), process.env);
}

export function writeEnv(values) {
  const existing = readEnv();
  const merged = { ...existing, ...values };
  const body = [
    "# cogway configuration. Real environment variables override these.",
    "# Regenerate the layout at any time with `cogway setup`.",
    "",
    ...Object.entries(merged).map(([key, value]) => `${key}=${value}`),
    "",
  ].join("\n");
  fs.mkdirSync(path.dirname(ENV_FILE), { recursive: true });
  fs.writeFileSync(ENV_FILE, body, "utf8");
  if (!IS_WINDOWS) fs.chmodSync(ENV_FILE, 0o600);
  return merged;
}

export function randomSecret(bytes = 32) {
  return crypto.randomBytes(bytes).toString("hex");
}

// -- process helpers -------------------------------------------------------

/** Run a command to completion, inheriting stdio. Throws on a non-zero exit. */
export function run(command, args, options = {}) {
  const result = spawnSync(command, args, {
    stdio: "inherit",
    cwd: ROOT,
    shell: false,
    ...options,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(`${command} ${args.join(" ")} exited with code ${result.status}`);
  }
  return result;
}

/** Run a command and capture stdout, returning null when it is unavailable. */
export function capture(command, args) {
  const result = spawnSync(command, args, { encoding: "utf8", cwd: ROOT });
  if (result.error || result.status !== 0) return null;
  return result.stdout.trim();
}

export function npmCommand() {
  return IS_WINDOWS ? "npm.cmd" : "npm";
}

/** Locate a Python 3.10+ interpreter, preferring the Windows launcher. */
export function findPython() {
  const candidates = IS_WINDOWS
    ? [["py", ["-3"]], ["python", []], ["python3", []]]
    : [["python3", []], ["python", []]];
  for (const [command, prefix] of candidates) {
    const version = capture(command, [
      ...prefix,
      "-c",
      "import sys;print('%d.%d' % sys.version_info[:2])",
    ]);
    if (!version) continue;
    const [major, minor] = version.split(".").map(Number);
    if (major > 3 || (major === 3 && minor >= 10)) return { command, prefix };
  }
  return null;
}

export function portInUse(port, host = "127.0.0.1") {
  return new Promise((resolve) => {
    const socket = net.connect({ port: Number(port), host });
    const settle = (value) => {
      socket.destroy();
      resolve(value);
    };
    socket.setTimeout(700);
    socket.once("connect", () => settle(true));
    socket.once("timeout", () => settle(false));
    socket.once("error", () => settle(false));
  });
}

export async function httpJson(url, timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, { signal: controller.signal });
    if (!response.ok) return null;
    return await response.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function psQuote(value) {
  return `'${String(value).replaceAll("'", "''")}'`;
}

/** Start a background process that outlives this shell, and record its pid.
 *
 * On Windows a plain `detached` spawn stays inside the launching console's job
 * object, so the service dies the moment that terminal closes. `Start-Process`
 * creates it outside that job, which is why it is worth shelling out to
 * PowerShell here instead of using `child_process` directly.
 */
export function startDetached(name, command, args, env) {
  fs.mkdirSync(LOG_DIR, { recursive: true });
  fs.mkdirSync(PID_DIR, { recursive: true });
  const outPath = path.join(LOG_DIR, `${name}.out.log`);
  const errPath = path.join(LOG_DIR, `${name}.err.log`);
  const pidFile = path.join(PID_DIR, `${name}.pid`);

  if (IS_WINDOWS) {
    // The pid travels through a file rather than stdout: the launched service
    // inherits PowerShell's pipe handles, so reading its stdout would block
    // until the service itself exits.
    fs.rmSync(pidFile, { force: true });
    const argumentList = args.map(psQuote).join(",");
    const script = [
      `$p = Start-Process -FilePath ${psQuote(command)}`,
      args.length ? `-ArgumentList ${argumentList}` : "",
      `-WorkingDirectory ${psQuote(ROOT)} -WindowStyle Hidden`,
      `-RedirectStandardOutput ${psQuote(outPath)}`,
      `-RedirectStandardError ${psQuote(errPath)} -PassThru;`,
      `Set-Content -LiteralPath ${psQuote(pidFile)} -Value $p.Id -Encoding ascii`,
    ].filter(Boolean).join(" ");
    const result = spawnSync(
      "powershell.exe",
      ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
      { stdio: "ignore", cwd: ROOT, env: { ...process.env, ...env } },
    );
    if (result.status !== 0 || !fs.existsSync(pidFile)) {
      throw new Error(`Could not start ${name}; see ${errPath}`);
    }
    return Number(fs.readFileSync(pidFile, "utf8").trim());
  }

  const out = fs.openSync(outPath, "a");
  const err = fs.openSync(errPath, "a");
  const child = spawn(command, args, {
    cwd: ROOT,
    env: { ...process.env, ...env },
    detached: true,
    stdio: ["ignore", out, err],
  });
  child.unref();
  fs.writeFileSync(pidFile, String(child.pid), "utf8");
  return child.pid;
}

export function readPid(name) {
  const file = path.join(PID_DIR, `${name}.pid`);
  if (!fs.existsSync(file)) return null;
  const pid = Number(fs.readFileSync(file, "utf8").trim());
  return Number.isFinite(pid) && pid > 0 ? pid : null;
}

export function isAlive(pid) {
  if (!pid) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === "EPERM";
  }
}

function killPid(pid) {
  if (!isAlive(pid)) return false;
  if (IS_WINDOWS) {
    spawnSync("taskkill", ["/PID", String(pid), "/T", "/F"], { stdio: "ignore" });
    return true;
  }
  try {
    process.kill(pid, "SIGTERM");
    return true;
  } catch {
    return false;
  }
}

/** Find whoever is listening on a local port, so a lost pid file is recoverable. */
export function pidOnPort(port) {
  if (IS_WINDOWS) {
    const output = capture("powershell.exe", [
      "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
      `(Get-NetTCPConnection -LocalPort ${Number(port)} -State Listen `
      + "-ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess",
    ]);
    const pid = Number((output || "").trim());
    return Number.isFinite(pid) && pid > 0 ? pid : null;
  }
  const output = capture("lsof", ["-nP", `-iTCP:${Number(port)}`, "-sTCP:LISTEN", "-t"]);
  const pid = Number((output || "").split(/\s+/)[0]);
  return Number.isFinite(pid) && pid > 0 ? pid : null;
}

export function stopPid(name, port) {
  const file = path.join(PID_DIR, `${name}.pid`);
  const pid = readPid(name) ?? (port ? pidOnPort(port) : null);
  if (fs.existsSync(file)) fs.rmSync(file, { force: true });
  return killPid(pid);
}

/** The file a named session lives in. "auto" is a login-only concept. */
export function accountPath(accountHome, name) {
  if (!name || name === "primary") return path.join(accountHome, "notion_account.json");
  return path.join(accountHome, "accounts", `${name.replace(/\.json$/, "")}.json`);
}

/** How a session is named on the command line, given the file holding it. */
export function accountLabel(accountHome, file) {
  if (file === path.join(accountHome, "notion_account.json")) return "primary";
  return path.basename(file, ".json");
}

/**
 * Which session files `cogway logout` should remove.
 *
 * Removing is the only way to free a slot: there are ten of them, and a dead
 * account keeps its own until it is deleted. "auto" is rejected on purpose —
 * it means "the next free slot", which is never a thing you meant to delete.
 */
export function logoutTargets(accountHome, { all = false, account = "", files = [] } = {}) {
  if (account === "auto") {
    throw new Error("`--account auto` picks a free slot; name the session to remove, or use --all.");
  }
  if (all) return [...files];
  if (!account) return [];
  const target = accountPath(accountHome, account);
  if (!files.includes(target)) {
    const known = files.map((file) => accountLabel(accountHome, file)).join(", ") || "none";
    throw new Error(`No session named "${account}". Stored: ${known}.`);
  }
  return [target];
}

/**
 * Arguments for `notion-agent init`.
 *
 * Replacing a session needs `--force`: without it the CLI exits 2 with
 * "already exists" and writes nothing, which used to make swapping the token
 * of a dead account impossible through `cogway login`. Forcing is safe — the
 * token is verified against Notion before anything is written, so a bad paste
 * leaves the working session in place.
 */
export function loginArgs({ target, spaceName = "", replacing = false }) {
  const args = ["init", "--token-v2", "-", "--account", target];
  if (replacing) args.push("--force");
  if (spaceName) args.push("--space-name", spaceName);
  return args;
}

export function accountFiles(accountHome) {
  const files = [];
  const primary = path.join(accountHome, "notion_account.json");
  if (fs.existsSync(primary)) files.push(primary);
  const dir = path.join(accountHome, "accounts");
  if (fs.existsSync(dir)) {
    for (const entry of fs.readdirSync(dir).sort()) {
      if (entry.endsWith(".json")) files.push(path.join(dir, entry));
    }
  }
  return files;
}

// -- console ---------------------------------------------------------------

const COLOURS = { ok: "[32m", warn: "[33m", bad: "[31m", dim: "[90m" };
const RESET = "[0m";
const colourful = process.stdout.isTTY && !process.env.NO_COLOR;

function paint(kind, text) {
  return colourful ? `${COLOURS[kind]}${text}${RESET}` : text;
}

export const say = {
  step: (text) => console.log(`\n${text}`),
  ok: (text) => console.log(`  ${paint("ok", "✓")} ${text}`),
  warn: (text) => console.log(`  ${paint("warn", "!")} ${text}`),
  bad: (text) => console.log(`  ${paint("bad", "✗")} ${text}`),
  info: (text) => console.log(`  ${paint("dim", text)}`),
  plain: (text) => console.log(text),
};
