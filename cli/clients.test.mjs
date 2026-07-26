import assert from "node:assert/strict";
import test from "node:test";
import path from "node:path";

import {
  claudeEnv,
  cleanCodexConfig,
  composeCodexConfig,
  mergeClaudeSettings,
  renderCodexConfig,
  renderOpenCodeConfig,
  stripClaudeSettings,
} from "./clients.mjs";
import {
  accountLabel,
  accountPath,
  loginArgs,
  logoutTargets,
  parseEnv,
  resolveSettings,
} from "./config.mjs";

const OPTIONS = { bridgePort: "8765", mcpEnabled: true, accountHome: "/home/u/.notionagents" };

const USER_CODEX = `# my own settings
approval_policy = "on-request"

[projects.'/srv/app']
trust_level = "trusted"

[mcp_servers.my-tool]
command = "node"
args = ["/opt/my-tool.js"]
`;

test("codex install keeps every unrelated user setting", () => {
  const result = composeCodexConfig(USER_CODEX, renderCodexConfig(OPTIONS));
  assert.match(result, /approval_policy = "on-request"/);
  assert.match(result, /\[projects\.'\/srv\/app']/);
  assert.match(result, /\[mcp_servers\.my-tool]/);
  assert.match(result, /\[model_providers\.notion-ai]/);
  assert.match(result, /base_url = "http:\/\/127\.0\.0\.1:8765\/v1"/);
});

test("codex install is idempotent", () => {
  const once = composeCodexConfig(USER_CODEX, renderCodexConfig(OPTIONS));
  const twice = composeCodexConfig(once, renderCodexConfig(OPTIONS));
  assert.equal(once, twice);
});

test("codex uninstall leaves the user config as it was", () => {
  const installed = composeCodexConfig(USER_CODEX, renderCodexConfig(OPTIONS));
  const cleaned = cleanCodexConfig(installed);
  assert.match(cleaned, /approval_policy = "on-request"/);
  assert.match(cleaned, /\[mcp_servers\.my-tool]/);
  assert.doesNotMatch(cleaned, /notion-ai/);
  assert.doesNotMatch(cleaned, /notion-private/);
  assert.doesNotMatch(cleaned, /model_provider =/);
});

// Upgrading from either former project name must not leave two managed blocks
// behind: the second one would silently override the first.
for (const marker of ["cogway", "notioncode", "notioncode_mcp"]) {
  test(`blocks written under the "${marker}" name are replaced, not duplicated`, () => {
    const previous = `${USER_CODEX}
# BEGIN ${marker} managed tables
[model_providers.notion-ai]
base_url = "http://127.0.0.1:9999/v1"
# END ${marker} managed tables
`;
    const result = composeCodexConfig(previous, renderCodexConfig(OPTIONS));
    assert.equal(result.match(/\[model_providers\.notion-ai]/g).length, 1);
    assert.doesNotMatch(result, /9999/);
    assert.match(result, /base_url = "http:\/\/127\.0\.0\.1:8765\/v1"/);
  });
}

test("the mcp server is told where the account files live", () => {
  const result = renderCodexConfig(OPTIONS);
  assert.match(result, /\[mcp_servers\.notion-private\.env]/);
  assert.match(result, /NOTION_AGENT_HOME = "\/home\/u\/\.notionagents"/);
});

test("the mcp server stays disabled until a session exists", () => {
  assert.match(renderCodexConfig({ ...OPTIONS, mcpEnabled: false }), /enabled = false/);
  assert.match(renderCodexConfig(OPTIONS), /enabled = true/);
});

test("claude settings merge preserves unrelated user keys", () => {
  const existing = {
    model: "opus",
    permissions: { allow: ["Bash(git:*)"] },
    env: { MY_VAR: "keep me" },
  };
  const merged = mergeClaudeSettings(existing, claudeEnv(OPTIONS));
  assert.equal(merged.model, "opus");
  assert.deepEqual(merged.permissions, { allow: ["Bash(git:*)"] });
  assert.equal(merged.env.MY_VAR, "keep me");
  assert.equal(merged.env.ANTHROPIC_BASE_URL, "http://127.0.0.1:8765");
  assert.equal(merged.env.ANTHROPIC_DEFAULT_OPUS_MODEL, "opus-5");
});

test("claude uninstall removes only the keys we own", () => {
  const merged = mergeClaudeSettings({ env: { MY_VAR: "keep me" } }, claudeEnv(OPTIONS));
  const stripped = stripClaudeSettings(merged);
  assert.deepEqual(stripped.env, { MY_VAR: "keep me" });
});

test("claude uninstall drops an env block that becomes empty", () => {
  const stripped = stripClaudeSettings(mergeClaudeSettings({}, claudeEnv(OPTIONS)));
  assert.equal(stripped.env, undefined);
});

test("claude install is idempotent", () => {
  const once = mergeClaudeSettings({ model: "opus" }, claudeEnv(OPTIONS));
  const twice = mergeClaudeSettings(once, claudeEnv(OPTIONS));
  assert.deepEqual(once, twice);
});

test("opencode profile points at the bridge and carries the account home", () => {
  const config = renderOpenCodeConfig(OPTIONS);
  assert.equal(config.provider.notion.options.baseURL, "http://127.0.0.1:8765/v1");
  assert.deepEqual(Object.keys(config.provider.notion.models), [
    "fable-5", "gpt-5.6-sol", "opus-5",
  ]);
  assert.equal(
    config.mcp["notion-private"].environment.NOTION_AGENT_HOME,
    "/home/u/.notionagents",
  );
});

test("no rendered client config contains a credential", () => {
  const rendered = [
    renderCodexConfig(OPTIONS),
    JSON.stringify(renderOpenCodeConfig(OPTIONS)),
    JSON.stringify(claudeEnv(OPTIONS)),
  ].join("\n");
  assert.doesNotMatch(rendered, /token_v2/);
  assert.doesNotMatch(rendered, /\bsk-[A-Za-z0-9_-]{12,}/);
  assert.doesNotMatch(rendered, /\beyJ[A-Za-z0-9_-]{20,}\./);
});

test("dotenv parsing ignores comments and strips quotes", () => {
  const values = parseEnv(`
# a comment
COGWAY_BRIDGE_PORT=8765
CODE_ROOT="/srv/my app"
EMPTY=
NOT_AN_ASSIGNMENT
`);
  assert.equal(values.COGWAY_BRIDGE_PORT, "8765");
  assert.equal(values.CODE_ROOT, "/srv/my app");
  assert.equal(values.EMPTY, "");
  assert.equal(values.NOT_AN_ASSIGNMENT, undefined);
});

test("settings honour the pre-rename variable names", () => {
  // A user upgrading from the old release keeps an .env full of NOTION_* names.
  const legacy = resolveSettings({ NOTION_BRIDGE_PORT: "9911" }, {});
  assert.equal(legacy.COGWAY_BRIDGE_PORT, "9911");

  // The current name wins wherever both appear.
  const both = resolveSettings(
    { NOTION_BRIDGE_PORT: "9911", COGWAY_BRIDGE_PORT: "9922" }, {},
  );
  assert.equal(both.COGWAY_BRIDGE_PORT, "9922");

  // A real environment variable beats the file.
  const overridden = resolveSettings(
    { COGWAY_BRIDGE_PORT: "9922" }, { COGWAY_BRIDGE_PORT: "9933" },
  );
  assert.equal(overridden.COGWAY_BRIDGE_PORT, "9933");

  // Untouched settings keep their defaults.
  assert.equal(legacy.COGWAY_BRIDGE_HOST, "127.0.0.1");
  assert.equal(legacy.COGWAY_LOCAL_TOOLS, "off");
});

test("replacing a session forces the overwrite, adding one does not", () => {
  // `notion-agent init` exits 2 with "already exists" and writes nothing
  // unless --force is passed, so without it the token of a dead account could
  // never be swapped through `cogway login`.
  const replace = loginArgs({ target: "/home/u/.notionagents/notion_account.json", replacing: true });
  assert.ok(replace.includes("--force"));
  assert.deepEqual(replace.slice(0, 5), [
    "init", "--token-v2", "-", "--account", "/home/u/.notionagents/notion_account.json",
  ]);

  // A fresh slot is empty, so forcing would only hide a mistake.
  const fresh = loginArgs({ target: "/home/u/.notionagents/accounts/account-02.json" });
  assert.ok(!fresh.includes("--force"));

  // The token still arrives on stdin in both cases, never as an argument:
  // every value is either a flag, the account path, or the "-" placeholder.
  for (const args of [replace, fresh]) {
    assert.equal(args[args.indexOf("--token-v2") + 1], "-");
    const target = args[args.indexOf("--account") + 1];
    const values = args.filter((value) => !value.startsWith("--"));
    assert.deepEqual(values, ["init", "-", target]);
  }

  // --space-name survives alongside --force.
  const named = loginArgs({ target: "/tmp/a.json", spaceName: "My Workspace", replacing: true });
  assert.ok(named.includes("--force"));
  assert.equal(named[named.indexOf("--space-name") + 1], "My Workspace");
});

// Paths are built with path.join, so the separator differs per platform and
// the expectations have to be built the same way.
const HOME = path.join("/home", "u", ".notionagents");
const PRIMARY_FILE = path.join(HOME, "notion_account.json");
const SECOND_FILE = path.join(HOME, "accounts", "account-02.json");

test("sessions are named the same way they are addressed", () => {
  assert.equal(accountPath(HOME, ""), PRIMARY_FILE);
  assert.equal(accountPath(HOME, "primary"), PRIMARY_FILE);
  assert.equal(accountPath(HOME, "account-02"), SECOND_FILE);
  // A name pasted with its extension still resolves to one file, not two.
  assert.equal(accountPath(HOME, "account-02.json"), SECOND_FILE);

  assert.equal(accountLabel(HOME, PRIMARY_FILE), "primary");
  assert.equal(accountLabel(HOME, SECOND_FILE), "account-02");
});

test("logout frees slots and refuses the ways you could delete the wrong one", () => {
  const home = HOME;
  const files = [PRIMARY_FILE, SECOND_FILE];

  // Naming a session removes exactly that one.
  assert.deepEqual(logoutTargets(home, { account: "account-02", files }), [SECOND_FILE]);
  assert.deepEqual(logoutTargets(home, { account: "primary", files }), [PRIMARY_FILE]);

  // --all is how you start over once every slot holds a dead account.
  assert.deepEqual(logoutTargets(home, { all: true, files }), files);

  // Naming nothing deletes nothing: the command lists sessions instead.
  assert.deepEqual(logoutTargets(home, { files }), []);

  // "auto" means "next free slot" — never something you meant to delete.
  assert.throws(() => logoutTargets(home, { account: "auto", files }), /--all/);

  // A typo must not silently succeed and leave the dead account in place.
  assert.throws(() => logoutTargets(home, { account: "account-99", files }),
    /No session named "account-99".*primary, account-02/s);
});
