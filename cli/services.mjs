// Install, run and diagnose the local services on Windows, Linux and macOS.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import {
  DEFAULTS,
  ENV_FILE,
  IS_WINDOWS,
  LOG_DIR,
  ROOT,
  VENV_DIR,
  accountFiles,
  accountLabel,
  findPython,
  httpJson,
  isAlive,
  npmCommand,
  portInUse,
  randomSecret,
  readPid,
  run,
  say,
  settings,
  startDetached,
  stopPid,
  venvBin,
  writeEnv,
} from "./config.mjs";
import { CLIENTS, applyClients, hasCredentials } from "./clients.mjs";

const SERVICES = ["bridge", "runtime"];

function bridgeUrl(config, suffix = "") {
  return `http://${config.COGWAY_BRIDGE_HOST}:${config.COGWAY_BRIDGE_PORT}${suffix}`;
}

// -- setup -----------------------------------------------------------------

//: Everything the toolchain check might need to tell someone who has never
//: installed either runtime. Printed before anything is written to disk.
const INSTALL_HINTS = {
  win32: {
    python: "Download it from https://www.python.org/downloads/ and TICK "
      + "\"Add python.exe to PATH\" in the first installer screen, then reopen the terminal.",
    node: "Download the LTS installer from https://nodejs.org/ and reopen the terminal.",
  },
  darwin: {
    python: "Install it with `brew install python@3.12`, or from https://www.python.org/downloads/.",
    node: "Install it with `brew install node`, or from https://nodejs.org/.",
  },
  linux: {
    python: "Install it with your package manager, e.g. `sudo apt install python3 python3-venv`.",
    node: "Install it with your package manager or from https://nodejs.org/.",
  },
};

function installHint(tool) {
  return (INSTALL_HINTS[process.platform] || INSTALL_HINTS.linux)[tool];
}

/** Verify the toolchain before touching anything, so a missing runtime fails
 *  on the first line rather than half-way through an install. */
export function preflight() {
  const nodeMajor = Number(process.versions.node.split(".")[0]);
  if (nodeMajor < 18) {
    throw new Error(
      `Node.js 18 or newer is required, found ${process.version}.\n  ${installHint("node")}`,
    );
  }
  say.ok(`Node.js ${process.version}`);

  const python = findPython();
  if (!python) {
    throw new Error(`Python 3.10 or newer was not found on PATH.\n  ${installHint("python")}`);
  }
  say.ok(`Python found (${python.command})`);

  const venvCheck = spawnSync(python.command, [...python.prefix, "-m", "venv", "--help"], {
    stdio: "ignore",
  });
  if (venvCheck.status !== 0) {
    throw new Error(
      `Python is present but cannot create virtual environments.\n  ${installHint("python")}`,
    );
  }
  say.ok("Python can create virtual environments");
  return python;
}

export async function setup(options = {}) {
  say.step("Checking the toolchain");
  const python = preflight();

  say.step("Installing dependencies");
  if (!fs.existsSync(venvBin("python"))) {
    run(python.command, [...python.prefix, "-m", "venv", VENV_DIR]);
  }
  run(venvBin("python"), [
    "-m", "pip", "install", "--disable-pip-version-check", "-q",
    "-r", path.join(ROOT, "requirements.txt"),
  ]);
  say.ok("Python packages installed");
  for (const project of ["runtime", "notion-private-api-mcp"]) {
    run(npmCommand(), ["--prefix", path.join(ROOT, project), "ci", "--omit=dev"]);
  }
  say.ok("Node packages installed");

  say.step("Writing configuration");
  const existing = fs.existsSync(ENV_FILE);
  const values = { ...DEFAULTS };
  if (options.codeRoot) values.CODE_ROOT = path.resolve(options.codeRoot);
  if (options.localTools) values.COGWAY_LOCAL_TOOLS = "on";
  if (!settings().MCP_PATH_SECRET) values.MCP_PATH_SECRET = randomSecret();
  const config = writeEnv(existing ? stripDefaults(values) : values);
  say.ok(`${existing ? "Updated" : "Created"} ${ENV_FILE}`);
  say.info(`Code root: ${config.CODE_ROOT}`);

  fs.mkdirSync(path.join(config.NOTION_AGENT_HOME, "accounts"), { recursive: true });
  if (!IS_WINDOWS) fs.chmodSync(config.NOTION_AGENT_HOME, 0o700);
  installModelAliases(config.NOTION_AGENT_HOME);
  run(venvBin("python"), [path.join(ROOT, "bridge", "migrate_accounts.py"), config.NOTION_AGENT_HOME]);

  say.step("Registering clients");
  applyClients(options.clients ?? Object.keys(CLIENTS));

  if (options.start !== false) {
    await start();
  }
  say.step("Next steps");
  if (!hasCredentials(config.NOTION_AGENT_HOME)) {
    say.warn("No Notion session yet. Run `cogway login` and paste your token_v2.");
  } else {
    say.ok("Notion session present. Open your client and pick a Notion model.");
  }
  say.info("Ideas, bugs and release news: https://t.me/oxyarmor");
  return config;
}

/** Only persist values the user has not already customised in `.env`. */
function stripDefaults(values) {
  const current = settings();
  const result = {};
  for (const [key, value] of Object.entries(values)) {
    if (!current[key] || current[key] === DEFAULTS[key]) result[key] = value;
  }
  return result;
}

function installModelAliases(accountHome) {
  const template = JSON.parse(
    fs.readFileSync(path.join(ROOT, "state-template", ".notionagents", "models.json"), "utf8"),
  );
  const destination = path.join(accountHome, "models.json");
  const installed = fs.existsSync(destination)
    ? JSON.parse(fs.readFileSync(destination, "utf8"))
    : {};
  installed.friendly_aliases = {
    ...(installed.friendly_aliases || {}),
    ...(template.friendly_aliases || {}),
  };
  installed.updated_at = template.updated_at;
  fs.mkdirSync(accountHome, { recursive: true });
  fs.writeFileSync(destination, `${JSON.stringify(installed, null, 2)}\n`, "utf8");
  if (!IS_WINDOWS) fs.chmodSync(destination, 0o600);
  say.ok(`Model aliases installed (${destination})`);
}

// -- lifecycle -------------------------------------------------------------

export async function start() {
  const config = settings();
  say.step("Starting services");
  if (!fs.existsSync(venvBin("python"))) {
    throw new Error("The Python environment is missing. Run `cogway setup` first.");
  }

  const env = {
    COGWAY_ENV_FILE: ENV_FILE,
    NOTION_AGENT_HOME: config.NOTION_AGENT_HOME,
    CODE_ROOT: config.CODE_ROOT,
    PYTHONUNBUFFERED: "1",
    PYTHONPATH: path.join(ROOT, "bridge"),
  };

  if (config.COGWAY_LOCAL_TOOLS === "on") {
    if (await portInUse(config.COGWAY_RUNTIME_PORT)) {
      say.ok(`Local tools already listening on 127.0.0.1:${config.COGWAY_RUNTIME_PORT}`);
    } else {
      startDetached("runtime", process.execPath, [path.join(ROOT, "runtime", "server.js")], {
        ...env,
        PORT: config.COGWAY_RUNTIME_PORT,
        MCP_PATH_SECRET: config.MCP_PATH_SECRET,
      });
      say.ok(`Local tools started on 127.0.0.1:${config.COGWAY_RUNTIME_PORT}`);
    }
  }

  if (await portInUse(config.COGWAY_BRIDGE_PORT, config.COGWAY_BRIDGE_HOST)) {
    say.ok(`Bridge already listening on ${config.COGWAY_BRIDGE_HOST}:${config.COGWAY_BRIDGE_PORT}`);
  } else {
    startDetached("bridge", venvBin("python"), [
      "-m", "uvicorn", "server:app",
      "--host", config.COGWAY_BRIDGE_HOST,
      "--port", String(config.COGWAY_BRIDGE_PORT),
      "--app-dir", path.join(ROOT, "bridge"),
    ], env);
    say.ok(`Bridge starting on ${config.COGWAY_BRIDGE_HOST}:${config.COGWAY_BRIDGE_PORT}`);
  }

  const health = await waitForHealth(config);
  if (!health) {
    say.bad(`The bridge did not answer on ${bridgeUrl(config, "/healthz")}`);
    say.info(`Logs: ${path.join(LOG_DIR, "bridge.err.log")}`);
    return null;
  }
  const pool = health.account_pool || {};
  say.ok(`Health ok=${health.ok}, accounts configured=${pool.configured ?? 0}`);
  return health;
}

async function waitForHealth(config, timeoutMs = 30_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const health = await httpJson(bridgeUrl(config, "/healthz"), 2000);
    if (health) return health;
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
  return null;
}

export function stop() {
  const config = settings();
  const ports = {
    bridge: config.COGWAY_BRIDGE_PORT,
    runtime: config.COGWAY_RUNTIME_PORT,
  };
  say.step("Stopping services");
  let stopped = 0;
  for (const name of SERVICES) {
    // The port is the fallback: a lost pid file must not strand a listener.
    if (stopPid(name, ports[name])) {
      say.ok(`${name} stopped`);
      stopped += 1;
    }
  }
  if (!stopped) say.info("Nothing was running under this checkout");
}

export async function restart() {
  stop();
  await new Promise((resolve) => setTimeout(resolve, 500));
  return start();
}

export async function status({ json = false } = {}) {
  const config = settings();
  const health = await httpJson(bridgeUrl(config, "/healthz"), 4000);
  const report = {
    project_root: ROOT,
    env_file: fs.existsSync(ENV_FILE) ? ENV_FILE : null,
    code_root: config.CODE_ROOT,
    account_home: config.NOTION_AGENT_HOME,
    accounts_on_disk: accountFiles(config.NOTION_AGENT_HOME).length,
    // Names, never contents: which slots are taken is what you need in order
    // to replace a dead session or free its slot.
    account_names: accountFiles(config.NOTION_AGENT_HOME)
      .map((file) => accountLabel(config.NOTION_AGENT_HOME, file)),
    bridge: {
      url: bridgeUrl(config),
      listening: await portInUse(config.COGWAY_BRIDGE_PORT, config.COGWAY_BRIDGE_HOST),
      pid: readPid("bridge"),
      alive: isAlive(readPid("bridge")),
    },
    local_tools: {
      enabled: config.COGWAY_LOCAL_TOOLS === "on",
      listening: await portInUse(config.COGWAY_RUNTIME_PORT),
      pid: readPid("runtime"),
    },
    health,
  };
  if (json) {
    console.log(JSON.stringify(report, null, 2));
    return report;
  }
  say.step("cogway status");
  say.info(`Project: ${ROOT}`);
  say.info(`Code root: ${config.CODE_ROOT}`);
  say.info(
    `Accounts on disk: ${report.accounts_on_disk}`
    + (report.account_names.length ? ` (${report.account_names.join(", ")})` : ""),
  );
  (report.bridge.listening ? say.ok : say.bad)(`Bridge ${report.bridge.url}`);
  if (report.local_tools.enabled) {
    (report.local_tools.listening ? say.ok : say.bad)(
      `Local tools 127.0.0.1:${config.COGWAY_RUNTIME_PORT}`,
    );
  } else {
    say.info("Local tools disabled (clients use their own)");
  }
  if (health) {
    const pool = health.account_pool || {};
    say.info(
      `Pool: configured=${pool.configured} ready=${pool.available} `
      + `cooldown=${pool.cooldown ?? 0} disabled=${pool.disabled ?? 0}`,
    );
    for (const account of pool.accounts || []) {
      const line = `${account.id} ${account.state} `
        + `assignments=${account.assignments} failures=${account.failures}`;
      (account.state === "disabled" ? say.bad : say.info)(line);
      if (account.hint) say.warn(`  ${account.hint}`);
    }
  }
  return report;
}

// -- autostart -------------------------------------------------------------

/** Register the bridge to start with the user session.
 *
 * A systemd *user* unit (not a system one) is deliberate: it needs no root,
 * touches nothing outside the user's own config, and is removed by one file
 * deletion. macOS gets the launchd equivalent and Windows a Startup entry.
 */
export function autostart(enable = true) {
  const command = `${process.execPath} ${path.join(ROOT, "cli", "index.mjs")}`;
  if (process.platform === "linux") {
    const dir = path.join(os.homedir(), ".config", "systemd", "user");
    const unit = path.join(dir, "cogway.service");
    if (!enable) return removeFile(unit, "systemd user unit");
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(unit, `[Unit]
Description=cogway bridge
After=network.target

[Service]
Type=simple
WorkingDirectory=${ROOT}
Environment=COGWAY_ENV_FILE=${ENV_FILE}
ExecStart=${command} start --foreground
Restart=on-failure

[Install]
WantedBy=default.target
`, "utf8");
    say.ok(`Wrote ${unit}`);
    say.info("Enable it with: systemctl --user enable --now cogway.service");
    return unit;
  }
  if (process.platform === "darwin") {
    const dir = path.join(os.homedir(), "Library", "LaunchAgents");
    const plist = path.join(dir, "ai.cogway.bridge.plist");
    if (!enable) return removeFile(plist, "launch agent");
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(plist, `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>ai.cogway.bridge</string>
  <key>ProgramArguments</key>
  <array>
    <string>${process.execPath}</string>
    <string>${path.join(ROOT, "cli", "index.mjs")}</string>
    <string>start</string>
    <string>--foreground</string>
  </array>
  <key>WorkingDirectory</key><string>${ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict><key>COGWAY_ENV_FILE</key><string>${ENV_FILE}</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><false/>
</dict>
</plist>
`, "utf8");
    say.ok(`Wrote ${plist}`);
    say.info(`Load it with: launchctl load ${plist}`);
    return plist;
  }
  const startup = path.join(
    os.homedir(), "AppData", "Roaming", "Microsoft", "Windows",
    "Start Menu", "Programs", "Startup", "cogway.cmd",
  );
  if (!enable) return removeFile(startup, "Startup entry");
  fs.mkdirSync(path.dirname(startup), { recursive: true });
  fs.writeFileSync(startup, `@echo off\r\n"${process.execPath}" "${path.join(ROOT, "cli", "index.mjs")}" start\r\n`, "utf8");
  say.ok(`Wrote ${startup}`);
  return startup;
}

function removeFile(file, label) {
  if (fs.existsSync(file)) {
    fs.rmSync(file, { force: true });
    say.ok(`Removed ${label}`);
  } else {
    say.info(`No ${label} installed`);
  }
  return null;
}

/** Run the bridge in the foreground, for systemd/launchd or for debugging. */
export function foreground() {
  const config = settings();
  run(venvBin("python"), [
    "-m", "uvicorn", "server:app",
    "--host", config.COGWAY_BRIDGE_HOST,
    "--port", String(config.COGWAY_BRIDGE_PORT),
    "--app-dir", path.join(ROOT, "bridge"),
  ], {
    env: {
      ...process.env,
      COGWAY_ENV_FILE: ENV_FILE,
      NOTION_AGENT_HOME: config.NOTION_AGENT_HOME,
      CODE_ROOT: config.CODE_ROOT,
      PYTHONUNBUFFERED: "1",
    },
  });
}

// -- doctor ----------------------------------------------------------------

/** Ask the bridge code to spend one real Notion request per account.
 *
 * Config checks and `/healthz` cannot tell an expired session or an account
 * without Notion AI from a healthy one — only an actual call can.
 */
export function liveCheck() {
  const config = settings();
  const result = spawnSync(
    venvBin("python"),
    [path.join(ROOT, "bridge", "selftest.py"), "--json"],
    {
      encoding: "utf8",
      cwd: ROOT,
      env: {
        ...process.env,
        COGWAY_ENV_FILE: ENV_FILE,
        NOTION_AGENT_HOME: config.NOTION_AGENT_HOME,
        PYTHONPATH: path.join(ROOT, "bridge"),
      },
    },
  );
  const payload = (result.stdout || "").trim().split("\n").pop();
  try {
    return JSON.parse(payload);
  } catch {
    return { ok: false, results: [], hint: result.stderr?.trim() || "The live check did not run." };
  }
}

export async function doctor({ live = false } = {}) {
  const config = settings();
  const problems = [];
  const note = (ok, good, bad, hint) => {
    if (ok) return say.ok(good);
    say.bad(bad);
    if (hint) say.info(hint);
    problems.push(bad);
  };

  say.step("Environment");
  note(
    Number(process.versions.node.split(".")[0]) >= 18,
    `Node.js ${process.version}`,
    `Node.js 18+ required, found ${process.version}`,
    "Install a newer Node.js and rerun `cogway setup`.",
  );
  note(
    fs.existsSync(venvBin("python")),
    "Python environment present",
    "Python environment missing",
    "Run `cogway setup`.",
  );
  note(
    fs.existsSync(ENV_FILE),
    `Configuration at ${ENV_FILE}`,
    `No .env at ${ENV_FILE}`,
    "Run `cogway setup`, or copy .env.example to .env.",
  );

  say.step("Configuration");
  const port = Number(config.COGWAY_BRIDGE_PORT);
  note(
    Number.isInteger(port) && port > 0 && port < 65536,
    `Bridge port ${port}`,
    `COGWAY_BRIDGE_PORT is not a valid port: ${config.COGWAY_BRIDGE_PORT}`,
  );
  note(
    config.COGWAY_BRIDGE_HOST === "127.0.0.1" || config.COGWAY_BRIDGE_HOST === "localhost",
    `Bridge bound to ${config.COGWAY_BRIDGE_HOST}`,
    `Bridge is bound to ${config.COGWAY_BRIDGE_HOST}, which exposes it beyond this machine`,
    "The bridge has no authentication. Keep COGWAY_BRIDGE_HOST=127.0.0.1.",
  );
  note(
    fs.existsSync(config.CODE_ROOT),
    `Code root ${config.CODE_ROOT}`,
    `CODE_ROOT does not exist: ${config.CODE_ROOT}`,
  );
  if (config.COGWAY_LOCAL_TOOLS === "on") {
    note(
      (config.MCP_PATH_SECRET || "").length >= 24,
      "Local tools secret present",
      "COGWAY_LOCAL_TOOLS=on but MCP_PATH_SECRET is missing or too short",
      "Run `cogway setup` to generate one.",
    );
  }

  say.step("Notion credentials");
  const accounts = accountFiles(config.NOTION_AGENT_HOME);
  note(
    accounts.length > 0,
    `${accounts.length} account file(s) in ${config.NOTION_AGENT_HOME}`,
    `No account files in ${config.NOTION_AGENT_HOME}`,
    "Run `cogway login` and paste token_v2 on stdin.",
  );
  const aliases = path.join(config.NOTION_AGENT_HOME, "models.json");
  if (fs.existsSync(aliases)) {
    const expected = JSON.parse(
      fs.readFileSync(path.join(ROOT, "state-template", ".notionagents", "models.json"), "utf8"),
    ).friendly_aliases;
    const actual = JSON.parse(fs.readFileSync(aliases, "utf8")).friendly_aliases || {};
    const wrong = Object.entries(expected).filter(([key, value]) => actual[key] !== value);
    note(
      wrong.length === 0,
      "Model aliases match the shipped table",
      `Model aliases differ: ${wrong.map(([key]) => key).join(", ")}`,
      "Rerun `cogway setup`; a wrong alias silently downgrades answer quality.",
    );
  } else {
    note(false, "", `Model alias file missing: ${aliases}`, "Run `cogway setup`.");
  }

  say.step("Services");
  const listening = await portInUse(config.COGWAY_BRIDGE_PORT, config.COGWAY_BRIDGE_HOST);
  note(
    listening,
    `Bridge listening on ${config.COGWAY_BRIDGE_HOST}:${config.COGWAY_BRIDGE_PORT}`,
    "Bridge is not listening",
    "Run `cogway start`.",
  );
  if (listening) {
    const health = await httpJson(bridgeUrl(config, "/healthz"), 5000);
    note(health !== null, "Health endpoint answers", "Health endpoint did not answer");
    if (health) {
      const pool = health.account_pool || {};
      note(
        health.ok,
        `Pool ready: ${pool.configured} configured, ${pool.available} available`,
        "The bridge reports no usable Notion accounts",
        "Check `cogway login` and rerun `cogway doctor`.",
      );
      if (pool.invalid) {
        say.warn(`${pool.invalid} account file(s) rejected: ${JSON.stringify(pool.invalid_accounts)}`);
      }
      if (pool.duplicates) {
        say.info(`${pool.duplicates} duplicate account file(s) ignored`);
      }
    }
  }

  if (live && accounts.length) {
    say.step("Live account check");
    say.info("Sending one short request per model, per account. This spends quota.");
    const report = liveCheck();
    for (const result of report.results || []) {
      if (result.status === "ok") {
        say.ok(`${result.account}: ${result.working_models.join(", ")}`);
      } else {
        say.bad(`${result.account} failed: ${result.code}`);
        if (result.hint) say.info(result.hint);
        problems.push(`account ${result.account}: ${result.code}`);
      }
      for (const probe of result.models || []) {
        if (probe.status !== "ok" && probe.hint && result.status === "ok") {
          say.warn(`${probe.model}: ${probe.hint}`);
        }
      }
    }
    if (!report.results?.length && report.hint) say.warn(report.hint);
    if (report.working) {
      say.ok(`${report.working} of ${report.checked} account(s) can reach Notion AI`);
    }
    if (report.models_blocked_by_plan?.length) {
      // Only plan-level refusals are reported as such: calling a transient
      // failure a subscription limit sends people off buying an upgrade.
      say.warn(
        `Not on your Notion plan: ${report.models_blocked_by_plan.join(", ")}. `
        + "Selecting one of those in your editor will fail.",
      );
    }
    if (report.checked && !report.working) {
      say.info(
        "No account produced an answer. If the codes above are the same "
        + "everywhere, this is a Notion-side problem rather than your setup.",
      );
    }
  } else if (!live) {
    say.info("Add --live to send one real request per model and confirm AI access.");
  }

  say.step(problems.length ? `${problems.length} problem(s) found` : "All checks passed");
  return problems;
}

// -- update ----------------------------------------------------------------

/** Pull the latest code, reinstall and restart. */
export async function update() {
  say.step("Updating Cogway");
  if (!fs.existsSync(path.join(ROOT, ".git"))) {
    say.warn("This is not a Git checkout, so there is nothing to pull.");
    say.info("Download the latest archive and rerun `cogway setup` over it.");
  } else {
    run("git", ["pull", "--ff-only"]);
    say.ok("Repository updated");
  }
  stop();
  await setup({ start: true });
  say.info("Restart your editor so it picks up the refreshed configuration.");
}
