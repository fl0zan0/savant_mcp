"""Host inventory (hosts.toml) and SSH execution on Savant hosts."""

from __future__ import annotations

import asyncio
import os
import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Looked up in this order: $SAVANT_MCP_HOSTS, ./hosts.toml (current directory),
# the repository checkout, then ~/.config/savant-mcp/hosts.toml.
HOSTS_CANDIDATES = (
    Path.cwd() / "hosts.toml",
    Path(__file__).resolve().parents[2] / "hosts.toml",
    Path.home() / ".config" / "savant-mcp" / "hosts.toml",
)

# sclibridge needs the Savant libs on the path and its full path.
SCLI = "LD_LIBRARY_PATH=/usr/local/lib /usr/local/bin/sclibridge"
RPM_DIR = "/home/RPM/GNUstep/Library/ApplicationSupport/RacePointMedia"


@dataclass(frozen=True)
class Host:
    name: str
    address: str
    user: str = "RPM"
    key: str | None = None
    port: int = 22
    description: str = ""


class HostError(RuntimeError):
    pass


def load_hosts() -> dict[str, Host]:
    env = os.environ.get("SAVANT_MCP_HOSTS")
    if env:
        path = Path(os.path.expanduser(env))
        if not path.exists():
            raise HostError(f"hosts file not found: {path} (from SAVANT_MCP_HOSTS)")
    else:
        path = next((p for p in HOSTS_CANDIDATES if p.exists()), None)
        if path is None:
            raise HostError("no hosts.toml found; looked in " + ", ".join(str(p) for p in HOSTS_CANDIDATES)
                            + ". Copy hosts.example.toml there, or set SAVANT_MCP_HOSTS.")
    data = tomllib.loads(path.read_text())
    hosts = {}
    for name, h in data.get("hosts", {}).items():
        hosts[name] = Host(
            name=name,
            address=h["address"],
            user=h.get("user", "RPM"),
            key=h.get("key"),
            port=int(h.get("port", 22)),
            description=h.get("description", ""),
        )
    if not hosts:
        raise HostError(f"no [hosts.*] entry in {path}")
    return hosts


def get_host(name: str | None) -> Host:
    hosts = load_hosts()
    if not name:
        return next(iter(hosts.values()))
    if name in hosts:
        return hosts[name]
    for h in hosts.values():  # accept the IP as well as the name
        if h.address == name:
            return h
    raise HostError(f"unknown host '{name}'. Known: {', '.join(hosts)}")


def q(s: str) -> str:
    """Quote one argument for the remote bash."""
    return shlex.quote(str(s))


@dataclass
class Result:
    stdout: str
    stderr: str
    code: int

    def text(self) -> str:
        out = self.stdout.rstrip()
        if self.code != 0:
            err = self.stderr.strip()
            out += f"\n[exit {self.code}]" + (f" {err}" if err else "")
        return out or "(no output)"


async def run(host: Host, script: str, timeout: float = 30) -> Result:
    """Run a bash script on the host. The script is sent on stdin to
    `bash -s`, so the remote login shell (zsh on Savant) never parses it."""
    control = f"/tmp/savant_mcp-{host.user}@{host.address}:{host.port}"
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={control}",
        "-o", "ControlPersist=120",
        "-o", "LogLevel=ERROR",
        "-p", str(host.port),
    ]
    if host.key:
        cmd += ["-i", os.path.expanduser(host.key), "-o", "IdentitiesOnly=yes"]
    cmd += [f"{host.user}@{host.address}", "bash -s"]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(script.encode()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise HostError(f"timeout after {timeout}s on {host.name} ({host.address})")
    if proc.returncode == 255:
        raise HostError(f"SSH to {host.name} ({host.address}) failed: {err.decode(errors='replace').strip()}")
    return Result(out.decode(errors="replace"), err.decode(errors="replace"), proc.returncode or 0)
