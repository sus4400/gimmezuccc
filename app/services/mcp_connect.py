"""Universal MCP connection helper for MoneyPrinterTurbo.

Generates ready-to-use local stdio MCP configurations for any MCP-compatible
AI/agent client (Antigravity, Claude Desktop, Claude Code, OpenCode, Cursor,
Windsurf, Cline / Roo Code, DeepSeek / Generic MCP clients), safely writes
merged config files without overwriting other servers, and verifies the live
local MCP server via a real JSON-RPC `initialize` + `tools/list` handshake.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.utils import utils

SERVER_KEY = "moneyprinterturbo"


@dataclass(frozen=True, slots=True)
class MCPClientPreset:
    client_id: str
    display_name: str
    config_format: str  # "mcpServers" | "opencode"
    description: str
    supports_auto_install: bool = True
    cli_hint_template: str = ""


MCP_CLIENT_PRESETS: tuple[MCPClientPreset, ...] = (
    MCPClientPreset(
        client_id="antigravity",
        display_name="Antigravity (Gemini)",
        config_format="mcpServers",
        description="Google Antigravity global MCP configuration (~/.gemini/config/mcp_config.json).",
    ),
    MCPClientPreset(
        client_id="claude_desktop",
        display_name="Claude Desktop",
        config_format="mcpServers",
        description="Anthropic Claude Desktop app MCP configuration.",
    ),
    MCPClientPreset(
        client_id="claude_code",
        display_name="Claude Code (CLI / .mcp.json)",
        config_format="mcpServers",
        description="Claude Code project `.mcp.json` or CLI `claude mcp add` command.",
        cli_hint_template=(
            'claude mcp add --transport stdio moneyprinterturbo '
            '-e PYTHONPATH="{root}" -e MPT_HOME="{root}" '
            '-- "{python}" -m app.mcp_server'
        ),
    ),
    MCPClientPreset(
        client_id="opencode",
        display_name="OpenCode",
        config_format="opencode",
        description="OpenCode local MCP configuration (~/.config/opencode/opencode.json).",
    ),
    MCPClientPreset(
        client_id="cursor",
        display_name="Cursor",
        config_format="mcpServers",
        description="Cursor IDE global MCP configuration (~/.cursor/mcp.json).",
    ),
    MCPClientPreset(
        client_id="windsurf",
        display_name="Windsurf",
        config_format="mcpServers",
        description="Windsurf IDE MCP configuration (~/.codeium/windsurf/mcp_config.json).",
    ),
    MCPClientPreset(
        client_id="generic",
        display_name="DeepSeek / Cline / Roo Code / Any MCP Client",
        config_format="mcpServers",
        description="Standard stdio MCP JSON snippet compatible with Cline, Roo Code, DeepSeek MCP hosts, and any MCP client.",
        supports_auto_install=False,
    ),
)


def get_client_preset(client_id: str) -> MCPClientPreset:
    cleaned = str(client_id or "").strip().lower()
    for preset in MCP_CLIENT_PRESETS:
        if preset.client_id == cleaned:
            return preset
    return MCP_CLIENT_PRESETS[-1]


def detect_runtime_paths() -> tuple[str, str]:
    """Return (python_executable, repo_root) using forward slashes for portable JSON."""
    py_exe = Path(sys.executable).resolve().as_posix()
    root_dir = Path(utils.root_dir()).resolve().as_posix()
    return py_exe, root_dir


def resolve_client_config_path(
    client_id: str, *, home_dir: Path | None = None, repo_root: Path | None = None
) -> Path | None:
    """Return the conventional config file path for the chosen MCP client."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    root = Path(repo_root) if repo_root is not None else Path(utils.root_dir()).resolve()
    cid = str(client_id or "").strip().lower()

    if cid == "antigravity":
        return home / ".gemini" / "config" / "mcp_config.json"
    if cid == "claude_desktop":
        if sys.platform == "win32":
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else (home / "AppData" / "Roaming")
            return base / "Claude" / "claude_desktop_config.json"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    if cid == "claude_code":
        return root / ".mcp.json"
    if cid == "opencode":
        return home / ".config" / "opencode" / "opencode.json"
    if cid == "cursor":
        return home / ".cursor" / "mcp.json"
    if cid == "windsurf":
        return home / ".codeium" / "windsurf" / "mcp_config.json"
    return None


def build_client_config_snippet(
    client_id: str,
    *,
    python_exe: str | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Build the JSON config object for the requested MCP client."""
    py_exe, root_dir = detect_runtime_paths()
    py = Path(python_exe).as_posix() if python_exe else py_exe
    root = Path(repo_root).as_posix() if repo_root else root_dir
    preset = get_client_preset(client_id)

    if preset.config_format == "opencode":
        return {
            "mcp": {
                SERVER_KEY: {
                    "type": "local",
                    "command": [py, "-m", "app.mcp_server"],
                    "environment": {
                        "PYTHONPATH": root,
                        "MPT_HOME": root,
                    },
                    "enabled": True,
                }
            }
        }

    return {
        "mcpServers": {
            SERVER_KEY: {
                "command": py,
                "args": ["-m", "app.mcp_server"],
                "env": {
                    "PYTHONPATH": root,
                    "MPT_HOME": root,
                },
            }
        }
    }


def build_cli_command_hint(
    client_id: str,
    *,
    python_exe: str | None = None,
    repo_root: str | None = None,
) -> str:
    """Return an optional CLI registration one-liner (e.g. `claude mcp add`)."""
    preset = get_client_preset(client_id)
    if not preset.cli_hint_template:
        return ""
    py_exe, root_dir = detect_runtime_paths()
    py = Path(python_exe).as_posix() if python_exe else py_exe
    root = Path(repo_root).as_posix() if repo_root else root_dir
    return preset.cli_hint_template.format(python=py, root=root)


def is_client_configured(
    client_id: str, *, home_dir: Path | None = None, repo_root: Path | None = None
) -> bool:
    """Return True if the target client config already contains `moneyprinterturbo`."""
    path = resolve_client_config_path(client_id, home_dir=home_dir, repo_root=repo_root)
    if path is None or not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    preset = get_client_preset(client_id)
    container_key = "mcp" if preset.config_format == "opencode" else "mcpServers"
    servers = data.get(container_key)
    return isinstance(servers, dict) and SERVER_KEY in servers


def install_client_config(
    client_id: str,
    *,
    home_dir: Path | None = None,
    repo_root: Path | None = None,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Safely merge MoneyPrinterTurbo into the chosen MCP client's config JSON."""
    preset = get_client_preset(client_id)
    target = resolve_client_config_path(
        preset.client_id, home_dir=home_dir, repo_root=repo_root
    )
    if target is None or not preset.supports_auto_install:
        raise ValueError(
            f"Client '{preset.display_name}' uses manual JSON paste (no standard config path)."
        )

    existing: dict[str, Any] = {}
    if target.is_file():
        raw = target.read_text(encoding="utf-8").strip()
        if raw:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"Existing config file is not a JSON object: {target}")
            existing = parsed

    snippet = build_client_config_snippet(
        preset.client_id,
        python_exe=python_exe,
        repo_root=str(repo_root) if repo_root else None,
    )
    container_key = "mcp" if preset.config_format == "opencode" else "mcpServers"
    current_group = existing.get(container_key)
    if not isinstance(current_group, dict):
        current_group = {}
    current_group[SERVER_KEY] = snippet[container_key][SERVER_KEY]
    existing[container_key] = current_group

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp_path, target)

    return {
        "client_id": preset.client_id,
        "display_name": preset.display_name,
        "config_path": str(target),
        "server_key": SERVER_KEY,
        "installed": True,
    }


def test_mcp_server_handshake(
    *, timeout_seconds: float = 15.0
) -> tuple[bool, str, list[str], float]:
    """Verify the local stdio MCP server responds cleanly to initialize + tools/list."""
    started = time.perf_counter()
    py_exe, root_dir = detect_runtime_paths()
    env = dict(os.environ)
    env["PYTHONPATH"] = root_dir
    env["MPT_HOME"] = root_dir

    requests = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "mpt-health-check", "version": "1.0"},
                },
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )

    try:
        proc = subprocess.run(
            [py_exe, "-m", "app.mcp_server"],
            input=requests,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            cwd=root_dir,
            env=env,
        )
    except subprocess.TimeoutExpired:
        elapsed = time.perf_counter() - started
        return (
            False,
            f"Local MCP server timed out after {timeout_seconds:.0f}s.",
            [],
            elapsed,
        )
    except Exception as exc:
        elapsed = time.perf_counter() - started
        return False, f"Failed to launch local MCP server: {exc}", [], elapsed

    elapsed = time.perf_counter() - started
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        stderr_hint = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        return (
            False,
            f"MCP server returned no JSON-RPC output (exit={proc.returncode}): {stderr_hint[0]}",
            [],
            elapsed,
        )

    init_ok = False
    tools: list[str] = []
    for line in lines:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            return (
                False,
                f"MCP stdout contained non-JSON output ({exc}): {line[:120]}",
                [],
                elapsed,
            )
        if msg.get("id") == 1 and isinstance(msg.get("result"), dict):
            init_ok = True
        if msg.get("id") == 2 and isinstance(msg.get("result"), dict):
            raw_tools = msg["result"].get("tools") or []
            tools = [str(t.get("name") or "") for t in raw_tools if isinstance(t, dict)]

    if not init_ok or not tools:
        return (
            False,
            "MCP server did not complete initialize + tools/list handshake cleanly.",
            tools,
            elapsed,
        )

    return (
        True,
        f"Local MCP server ready ({len(tools)} tools exposed via stdio).",
        tools,
        elapsed,
    )
