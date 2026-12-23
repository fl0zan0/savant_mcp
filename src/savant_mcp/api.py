"""Client for the host's local Savant OpenAPI (openapi-go, http://127.0.0.1:3062,
no auth on loopback), reached with curl over the SSH connection.

Findings on a real host (da Vinci 11/12, 2026-12), which shape the tools:
- every PUT answers {"data":"Request sent"}, even for a command the service
  does not have: validate names with /config/services/{service}/commands;
- /control/hvac/.../{command} passes the name verbatim and adds
  ThermostatAddress; the documented SetModeHeat / SetHeatPointTemperature do
  not exist on a single-setpoint thermostat (SetHVACModeHeat,
  SetSingleSetPointTemperature do);
- /control/lighting/{zone}/loads/{load}/level/{n} sends DimmerSet with the
  load's addresses and fade: reliable;
- .../command {"command":"On"} sets 100 even when the load is already on
  (the doc says "do nothing");
- .../colorandlevel rejects numbers, and still sends a DimmerSet with empty
  fields: not used.
"""

from __future__ import annotations

import json
import shlex
import time
from urllib.parse import quote

from .hosts import Host, HostError, run

BASE = "http://127.0.0.1:3062"
SEP = "__SAVANT_MCP_SEP__"
CACHE_TTL = 300

_cache: dict[tuple[str, str], tuple[float, object]] = {}


def path(*parts: str) -> str:
    return "/" + "/".join(quote(str(p), safe="") for p in parts)


async def get_many(host: Host, paths: list[str], cache: bool = True) -> list[object]:
    """GET several API paths in one SSH round trip; returns each `data` field."""
    now = time.monotonic()
    out: dict[str, object] = {}
    todo = []
    for p in paths:
        hit = _cache.get((host.name, p))
        if cache and hit and now - hit[0] < CACHE_TTL:
            out[p] = hit[1]
        elif p not in todo:
            todo.append(p)
    if todo:
        script = "".join(f"curl -s -m8 {shlex.quote(BASE + p)}; echo; echo {SEP}\n" for p in todo)
        res = await run(host, script, timeout=15 + 3 * len(todo))
        chunks = res.stdout.split(SEP + "\n")
        if len(chunks) < len(todo):
            raise HostError(f"OpenAPI call failed: {res.text()}")
        for p, raw in zip(todo, chunks):
            raw = raw.strip()
            try:
                j = json.loads(raw)
            except json.JSONDecodeError:
                raise HostError(f"OpenAPI {p}: not JSON (is openapi-go running?): {raw[:200]!r}")
            if isinstance(j, dict) and "error" in j:
                raise HostError(f"OpenAPI {p}: {j['error']}")
            data = j.get("data") if isinstance(j, dict) and "data" in j else j
            out[p] = data
            _cache[(host.name, p)] = (now, data)
    return [out[p] for p in paths]


async def get(host: Host, p: str, cache: bool = True):
    return (await get_many(host, [p], cache))[0]


async def put(host: Host, p: str, body: dict | None = None) -> str:
    args = f"-X PUT -H 'Content-Type: application/json' -d {shlex.quote(json.dumps(body or {}))}"
    res = await run(host, f"curl -s -m8 {args} {shlex.quote(BASE + p)}", timeout=20)
    raw = res.stdout.strip()
    try:
        j = json.loads(raw)
    except json.JSONDecodeError:
        raise HostError(f"OpenAPI PUT {p}: {res.text()}")
    if isinstance(j, dict) and "error" in j:
        raise HostError(f"OpenAPI PUT {p}: {j['error']}")
    return str(j.get("data", j)) if isinstance(j, dict) else str(j)


async def service_commands(host: Host, service: str) -> list[str]:
    return list(await get(host, path("config", "services", service, "commands")) or [])


def norm(s: str) -> str:
    """Case- and accent-insensitive form of a name."""
    import unicodedata

    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return " ".join(s.casefold().split())


def match(items: list[dict], name: str | None, keys=("name",)) -> list[dict]:
    """Items whose name matches (exact first, then contains), case/accents ignored."""
    if not name:
        return items
    n = norm(name)
    exact = [i for i in items if any(norm(i.get(k, "")) == n for k in keys)]
    return exact or [i for i in items if any(n in norm(i.get(k, "")) for k in keys)]
