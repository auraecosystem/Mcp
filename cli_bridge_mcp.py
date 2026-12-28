from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, field_validator

# stdio transport owns stdout; never write logs or diagnostics to stdout.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("cli-bridge-mcp")

SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9._/@:=-]+$")
SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TERM")


@dataclass(frozen=True)
class CliSpec:
    binary: str
    resolved_path: str
    subcommands: frozenset[str]
    max_args: int = 16
    timeout_sec: float = 30.0
    max_output_bytes: int = 256_000


class SandboxPolicy:
    def __init__(self, roots: list[Path], cli_specs: dict[str, CliSpec]) -> None:
        if not roots:
            raise ValueError("At least one sandbox root directory is required")
        self.roots: tuple[Path, ...] = tuple(r.resolve(strict=True) for r in roots)
        self.cli_specs = cli_specs

    def resolve_path(self, raw_path: str, *, require_existing: bool = True) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.roots[0] / candidate
        resolved = candidate.resolve(strict=require_existing)
        if not any(resolved.is_relative_to(root) for root in self.roots):
            raise PermissionError(f"Path escapes sandbox roots: {resolved}")
        return resolved

    def clean_env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in SAFE_ENV_KEYS if k in os.environ}


def build_policy() -> SandboxPolicy:
    raw_roots = os.environ.get("MCP_SANDBOX_ROOTS", "")
    roots = [Path(p) for p in raw_roots.split(os.pathsep) if p.strip()]
    if not roots:
        roots = [Path.cwd()]

    specs: dict[str, CliSpec] = {}
    for name, subcmds in {
        "git": frozenset({"status", "diff", "log", "rev-parse"}),
        "rg": frozenset(),
    }.items():
        found = shutil.which(name)
        if found:
            specs[name] = CliSpec(binary=name, resolved_path=found, subcommands=subcmds)
    return SandboxPolicy(roots=roots, cli_specs=specs)


POLICY = build_policy()

mcp = MCPServer(
    "cli-bridge",
    instructions=(
        "Execute allowlisted local CLI tools inside sandboxed directories. "
        "Always pass workspace-relative or pre-approved paths; shell operators are forbidden."
    ),
)


class CliRunRequest(BaseModel):
    tool: Literal["git", "rg"] = Field(description="Allowlisted CLI binary")
    subcommand: str | None = Field(default=None, description="Required subcommand for multi-subcommand CLIs")
    args: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list,
        max_length=16,
        description="Flag/value tokens without shell metacharacters",
    )
    cwd: str = Field(default=".", description="Working directory inside sandbox")
    target_paths: list[str] = Field(
        default_factory=list,
        max_length=16,
        description="Paths resolved and verified against sandbox roots before execution",
    )
    timeout_sec: float = Field(default=15.0, ge=0.5, le=60.0)

    @field_validator("args")
    @classmethod
    def validate_args(cls, values: list[str]) -> list[str]:
        for token in values:
            if token.startswith("-") and "=" in token:
                key, val = token.split("=", 1)
                if not SAFE_ARG_RE.match(key) or not SAFE_ARG_RE.match(val):
                    raise ValueError(f"Unsafe flag token rejected: {token!r}")
            elif not SAFE_ARG_RE.match(token):
                raise ValueError(f"Unsafe argument token rejected: {token!r}")
        return values


class CliRunResult(BaseModel):
    ok: bool
    exit_code: int | None
    cwd: str
    stdout: str
    stderr: str
    truncated: bool


def _read_bounded(data: bytes, limit: int) -> tuple[str, bool]:
    if len(data) <= limit:
        return data.decode("utf-8", errors="replace"), False
    return data[:limit].decode("utf-8", errors="replace"), True


@mcp.tool(
    title="Run Sandboxed CLI",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
async def run_cli(req: CliRunRequest) -> CliRunResult:
    """Run an allowlisted local CLI binary with argv-only execution and sandboxed paths."""
    spec = POLICY.cli_specs.get(req.tool)
    if spec is None:
        raise ValueError(f"CLI binary not available or not allowlisted: {req.tool}")

    cwd_path = POLICY.resolve_path(req.cwd, require_existing=True)
    if not cwd_path.is_dir():
        raise NotADirectoryError(f"cwd is not a directory: {cwd_path}")

    argv: list[str] = [spec.resolved_path]
    if spec.subcommands:
        if req.subcommand not in spec.subcommands:
            raise ValueError(f"Subcommand {req.subcommand!r} is not allowlisted for {req.tool}")
        argv.append(req.subcommand)
    elif req.subcommand:
        raise ValueError(f"CLI {req.tool} does not accept subcommands")

    if len(req.args) > spec.max_args:
        raise ValueError(f"Too many arguments (max {spec.max_args})")
    argv.extend(req.args)

    for raw_target in req.target_paths:
        resolved_target = POLICY.resolve_path(raw_target, require_existing=True)
        argv.append(str(resolved_target))

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd_path),
        env=POLICY.clean_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    try:
        stdout_raw, stderr_raw = await asyncio.wait_for(
            proc.communicate(),
            timeout=min(req.timeout_sec, spec.timeout_sec),
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError(f"{req.tool} timed out and was terminated")

    stdout, out_trunc = _read_bounded(stdout_raw, spec.max_output_bytes)
    stderr, err_trunc = _read_bounded(stderr_raw, spec.max_output_bytes)
    rc = proc.returncode
    logger.info("tool=%s rc=%s cwd=%s", req.tool, rc, cwd_path)

    return CliRunResult(
        ok=(rc == 0),
        exit_code=rc,
        cwd=str(cwd_path),
        stdout=stdout,
        stderr=stderr,
        truncated=(out_trunc or err_trunc),
    )


if __name__ == "__main__":
    mcp.run()  # defaults to stdio transport
