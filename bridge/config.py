"""Single source of configuration for every cogway process.

One `.env` file at the repository root configures the bridge, the optional
local-tools runtime and the CLI. Real environment variables always win, so a
second checkout can run beside the first by exporting a handful of overrides.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: Legacy location. Installations made before the unified `.env` landed keep
#: their secret and port here, so it is still read as a fallback.
LEGACY_RUNTIME_ENV = PROJECT_ROOT / "runtime" / ".env"


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv file. Missing files yield an empty mapping."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf8")
    except OSError:
        return values
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _env_files() -> list[Path]:
    override = os.getenv("COGWAY_ENV_FILE") or os.getenv("NOTIONCODE_ENV_FILE")
    files = [Path(override).expanduser()] if override else [PROJECT_ROOT / ".env"]
    runtime_env = os.getenv("NOTION_RUNTIME_ENV")
    files.append(Path(runtime_env).expanduser() if runtime_env else LEGACY_RUNTIME_ENV)
    return files


@dataclass(frozen=True, slots=True)
class Settings:
    account_home: Path
    code_root: Path
    bridge_host: str
    bridge_port: int
    runtime_port: int
    runtime_secret: str
    local_tools: bool
    inference_timeout_seconds: float
    reasoning_effort: str
    workflow_id: str
    max_accounts: int

    @property
    def runtime_endpoint(self) -> str:
        if not self.runtime_secret:
            raise RuntimeError(
                "Local tools are enabled but MCP_PATH_SECRET is missing. "
                "Run `cogway setup` to generate one, or set COGWAY_LOCAL_TOOLS=off."
            )
        return f"http://127.0.0.1:{self.runtime_port}/mcp/{self.runtime_secret}"


def _flag(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_settings() -> Settings:
    """Build settings from the environment layered over the dotenv files."""
    values: dict[str, str] = {}
    for path in reversed(_env_files()):
        values.update(read_env_file(path))
    values.update({key: value for key, value in os.environ.items() if value != ""})

    def get(*names: str, default: str = "") -> str:
        """First non-empty value among `names`, newest name first.

        The trailing names are what earlier releases called the same setting;
        an existing `.env` keeps working after an upgrade without editing.
        """
        for name in names:
            value = values.get(name)
            if value:
                return value
        return default

    account_home = Path(
        get("NOTION_AGENT_HOME", default=str(Path.home() / ".notionagents"))
    ).expanduser()
    code_root = Path(get("CODE_ROOT", default=str(Path.home()))).expanduser().resolve()
    # `PORT` is the historical name the runtime `.env` used for the tools server.
    runtime_port = int(get("COGWAY_RUNTIME_PORT", "NOTION_RUNTIME_PORT", "PORT", default="8787"))
    secret = get("MCP_PATH_SECRET")
    return Settings(
        account_home=account_home,
        code_root=code_root,
        bridge_host=get("COGWAY_BRIDGE_HOST", "NOTION_BRIDGE_HOST", default="127.0.0.1"),
        bridge_port=int(get(
            "COGWAY_BRIDGE_PORT", "NOTION_BRIDGE_PORT", "NOTION_FABLE_PORT", default="8765"
        )),
        runtime_port=runtime_port,
        runtime_secret=secret,
        local_tools=_flag(
            values.get("COGWAY_LOCAL_TOOLS") or values.get("NOTION_LOCAL_TOOLS"),
            bool(secret),
        ),
        inference_timeout_seconds=max(1.0, float(get(
            "COGWAY_INFERENCE_TIMEOUT_SECONDS",
            "NOTION_INFERENCE_TIMEOUT_SECONDS",
            default="180",
        ))),
        reasoning_effort=get(
            "COGWAY_REASONING_EFFORT", "NOTION_REASONING_EFFORT", default="high"
        ),
        workflow_id=get("COGWAY_WORKFLOW_ID", "NOTION_WORKFLOW_ID"),
        max_accounts=int(get("COGWAY_MAX_ACCOUNTS", "NOTION_MAX_ACCOUNTS", default="10")),
    )


@lru_cache(maxsize=1)
def settings() -> Settings:
    return load_settings()
