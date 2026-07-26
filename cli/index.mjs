#!/usr/bin/env node
// cogway — one command line for Windows, Linux and macOS.

import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import {
  ROOT,
  accountFiles,
  accountLabel,
  accountPath,
  loginArgs,
  logoutTargets,
  say,
  settings,
  venvBin,
} from "./config.mjs";
import { CLIENTS, applyClients, openCodeProfileDir } from "./clients.mjs";
import {
  autostart,
  doctor,
  foreground,
  restart,
  setup,
  start,
  status,
  stop,
  update,
} from "./services.mjs";

const USAGE = `cogway — local bridge between AI coding clients and Notion AI

Usage: cogway <command> [options]

  setup                Install everything and register the clients (run this first)
  login [--account auto|NAME]
                       Add or replace a Notion session; paste token_v2 on stdin.
                       Without --account it replaces the primary session;
                       --account auto takes the next free slot.
  logout [--account NAME | --all]
                       Remove stored sessions and free their slots.
                       Without options it lists what is stored.
  start [--foreground] | stop | restart
  autostart [--off]    Start the bridge with your user session
  status [--json]      Show services, accounts and pool state
  doctor [--live]      Validate the installation. --live also sends one real
                       request per account to prove Notion AI access
  install <client...>  Register clients: ${Object.keys(CLIENTS).join(", ")}
  uninstall <client...>
  update               Pull the latest version, reinstall and restart
  opencode [args...]   Launch OpenCode against this bridge

Options for setup:
  --code-root <dir>    Restrict file tools to this directory (default: home)
  --local-tools        Also run the optional local-tools server
  --no-start           Install without starting the services
  --clients a,b        Register only these clients

Author, ideas, bugs and release news: https://t.me/oxyarmor
`;

function flag(argv, name) {
  return argv.includes(name);
}

function option(argv, name, fallback = undefined) {
  const index = argv.indexOf(name);
  return index === -1 || index === argv.length - 1 ? fallback : argv[index + 1];
}

/** First unused account slot, so adding sessions never needs a name. */
function nextFreeAccount(accountHome) {
  const primary = path.join(accountHome, "notion_account.json");
  if (!fs.existsSync(primary)) return primary;
  const directory = path.join(accountHome, "accounts");
  for (let index = 2; index <= 10; index += 1) {
    const candidate = path.join(directory, `account-${String(index).padStart(2, "0")}.json`);
    if (!fs.existsSync(candidate)) return candidate;
  }
  throw new Error(
    "All 10 account slots are in use. Replace a dead session in place with "
    + "`cogway login --account <name>`, or free slots with `cogway logout --account <name>` "
    + "or `cogway logout --all`. `cogway logout` on its own lists what is stored.",
  );
}

function loginTarget(accountHome, account) {
  if (account === "auto") return nextFreeAccount(accountHome);
  return accountPath(accountHome, account);
}

/**
 * Remove stored Notion sessions so their slots can be reused.
 *
 * Needed because a dead account keeps occupying one of the ten slots: without
 * this there was no way back once they were all spent.
 */
function logout(argv) {
  const home = settings().NOTION_AGENT_HOME;
  const files = accountFiles(home);
  const all = flag(argv, "--all");
  const account = option(argv, "--account", "");

  if (!files.length) {
    say.info("No Notion sessions are stored. `cogway login` adds one.");
    return;
  }
  if (!all && !account) {
    say.step(`Stored Notion sessions (${files.length})`);
    for (const file of files) say.info(`  ${accountLabel(home, file)}`);
    say.info("Remove one with `cogway logout --account <name>`, or every one with --all.");
    say.info("To keep the slot and only swap the token, use `cogway login --account <name>`.");
    return;
  }

  const targets = logoutTargets(home, { all, account, files });
  for (const file of targets) {
    fs.rmSync(file, { force: true });
    say.ok(`Removed ${accountLabel(home, file)}`);
  }
  if (all) {
    // Counters and cooldowns are keyed by token, so leaving them behind is
    // harmless — but a full reset should not keep bookkeeping for sessions
    // that no longer exist.
    fs.rmSync(path.join(home, "pool-state.json"), { force: true });
  }
  const command = all ? "cogway login" : `cogway login --account ${account}`;
  say.info(`Add a session with \`${command}\`, then \`cogway restart\`.`);
}

function login(argv) {
  const config = settings();
  const target = loginTarget(config.NOTION_AGENT_HOME, option(argv, "--account"));
  const space = option(argv, "--space-name");

  const replacing = fs.existsSync(target);

  say.step(replacing ? "Replace a Notion session" : "Add a Notion session");
  if (replacing) {
    say.info(`${path.basename(target)} already holds a session; the new token replaces it.`);
    say.info("The new token is checked against Notion first — if it fails, the old one stays.");
    say.info("To add a second account instead of replacing this one, stop and run");
    say.info("  cogway login --account auto");
  }
  say.info("Open https://www.notion.so in a browser, then:");
  say.info("  DevTools → Application/Storage → Cookies → https://www.notion.so → token_v2");
  say.info("Paste only that value below, press Enter, then Ctrl+Z and Enter on Windows");
  say.info("(Ctrl+D on Linux/macOS). Nothing is echoed to your shell history.");
  say.plain("");

  const args = loginArgs({ target, spaceName: space, replacing });
  const result = spawnSync(venvBin("notion-agent"), args, { stdio: "inherit", cwd: ROOT });
  if (result.status !== 0) {
    say.bad("Could not store the session.");
    say.info("If the error mentions several workspaces, retry with --space-name \"My Workspace\".");
    say.info("If it mentions an invalid or expired token, copy token_v2 again — signing out");
    say.info("of Notion in the browser invalidates the old value immediately.");
    process.exitCode = 1;
    return;
  }
  const check = spawnSync(venvBin("notion-agent"), ["doctor", "--account", target, "--json"], {
    stdio: "inherit",
    cwd: ROOT,
  });
  if (check.status !== 0) {
    say.bad("The session was stored but did not pass `notion-agent doctor`.");
    process.exitCode = 1;
    return;
  }
  const count = accountFiles(settings().NOTION_AGENT_HOME).length;
  say.ok(`Session ${replacing ? "replaced" : "stored"} (${count} account file(s))`);
  say.info("Re-registering clients so the notion-private MCP server can be enabled.");
  applyClients(Object.keys(CLIENTS));
  say.info("Run `cogway restart` to pick the new session up — the pool is read once at startup.");
}

function opencode(argv) {
  const result = spawnSync("opencode", argv, {
    stdio: "inherit",
    env: { ...process.env, OPENCODE_CONFIG_DIR: openCodeProfileDir() },
    shell: process.platform === "win32",
  });
  if (result.error) {
    say.bad("OpenCode was not found on PATH. Install it and retry.");
    process.exitCode = 127;
    return;
  }
  process.exitCode = result.status ?? 0;
}

async function main() {
  const [command, ...argv] = process.argv.slice(2);
  switch (command) {
    case "setup":
      await setup({
        codeRoot: option(argv, "--code-root"),
        localTools: flag(argv, "--local-tools"),
        start: !flag(argv, "--no-start"),
        clients: option(argv, "--clients")?.split(",").map((name) => name.trim()),
      });
      break;
    case "login":
      login(argv);
      break;
    case "logout":
      logout(argv);
      break;
    case "start":
      if (flag(argv, "--foreground")) {
        foreground();
      } else {
        await start();
      }
      break;
    case "autostart":
      autostart(!flag(argv, "--off"));
      break;
    case "stop":
      stop();
      break;
    case "restart":
      await restart();
      break;
    case "status":
      await status({ json: flag(argv, "--json") });
      break;
    case "update":
      await update();
      break;
    case "doctor": {
      const problems = await doctor({ live: flag(argv, "--live") });
      process.exitCode = problems.length ? 1 : 0;
      break;
    }
    case "install":
    case "uninstall":
      applyClients(argv.length ? argv : Object.keys(CLIENTS), command);
      break;
    case "opencode":
      opencode(argv);
      break;
    case "help":
    case "--help":
    case "-h":
    case undefined:
      say.plain(USAGE);
      break;
    default:
      say.bad(`Unknown command: ${command}`);
      say.plain(USAGE);
      process.exitCode = 1;
  }
}

main().catch((error) => {
  say.bad(error.message);
  process.exitCode = 1;
});
