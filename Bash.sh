uv add "mcp[cli]" pydantic
MCP_SANDBOX_ROOTS="/workspace/repo" uv run python -c '
import asyncio
from pathlib import Path
from cli_bridge_mcp import CliRunRequest, run_cli

async def main() -> None:
    res = await run_cli(CliRunRequest(tool="git", subcommand="rev-parse", args=["--is-inside-work-tree"], cwd="."))
    assert res.ok and res.stdout.strip() == "true"
    try:
        await run_cli(CliRunRequest(tool="git", subcommand="status", cwd="/etc"))
        raise AssertionError("Sandbox escape was not blocked")
    except PermissionError:
        pass
    print("PASS")

asyncio.run(main())
'
