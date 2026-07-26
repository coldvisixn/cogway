# Changelog

## 2.0.0

Universalisation, packaging and a rewritten Claude Code path.

### Added

- **One cross-platform CLI.** `cogway setup | login | start | stop |
  restart | status | doctor | install | uninstall | autostart | opencode`
  replaces fourteen PowerShell, bash and Node scripts and adds macOS support.
  No root, no systemd requirement, no admin rights.
- **`cogway doctor`** validates the toolchain, configuration, credentials,
  model aliases and running services, and prints the command that fixes each
  problem it finds. **`--live`** additionally sends one short request per model
  per account, so which models a given Notion plan can actually reach is a
  measured fact rather than an assumption.
- **`cogway update`**, **`cogway login --account auto`**, and `cogway` /
  `cogway.cmd` wrappers so no documented command starts with `node`.
- **`QUICKSTART.ru.md`** for end users, and an "installing this for a user"
  section in `AGENTS.md` so an AI agent can perform the install without ever
  asking for the token.
- **Single `.env`** at the repository root, documented in `.env.example`, read
  by the bridge, the runtime and the CLI. Real environment variables override
  it, so a second checkout runs beside the first.
- **`cogway autostart`** registers the bridge as a systemd *user* unit, a
  launchd agent or a Startup entry, depending on the platform.
- English `README.md` plus Russian `README.ru.md`, and `docs/scaling.md` on
  multi-account limits, bottlenecks and risk.

### Changed — Claude Code

The Anthropic Messages endpoint was a degraded stub; it is now a real provider.

- **Several `tool_use` blocks per turn** via an `{"actions": [...]}` envelope,
  with per-tool schema validation. Invalid actions are dropped, not fatal.
- **Full content-block history** — `text`, `tool_use`, `tool_result` (including
  array content and `is_error`), `image`, `document` — with `tool_use.id` kept
  linked to its `tool_result`.
- **System prompts are compressed, not discarded.** Environment facts and
  CLAUDE.md/AGENTS.md instructions are forwarded; the client identity section
  that conflicts with Notion's safety layer is not.
- **Real incremental streaming.** Prose streams as it arrives; a planner
  envelope is withheld until it can be classified, so JSON never leaks as
  assistant text. Includes `ping`, correct block indices and optional thinking
  blocks when the client enables them.
- **One Notion thread per session**, with delta-only continuation, rollover and
  failover, matching the Codex path.
- `stop_reason` covers `end_turn`, `tool_use`, `max_tokens`, `stop_sequence`
  and `refusal`; usage reports real cache counters.
- Errors use the Anthropic shape, including inside an already-started stream.
- `count_tokens` estimates the prompt actually sent, tools and images included.
- Model ids such as `claude-sonnet-4-5-*`, `claude-opus-4-*` and
  `claude-3-5-haiku-*` are mapped automatically.

### Changed — architecture

- `bridge/server.py` went from 2,200 lines to routing only. Each protocol has
  its own adapter over a shared planner protocol (`planner.py`), turn executor
  (`turns.py`) and session state (`state.py`).
- Three private implementations of prompt building, tool-catalog rendering,
  tool-call extraction and model resolution collapsed into one.
- `/v1/chat/completions` now emits native `tool_calls` built from the *client's*
  catalog. The internal local-tools loop only runs for a client that sends no
  tools of its own, and the local-tools server is off by default.
- Codex may receive several output items per turn when the planner proposes
  independent actions.
- `turn_affinity.py` and `conversation_segments.py` merged into `state.py`.

### Fixed

- **An exhausted Notion AI allowance no longer gets retried every 30 seconds.**
  The library advises "retry immediately" for an empty response; that is right
  once and wrong forever after, because a spent allowance answers identically
  for hours. A repeated identical failure now escalates the cooldown up to 30
  minutes and resets on the next success. `cogway doctor --live` names quota
  exhaustion as the first thing to check, since the API does not distinguish it
  from a transient fault.
- **A timed-out account is now cooled down and failed over.** Previously a
  timeout raised straight out without recording a failure, so the stalled
  account stayed first in the rotation and stalled the next request too.
- **Conversation state no longer grows with history length.** Segments keep a
  bounded 64-entry fingerprint window plus a count instead of one hash per
  message, so the file rewritten on every turn stays small.
- **`portable()` no longer corrupts POSIX paths on Windows**, which affected
  WSL, container and remote-host configurations.
- **Background services survive terminal close on Windows.**
- `cogway stop` falls back to the listening port when the pid file is gone.
- Working-directory detection accepts both path conventions regardless of host.

### Removed

- `install.ps1`, `start.ps1`, `stop.ps1`, `status.ps1`, `verify.ps1`,
  `scripts/common.ps1`, `scripts/install-local.sh`, `opencode-notion.cmd`,
  `bridge/start.sh`, `runtime/start.sh`, `scripts/render-config.mjs`,
  `scripts/install-model-aliases.mjs`, `scripts/install-codex-config.mjs`,
  `scripts/check-layout.mjs`, `deploy/systemd/`, and the static
  `config/*.toml|jsonc|json` client templates — all superseded by the CLI.

## 1.x

Codex CLI and Codex for VS Code through the OpenAI Responses API, the Notion
account pool with failover and circuit breaker, native image attachments,
conversation segments and compaction, Opus 5 support and the VS Code model
picker compatibility patch.
