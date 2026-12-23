"""Savant MCP server: troubleshoot and control Savant hosts over SSH."""

from __future__ import annotations

import asyncio
import base64
import json
import re

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import api
from .hosts import RPM_DIR, SCLI, HostError, get_host, load_hosts, q, run

MAX_OUT = 20_000

INSTRUCTIONS = """\
Tools to troubleshoot and control Savant home-automation hosts (Savant Embedded
Linux) over SSH. Every tool takes an optional `host` (name or IP from
list_hosts); without it the default host is used.

Typical flow for control: list_zones -> list_services(zone) -> read_state /
find_states to see current values -> list_commands(service) for the valid
requests and their arguments -> service_request or write_state.
A service is identified by the string list_services returns, e.g.
"Salon-TV-Television-1-SVC_AV_TV"; service_request appends the request name.
Read the current state before changing anything, and say what you will change.

Typical flow for troubleshooting: host_status first (uptime, disk, load,
crashed/missing daemons), then read_log (journal, with a grep filter and
`since`), then find_states for the device concerned.

Lights and thermostats have their own tools, which find them by room and name
through the host's local Savant OpenAPI and check the result: list_lights / set_light,
list_thermostats / set_thermostat. Prefer them to service_request.
Savant 12.1: get_weather (host weather service), get_energy (energy monitors),
set_thermostat fan/humidity, audio_interrupt (AIS chime; makes sound, ask first).
Music: list_favorites / play_favorite. A radio is played only from the room's
favorites or home screen; if it is not there, say it was not found (no search).

find_states runs `sclibridge statenames`, which costs the host CPU: always give
a narrow filter and avoid repeating it.
Answer in the user's language.
"""

mcp = MCPServer("savant", instructions=INSTRUCTIONS)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DANGER = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


def _cap(text: str) -> str:
    if len(text) <= MAX_OUT:
        return text
    return text[:MAX_OUT] + f"\n... [truncated, {len(text) - MAX_OUT} more chars]"


async def _sh(host: str | None, script: str, timeout: float = 30) -> str:
    try:
        h = get_host(host)
        text = (await run(h, script, timeout)).text()
        # sclibridge prints GNUstep noise like "Block_release called upon a stack Block"
        text = "\n".join(l for l in text.splitlines() if not l.startswith("Block_release"))
        return _cap(text)
    except HostError as e:
        return f"ERROR: {e}"


# --------------------------------------------------------------------- hosts


@mcp.tool(annotations=READ)
async def list_hosts() -> str:
    """List the Savant hosts this server knows (the first is the default)."""
    try:
        hosts = load_hosts()
    except HostError as e:
        return f"ERROR: {e}"
    return "\n".join(
        f"{h.name}\t{h.address}\t{h.user}\t{h.description}" for h in hosts.values()
    )


@mcp.tool(annotations=READ)
async def host_status(host: str | None = None) -> str:
    """Health overview of a host: system name, OS, uptime/load, memory, disk,
    failed systemd units, state of the main Savant daemons, recent errors.
    Start every troubleshooting session here."""
    script = f"""
A={RPM_DIR}
echo "== system"
hostname
grep -A1 -E 'RPMSystemName|RPMSystemRole' $A/rpmSystemInfo.plist | grep string | sed 's/<[^>]*>//g;s/^[ \\t]*//'
grep -E '^(NAME|VERSION)=' /etc/os-release
uptime
echo "== memory"; free -m | head -2
echo "== disk"; df -h / /data | tail -n +2
echo "   (note: / around 93% is normal, it is the firmware image)"
echo "== failed units"; systemctl --failed --no-legend --no-pager 2>/dev/null || true
echo "== savant daemons (count, oldest uptime)"
for p in startupManager rpmStateCenter rpmMonitord avc avcEmb DIS SVC edm openapi-go DynamicConfigMa "Media Controlle" "Debug and Manag" CameraServer PeripheralDevic; do
  n=$(pgrep -x "$p" | wc -l)
  e=$(ps -o etime= -p "$(pgrep -xo "$p" 2>/dev/null)" 2>/dev/null | tr -d ' ')
  printf '%-18s %3s  %s\\n' "$p" "$n" "${{e:-NOT RUNNING}}"
done
echo "== errors in journal, last 24h (top 15)"
journalctl --no-pager -p err --since -24h -o cat 2>/dev/null | sed -E 's/[0-9]+/N/g' | sort | uniq -c | sort -rn | head -15
echo "== recent crashes (last 7 days)"
journalctl --no-pager --since -7d -o short 2>/dev/null | grep -iE 'core dumped|SIGABRT|SIGSEGV|segfault|Main process exited' | tail -10
"""
    return await _sh(host, script, timeout=45)


# --------------------------------------------------------------------- zones / services / states


@mcp.tool(annotations=READ)
async def list_zones(host: str | None = None) -> str:
    """List the user zones (rooms) of the host."""
    return await _sh(host, f"{SCLI} userzones")


def _parse_service(zone: str, line: str) -> dict:
    d = {"service": line}
    if not line.startswith(zone + "-"):
        return d
    head, _, rest = line[len(zone) + 1 :].partition("-")
    parts = rest.rsplit("-", 2)
    if len(parts) == 3:
        d.update(component=head, logical=parts[0], variant=parts[1], type=parts[2])
    return d


@mcp.tool(annotations=READ)
async def list_services(zone: str, host: str | None = None) -> str:
    """List the services of a zone. Each line is a service id
    (zone-component-logical-variant-type) usable with service_request.
    Returns JSON: [{service, component, logical, variant, type}]."""
    out = await _sh(host, f"{SCLI} servicesforzone {q(zone)}")
    if out.startswith("ERROR"):
        return out
    lines = [l for l in out.splitlines() if l.strip() and not l.startswith("[exit")]
    return json.dumps([_parse_service(zone, l) for l in lines], ensure_ascii=False, indent=1)


@mcp.tool(annotations=READ)
async def find_states(filter: str, host: str | None = None, limit: int = 200) -> str:
    """Find state names matching a regular expression (sclibridge statenames).
    Costly on the host: use a narrow filter (e.g. 'Salon.*Volume', 'Cuisine.*Light').
    Returns names only; use read_state for values."""
    if len(filter.strip()) < 3:
        return "ERROR: give a filter of at least 3 characters (statenames is costly)."
    return await _sh(host, f"{SCLI} statenames {q(filter)} | head -n {int(limit)}", timeout=60)


async def _read_states(host: str | None, names: list[str]) -> dict[str, str]:
    """Read states; empty values are kept (a sentinel stops the trailing
    empty lines from being trimmed)."""
    h = get_host(host)
    res = await run(h, f"{SCLI} readstate " + " ".join(q(n) for n in names) + "; echo __END__")
    lines = [l for l in res.stdout.split("\n") if not l.startswith("Block_release")]
    if "__END__" not in lines:
        raise HostError(f"readstate failed: {res.text()}")
    values = lines[: lines.index("__END__")]
    if len(values) != len(names):
        raise HostError(f"readstate returned {len(values)} values for {len(names)} names: {values!r}")
    return dict(zip(names, values))


@mcp.tool(annotations=READ)
async def read_state(names: list[str], host: str | None = None) -> str:
    """Read the current value of up to 100 states. Returns JSON {name: value}
    (an unknown state reads as an empty string)."""
    if not names or len(names) > 100:
        return "ERROR: give 1 to 100 state names."
    try:
        return json.dumps(await _read_states(host, names), ensure_ascii=False, indent=1)
    except HostError as e:
        return f"ERROR: {e}"


@mcp.tool(annotations=WRITE)
async def write_state(states: dict[str, str], host: str | None = None) -> str:
    """Write state values (up to 100 name/value pairs). Changes the live system:
    read the current value first and tell the user what will change."""
    if not states or len(states) > 100:
        return "ERROR: give 1 to 100 states."
    args = " ".join(f"{q(k)} {q(v)}" for k, v in states.items())
    return await _sh(host, f"{SCLI} writestate {args}")


@mcp.tool(annotations=WRITE)
async def service_request(
    service: str,
    request: str,
    arguments: dict[str, str] | None = None,
    host: str | None = None,
) -> str:
    """Send a service request, i.e. a command to a device, e.g.
    service="Salon-TV-Television-1-SVC_AV_TV", request="PowerOn", or
    request="SetVolume", arguments={"VolumeValue": "30"}.
    `service` is a line from list_services. Changes the live system."""
    args = " ".join(f"{q(k)} {q(v)}" for k, v in (arguments or {}).items())
    return await _sh(host, f"{SCLI} servicerequestcommand {q(service + '-' + request)} {args}")


def _arg_names(raw) -> list[str]:
    """The API gives [""] for none, ["VolumeValue"], or ["SceneName,User"]."""
    out: list[str] = []
    for a in raw or []:
        out += [x.strip() for x in str(a).split(",") if x.strip()]
    return out


@mcp.tool(annotations=READ)
async def list_commands(
    service: str,
    filter: str | None = None,
    arguments: bool = True,
    host: str | None = None,
) -> str:
    """List the requests a service accepts, with their argument names, from the
    host's OpenAPI. Use it before service_request: the host accepts any name
    without error, so a wrong one silently does nothing.
    `service` is a line from list_services; `filter` keeps commands whose name
    contains it (case ignored). Returns JSON {command: [argument, ...]}."""
    try:
        h = get_host(host)
        cmds = await api.service_commands(h, service)
        if not cmds:
            return f"ERROR: no commands for {service!r} (check the name with list_services)."
        if filter:
            cmds = [c for c in cmds if api.norm(filter) in api.norm(c)]
        cmds = sorted(cmds, key=str.casefold)
        if not arguments or not cmds:
            return json.dumps(cmds, ensure_ascii=False)
        paths = [api.path("config", "services", service, "commands", c, "arguments") for c in cmds]
        raws = []
        for i in range(0, len(paths), 40):
            raws += await api.get_many(h, paths[i : i + 40])
        return json.dumps(
            {c: _arg_names(r) for c, r in zip(cmds, raws)}, ensure_ascii=False, indent=1
        )
    except HostError as e:
        return f"ERROR: {e}"


# --------------------------------------------------------------------- lights / thermostats (OpenAPI)


async def _poll(host: str | None, names: list[str], done, seconds: float = 6, step: float = 1.5):
    """Read `names` until done(values) is true or `seconds` have passed."""
    t = 0.0
    while True:
        await asyncio.sleep(step)
        t += step
        values = await _read_states(host, names)
        if done(values) or t >= seconds:
            return values, done(values)


def _num(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _is_on(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "on", "yes")


def _zone_match(zones: list[str], zone: str | None) -> list[str]:
    if not zone:
        return zones
    return [z for z in zones if api.norm(z) == api.norm(zone)]


_LIGHT_KINDS = {"DimmerSet": "dimmer", "SwitchOn": "switch", "GroupSwitchOn": "group_switch",
                "LowVoltageDimmerSet": "color_temp"}


async def _lights(host: str | None, zone: str | None) -> list[dict]:
    h = get_host(host)
    zones = _zone_match(list(await api.get(h, "/config/lighting/zones") or []), zone)
    loads = await api.get_many(h, [api.path("config", "lighting", "zones", z, "loads") for z in zones])
    pairs = [(z, l) for z, ls in zip(zones, loads) for l in (ls or [])]
    infos = await api.get_many(h, [api.path("config", "lighting", "zones", z, "loads", l, "info") for z, l in pairs])
    out = []
    for (z, l), i in zip(pairs, infos):
        i = i or {}
        if i.get("lightEnabled", "YES") != "YES":
            continue
        kind = "color_temp" if i.get("lightEntity") == "Color Temp" else _LIGHT_KINDS.get(i.get("lightCommand", ""), "other")
        out.append({
            "zone": z, "name": l, "kind": kind, "entity": i.get("lightAddr1", ""),
            "state": i.get("state1", ""), "command": i.get("lightCommand", ""),
            "addresses": {f"Address{n}": i.get(f"lightAddr{n}", "") for n in range(1, 7) if i.get(f"lightAddr{n}")},
            "service": f"{z}-{i.get('lightControl', '')}-{i.get('lightLogicName', '')}-1-{i.get('lightSvc', 'SVC_ENV_LIGHTING')}",
        })
    return out


@mcp.tool(annotations=READ)
async def list_lights(zone: str | None = None, host: str | None = None) -> str:
    """List the lights of a room (or of the whole house), from the host's
    Savant OpenAPI, with their current level. kind: dimmer (level 0-100),
    switch / group_switch (on/off), color_temp (colour temperature 0-100,
    warm to cold). Use the names with set_light. Returns JSON."""
    try:
        lights = await _lights(host, zone)
        states = await _read_states(host, [l["state"] for l in lights if l["state"]]) if lights else {}
    except HostError as e:
        return f"ERROR: {e}"
    if not lights:
        return f"No light found for zone '{zone}'."
    out = []
    for l in lights:
        d = {k: l[k] for k in ("zone", "name", "kind", "entity")}
        v = states.get(l["state"], "")
        if l["kind"] == "dimmer":
            d["level"] = _num(v)
        elif l["kind"] in ("switch", "group_switch"):
            d["on"] = _is_on(v)
        else:
            d["value"] = v
        out.append(d)
    return json.dumps(out, ensure_ascii=False, indent=1)


@mcp.tool(annotations=WRITE)
async def set_light(
    zone: str,
    name: str,
    level: int | None = None,
    on: bool | None = None,
    color_temp: int | None = None,
    host: str | None = None,
) -> str:
    """Set a light found by room and name (as list_lights shows them, case and
    accents ignored), then read its state back to check it was applied.
    level: 0-100 for a dimmer (0 = off). on: true/false (a dimmer goes to 100 / 0).
    color_temp: 0-100, warm (0) to cold (100), for lights that support it.
    Give level or on, and/or color_temp."""
    if level is None and on is None and color_temp is None:
        return "ERROR: give level, on or color_temp."
    try:
        h = get_host(host)
        in_zone = await _lights(host, zone)
    except HostError as e:
        return f"ERROR: {e}"
    if not in_zone:
        return f"ERROR: no light in zone '{zone}'."
    listing = "; ".join(f"{l['name']} ({l['kind']})" for l in in_zone)
    report = []
    try:
        if level is not None or on is not None:
            cands = api.match([l for l in in_zone if l["kind"] != "color_temp"], name, ("name", "entity"))
            if len(cands) != 1:
                return f"ERROR: {'no' if not cands else 'several'} light(s) named '{name}' in {zone}. Lights there: {listing}"
            l = cands[0]
            base = api.path("control", "lighting", l["zone"], "loads", l["name"])
            if l["kind"] == "dimmer":
                target = max(0, min(100, int(level if level is not None else (100 if on else 0))))
                await api.put(h, f"{base}/level/{target}")
                values, ok = await _poll(host, [l["state"]],
                                         lambda v: (n := _num(v[l["state"]])) is not None and abs(n - target) <= 2)
                report.append(f"{l['zone']} / {l['name']}: level {target} -> read back {values[l['state']] or '?'} "
                              f"({'applied' if ok else 'NOT confirmed'})")
            else:
                want = on if on is not None else (level or 0) > 0
                await api.put(h, f"{base}/command", {"command": "On" if want else "Off"})
                values, ok = await _poll(host, [l["state"]], lambda v: _is_on(v[l["state"]]) == want)
                report.append(f"{l['zone']} / {l['name']}: {'On' if want else 'Off'} -> read back "
                              f"{values[l['state']] or '?'} ({'applied' if ok else 'NOT confirmed'})")

        if color_temp is not None:
            target = max(0, min(100, int(color_temp)))
            cands = api.match([l for l in in_zone if l["kind"] == "color_temp"], name)
            if not cands:  # no dedicated slider: the dimmer itself, if its service has LowVoltageDimmerSet
                cands = api.match([l for l in in_zone if l["kind"] == "dimmer"], name, ("name", "entity"))
            if len(cands) != 1:
                report.append(f"ERROR: no single colour-temperature control for '{name}' in {zone}. Lights there: {listing}")
                return "\n".join(report)
            l = cands[0]
            if "LowVoltageDimmerSet" not in await api.service_commands(h, l["service"]):
                report.append(f"ERROR: {l['name']} has no colour-temperature command (service {l['service']}).")
                return "\n".join(report)
            state = l["state"] if l["kind"] == "color_temp" else l["state"].replace("DimmerLevel_", "Color_Temp_Kelvin_")
            # OpenAPI colorandlevel is broken (see api.py): send the service request directly
            args = " ".join(f"{q(k)} {q(v)}" for k, v in dict(l["addresses"], DimmerLevel=str(target)).items())
            await _sh(host, f"{SCLI} servicerequestcommand {q(l['service'] + '-LowVoltageDimmerSet')} {args}")
            values, _ = await _poll(host, [state], lambda v: False, seconds=3)
            report.append(f"{l['zone']} / {l['name']}: colour temperature {target}/100 sent -> device reports "
                          f"{values[state] or '?'} (its own scale, may differ from 0-100)")
    except HostError as e:
        report.append(f"ERROR: {e}")
    return "\n".join(report)


_MODES = {
    "heat": "Heat", "chauffage": "Heat", "chaud": "Heat",
    "cool": "Cool", "froid": "Cool", "clim": "Cool", "climatisation": "Cool",
    "auto": "Auto",
    "off": "Off", "arret": "Off", "eteint": "Off", "stop": "Off",
}
_TH_STATES = ("ThermostatCurrentTemperature", "ThermostatCurrentSetPoint", "ThermostatCurrentHeatPoint",
              "ThermostatCurrentCoolPoint", "IsCurrentHVACModeHeat", "IsCurrentHVACModeCool",
              "IsCurrentHVACModeAuto", "IsCurrentHVACModeOff",
              # 12.1 (fan speed, humidity): empty when the profile does not publish them
              "ThermostatCurrentFanSpeed", "ThermostatCurrentHumidity", "ThermostatCurrentHumiditySetPoint")
_FAN = {
    "auto": "Auto", "low": "Low", "bas": "Low", "faible": "Low", "lent": "Low", "min": "Low",
    "midlow": "MidLow", "moyen bas": "MidLow", "mid": "Mid", "medium": "Mid", "moyen": "Mid",
    "midhigh": "MidHigh", "moyen haut": "MidHigh", "high": "High", "haut": "High", "fort": "High",
    "max": "High", "rapide": "High",
}


async def _thermostats(host: str | None, zone: str | None) -> list[dict]:
    h = get_host(host)
    zones = _zone_match(list(await api.get(h, "/config/hvac/zones") or []), zone)
    comps = await api.get_many(h, [api.path("config", "hvac", "zones", z, "components") for z in zones])
    pairs = [(z, c) for z, cs in zip(zones, comps) for c in (cs or [])]
    infos = await api.get_many(h, [api.path("config", "hvac", "zones", z, "components", c, "info") for z, c in pairs])
    out = []
    for (z, c), i in zip(pairs, infos):
        i = i or {}
        if i.get("Enabled", "YES") != "YES" or not i.get("Address1"):
            continue
        prefix = f"{i.get('Component', c)}.{i.get('LogicalComponent', '')}."
        modes = [m for m in ("Heat", "Cool", "Auto") if i.get(f"{m}ControlSupported")] + ["Off"]
        out.append({"zone": z, "name": c, "logical": i.get("LogicalComponent", ""), "address": i["Address1"],
                    "modes": modes, "states": {n: f"{prefix}{n}_{i['Address1']}" for n in _TH_STATES}})
    return out


def _th_summary(t: dict, v: dict) -> dict:
    g = lambda n: v.get(t["states"][n], "")
    mode = next((m for m in ("Heat", "Cool", "Auto", "Off") if _is_on(g(f"IsCurrentHVACMode{m}"))), None)
    sp = next((_num(g(n)) for n in ("ThermostatCurrentSetPoint", "ThermostatCurrentHeatPoint", "ThermostatCurrentCoolPoint")
               if _num(g(n)) is not None), None)
    out = {"zone": t["zone"], "name": t["name"], "temperature": _num(g("ThermostatCurrentTemperature")),
           "setpoint": sp, "mode": mode, "modes": t["modes"]}
    for k, n in (("fan_speed", "ThermostatCurrentFanSpeed"), ("humidity", "ThermostatCurrentHumidity"),
                 ("humidity_setpoint", "ThermostatCurrentHumiditySetPoint")):
        if g(n) != "":
            out[k] = _num(g(n)) if _num(g(n)) is not None else g(n)
    return out


@mcp.tool(annotations=READ)
async def list_thermostats(zone: str | None = None, host: str | None = None) -> str:
    """List the thermostats (HVAC) of a room or of the house, from the host's
    Savant OpenAPI: current temperature, setpoint, mode (Heat/Cool/Auto/Off)
    and supported modes, plus fan speed and humidity when the profile publishes
    them (Savant 12.1). JSON."""
    try:
        ths = await _thermostats(host, zone)
        v = await _read_states(host, [s for t in ths for s in t["states"].values()]) if ths else {}
    except HostError as e:
        return f"ERROR: {e}"
    if not ths:
        return f"No thermostat found for zone '{zone}'."
    return json.dumps([_th_summary(t, v) for t in ths], ensure_ascii=False, indent=1)


async def _hvac_service(host: str | None, t: dict) -> str | None:
    out = await _sh(host, f"{SCLI} servicesforzone {q(t['zone'])}")
    head = f"{t['zone']}-{t['name']}-{t['logical']}-"
    return next((l for l in out.splitlines() if l.startswith(head) and "HVAC" in l), None)


@mcp.tool(annotations=WRITE)
async def set_thermostat(
    zone: str,
    mode: str | None = None,
    setpoint: float | None = None,
    fan: str | None = None,
    humidity: float | None = None,
    name: str | None = None,
    host: str | None = None,
) -> str:
    """Set the thermostat of a room: mode (heat/cool/auto/off, French words
    accepted) and/or setpoint in °C. The setpoint is sent first, then the mode;
    both are read back, and the mode is sent a second time if it did not take.
    Savant 12.1 extras, only if the thermostat's profile has the requests:
    `fan` = auto/low/midlow/mid/midhigh/high (SetFanSpeed*), `humidity` = target
    relative humidity in % (SetHumiditySetPoint).
    `name` picks one thermostat when the room has several."""
    if mode is None and setpoint is None and fan is None and humidity is None:
        return "ERROR: give mode, setpoint, fan and/or humidity."
    try:
        h = get_host(host)
        ths = api.match(await _thermostats(host, zone), name)
        if len(ths) != 1:
            return f"ERROR: {'no' if not ths else 'several'} thermostat(s) for zone '{zone}'" + (
                f": {', '.join(t['name'] for t in ths)}" if ths else ".")
        t = ths[0]
        m = None
        if mode is not None:
            m = _MODES.get(api.norm(mode))
            if not m:
                return f"ERROR: unknown mode '{mode}'. Use heat, cool, auto or off."
            if m not in t["modes"]:
                return f"ERROR: {t['name']} does not support {m}; supported: {', '.join(t['modes'])}."
        svc = await _hvac_service(host, t)
        cmds = await api.service_commands(h, svc) if svc else []
        if not cmds:
            return f"ERROR: cannot list the commands of {t['name']}'s service ({svc})."

        fan_cmd = hum_cmd = hum_args = None
        if fan is not None:
            f = _FAN.get(api.norm(fan).replace("-", " ").replace("_", " ")) or _FAN.get(api.norm(fan).replace(" ", ""))
            if not f:
                return f"ERROR: unknown fan speed '{fan}'. Use auto, low, midlow, mid, midhigh or high."
            fan_cmd = f"SetFanSpeed{f}"
            if fan_cmd not in cmds:
                have = [c for c in cmds if c.startswith("SetFanSpeed")]
                return (f"ERROR: {svc} has no {fan_cmd}" + (f"; it has {', '.join(have)}." if have else
                        ": its profile has no fan-speed requests (Savant 12.1 feature)."))
        if humidity is not None:
            if "SetHumiditySetPoint" not in cmds:
                return f"ERROR: {svc} has no SetHumiditySetPoint: its profile has no humidity control."
            argn = _arg_names(await api.get(h, api.path("config", "services", svc, "commands",
                                                         "SetHumiditySetPoint", "arguments")))
            hum_cmd, hum_args = "SetHumiditySetPoint", {(argn[0] if argn else "HumiditySetPoint"): f"{humidity:g}"}

        mode_cmd = next((c for c in (f"SetHVACMode{m}", f"SetMode{m}") if c in cmds), None) if m else None
        if m and not mode_cmd:
            return f"ERROR: no mode command for {m} on {svc}. Commands: {', '.join(cmds)}"
        sp_cmd = sp_args = None
        if setpoint is not None:
            if "SetSingleSetPointTemperature" in cmds:
                sp_cmd, sp_args = "SetSingleSetPointTemperature", {"SetPointTemperature": f"{setpoint:g}"}
            elif m == "Cool" and "SetCoolPointTemperature" in cmds:
                sp_cmd, sp_args = "SetCoolPointTemperature", {"CoolPointTemperature": f"{setpoint:g}"}
            elif "SetHeatPointTemperature" in cmds:
                sp_cmd, sp_args = "SetHeatPointTemperature", {"HeatPointTemperature": f"{setpoint:g}"}
            else:
                return f"ERROR: no setpoint command on {svc}. Commands: {', '.join(cmds)}"

        base = api.path("control", "hvac", "zones", t["zone"], "components", t["name"])
        names = list(t["states"].values())

        def sp_ok(v):
            s = _th_summary(t, v)["setpoint"]
            return setpoint is None or (s is not None and abs(s - setpoint) < 0.3)

        def mode_ok(v):
            return m is None or _th_summary(t, v)["mode"] == m

        report = []
        for c, a in ((fan_cmd, None), (hum_cmd, hum_args)):
            if c:
                await _sh(host, f"{SCLI} servicerequestcommand {q(svc + '-' + c)} "
                          + " ".join(f"{q(k)} {q(v)}" for k, v in (a or {}).items()))
                report.append(f"sent {c}" + (f" {a}" if a else "")
                              + " (feedback: see fan_speed / humidity_setpoint in list_thermostats)")
        if not sp_cmd and not mode_cmd:
            v = await _read_states(host, names)
        if sp_cmd:
            await api.put(h, f"{base}/{sp_cmd}", sp_args)
        if mode_cmd:
            await api.put(h, f"{base}/{mode_cmd}")
        if sp_cmd or mode_cmd:
            v, _ = await _poll(host, names, lambda v: sp_ok(v) and mode_ok(v), seconds=8, step=2)
        if mode_cmd and not mode_ok(v):
            report.append(f"mode {m} not applied after 8 s, sent again")
            await api.put(h, f"{base}/{mode_cmd}")
            v, _ = await _poll(host, names, lambda v: sp_ok(v) and mode_ok(v), seconds=8, step=2)
    except HostError as e:
        return f"ERROR: {e}"
    s = _th_summary(t, v)
    report.insert(0, f"{t['zone']} / {t['name']}: temperature {s['temperature']}, setpoint {s['setpoint']}, mode {s['mode']}")
    if setpoint is not None:
        report.append(f"setpoint {setpoint:g} ({sp_cmd}): {'applied' if sp_ok(v) else 'NOT confirmed'}")
    if m:
        report.append(f"mode {m} ({mode_cmd}): {'applied' if mode_ok(v) else 'NOT confirmed'}")
    return "\n".join(report)


# --------------------------------------------------------------------- weather / energy / audio interrupt (12.1)

_WX_CUR = ("weatherType", "code", "temp", "feels_like", "high_temp", "low_temp", "humidity", "pressure",
           "dew_point", "uv_index", "visibility", "wind_speed", "wind_direction", "wind_gust", "cloud_cover",
           "sunrise", "sunset", "weekday")
_WX_HOUR = ("weatherType", "temperature", "feels_like", "humidity", "precipitation_probability", "wind_speed",
            "wind_gust", "cloud_cover", "part_of_day")
_WX_DAY = ("weekday", "weatherType", "high_temp", "low_temp", "precipitation_probability", "humidity",
           "wind_speed", "cloud_cover")
_WX_TEMP = ("temp", "temperature", "feels_like", "high_temp", "low_temp", "dew_point")
WX_HOURS, WX_DAYS = 8, 10  # what weatheragent-rs publishes (hour0-7, day0-9), seen on 12.1 beta


@mcp.tool(annotations=READ)
async def get_weather(hours: int = 8, days: int = 10, raw: bool = False, host: str | None = None) -> str:
    """Weather as the host sees it (Savant 12.1 weather service, states
    global.weather.* published by weatheragent-rs): city, current conditions,
    hourly forecast (up to 8 h: hour0 = now) and daily forecast (up to 10 days:
    day0 = today). Temperatures are given in °C (the agent publishes °F when it
    runs with -f; converted unless raw=true). Empty values mean the host has
    no weather data (no cloud access, or no location in Blueprint). JSON."""
    hours, days = max(0, min(int(hours), WX_HOURS)), max(0, min(int(days), WX_DAYS))
    names = ["global.weather.city_name", "global.TimeZone", "global.Sunrise", "global.Sunset"]
    names += [f"global.weather.current_{k}" for k in _WX_CUR]
    names += [f"global.weather.hour{n}_{k}" for n in range(hours) for k in _WX_HOUR]
    names += [f"global.weather.day{n}_{k}" for n in range(days) for k in _WX_DAY]
    try:
        v: dict[str, str] = {}
        for i in range(0, len(names), 100):
            v.update(await _read_states(host, names[i : i + 100]))
        args = await _sh(host, "ps -o args= -C weatheragent-rs || true")
    except HostError as e:
        return f"ERROR: {e}"
    fahrenheit = bool(re.search(r"(^|\s)(-f|--fahrenheit)(\s|$)", args))
    convert = fahrenheit and not raw

    def val(key: str, field: str):
        x = v.get(key, "")
        if x == "":
            return None
        n = _num(x)
        if n is None:
            return x
        if field in _WX_TEMP and convert:
            n = (n - 32) * 5 / 9
        n = round(n, 1)
        return int(n) if n == int(n) else n

    def block(prefix: str, fields) -> dict:
        return {k: val(f"global.weather.{prefix}{k}", k) for k in fields if val(f"global.weather.{prefix}{k}", k) is not None}

    out = {
        "city": v["global.weather.city_name"] or None,
        "unit": "°F" if fahrenheit and raw else "°C",
        "agent": "running" if args.strip() and not args.startswith("ERROR") else "not running",
        "timezone": v["global.TimeZone"], "sunrise": v["global.Sunrise"], "sunset": v["global.Sunset"],
        "current": block("current_", _WX_CUR),
        "hours": [dict(hour=n, **block(f"hour{n}_", _WX_HOUR)) for n in range(hours)],
        "days": [dict(day=n, **block(f"day{n}_", _WX_DAY)) for n in range(days)],
    }
    if not out["current"]:
        out["note"] = "no weather data on the host (weather service unreachable or not configured)"
    return json.dumps(out, ensure_ascii=False, indent=1)


async def _zone_services(host: str | None, kind: str) -> list[str]:
    """All services of the house whose type contains `kind` (one SSH round trip)."""
    out = await _sh(host, f"{SCLI} userzones | while IFS= read -r z; do {SCLI} servicesforzone \"$z\"; done | sort -u")
    return [l for l in out.splitlines() if kind in l.rsplit("-", 1)[-1]]


_EN_STATES = ("TotalPower", "Chan1Power", "Chan2Power", "Chan3Power", "Chan4Power",
              "TotalPowerEntity", "Chan1Entity", "Chan2Entity", "Chan3Entity", "Chan4Entity")


@mcp.tool(annotations=READ)
async def get_energy(host: str | None = None) -> str:
    """Energy monitors (SVC_ENV_ENERGYMONITOR): live power in W per monitor
    and channel (TotalPower, Chan1Power..Chan4Power, with the Home Assistant
    entity behind each when the hass_energy_monitor profile is used), plus the
    host's energy tree (circuits and groups) and current energy mode from the
    OpenAPI. A monitor appears once even if its service exists in every room. JSON."""
    try:
        svcs = await _zone_services(host, "ENERGYMONITOR")
        comps = sorted({(l.split("-")[1], l.split("-")[2]) for l in svcs if l.count("-") >= 4})
        names = [f"{c}.{lg}.{n}" for c, lg in comps for n in _EN_STATES]
        v = await _read_states(host, names) if names else {}
        h = get_host(host)
        try:
            tree, mode = await api.get_many(h, ["/config/energy/tree", "/config/energy/currentmode"], cache=False)
        except HostError:
            tree, mode = None, None
    except HostError as e:
        return f"ERROR: {e}"
    monitors = []
    for c, lg in comps:
        g = lambda n: v.get(f"{c}.{lg}.{n}", "")
        chans = {}
        for n in ("TotalPower", "Chan1Power", "Chan2Power", "Chan3Power", "Chan4Power"):
            ent = g(n.replace("Power", "") + "Entity") if n != "TotalPower" else g("TotalPowerEntity")
            if g(n) != "" or ent:
                chans[n] = {"watts": _num(g(n)), **({"entity": ent} if ent else {})}
        monitors.append({"component": c, "logical": lg, "channels": chans})
    circuits = []
    if isinstance(tree, dict):
        for k, i in tree.items():
            if isinstance(i, dict) and ".Circuit." in k:
                circuits.append({"label": i.get("Label"), "group": str(i.get("Parent ID", "")).split(".")[-1],
                                 "classification": i.get("Classification"), "production": i.get("ProductionType")})
    return json.dumps({"monitors": monitors, "circuits": circuits, "energy_mode": mode},
                      ensure_ascii=False, indent=1)


@mcp.tool(annotations=WRITE)
async def audio_interrupt(zone: str, host: str | None = None) -> str:
    """Play the Audio Interrupt Service (AIS) chime: sends AutoStartAIS to the
    Audio Interrupt Service of `zone`. Every AIS-enabled room powers on, the
    music is interrupted, the workflow's sound file plays (doorbell.wav unless
    AutoPlayAIS was customised in Blueprint), then the rooms return to their
    previous state. Exists only if Blueprint has an audio connection from the
    host to a switch serving the rooms. Makes sound in the house: ask first."""
    try:
        h = get_host(host)
        out = await _sh(host, f"{SCLI} servicesforzone {q(zone)}")
        cands = [l for l in out.splitlines() if l.strip()]
        ais = []
        for l in cands:
            if "INTERRUPT" in l.upper() or "AIS" in l.rsplit("-", 1)[-1].upper():
                ais.append(l)
        if not ais:  # fall back to the request name
            for l in cands:
                if "AutoStartAIS" in await api.service_commands(h, l):
                    ais.append(l)
                    break
    except HostError as e:
        return f"ERROR: {e}"
    if not ais:
        return (f"No Audio Interrupt Service in zone '{zone}'. Blueprint creates it only when the host's "
                "audio output is connected to an audio switch serving the room (then Generate Services).")
    svc = ais[0]
    res = await _sh(host, f"{SCLI} servicerequestcommand {q(svc + '-AutoStartAIS')}")
    return f"AutoStartAIS sent to {svc}. {res}".strip()


# --------------------------------------------------------------------- music favorites (OpenAPI)

_PLAYABLE = ("PlayRadio", "Play", "PlayNow", "PlayTrack", "PlayAlbum", "PlayPlaylist")


def _real_item(i: dict) -> bool:
    """Skip app shortcuts such as Settings (its uri has no 'service:' prefix)."""
    try:
        raw = i.get("MusicIdentifier", "")
        uri = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4))).get("uri", "")
    except (ValueError, TypeError):
        return True
    return ":" in uri


async def _favorites(host: str | None, zone: str) -> tuple[str, list[dict]]:
    """Favorites, then home-screen items, of the music server(s) of a zone.
    Returns (zone name as Savant spells it, items)."""
    h = get_host(host)
    zname = next((z for z in (await _sh(host, f"{SCLI} userzones")).splitlines() if api.norm(z) == api.norm(zone)), None)
    if not zname:
        raise HostError(f"unknown zone '{zone}'")
    servers = list(await api.get(h, api.path("config", "music", "zones", zname, "musicServers")) or [])
    items, seen = [], set()
    for srv in servers:
        fav, home = await api.get_many(h, [api.path("config", "music", "servers", srv, "browse", "favorites"),
                                           api.path("config", "music", "servers", srv, "browse", "root")], cache=False)
        for where, lst in (("favorites", fav), ("home", home)):
            for i in lst or []:
                if i.get("Type") not in _PLAYABLE or (srv, i.get("Title")) in seen or not _real_item(i):
                    continue
                seen.add((srv, i.get("Title")))
                items.append({"name": i.get("Title", ""), "subtitle": i.get("Subtitle", ""), "server": srv,
                              "source": where, "id": i.get("MusicIdentifier", "")})
    return zname, items


@mcp.tool(annotations=READ)
async def list_favorites(zone: str, host: str | None = None) -> str:
    """List the music favorites a room can play: the favorites of its Savant
    music server(s), then the playable items of their home screen. Use the
    names with play_favorite. Returns JSON."""
    try:
        zname, items = await _favorites(host, zone)
    except HostError as e:
        return f"ERROR: {e}"
    if not items:
        return f"No favorite found for {zname}."
    return json.dumps([{k: i[k] for k in ("name", "subtitle", "server", "source")} for i in items],
                      ensure_ascii=False, indent=1)


@mcp.tool(annotations=WRITE)
async def play_favorite(zone: str, name: str, volume: int | None = None, host: str | None = None) -> str:
    """Play a music favorite (as list_favorites shows it, case and accents
    ignored) in a room: turns the room on with that music server if needed,
    starts the item, optionally sets the volume (0-100), then reads back the
    active service and what is playing. Only favorites and home-screen items:
    if the name is not there, say the radio was not found (no search)."""
    try:
        h = get_host(host)
        zname, items = await _favorites(host, zone)
        cands = api.match(items, name)
        if len(cands) != 1:
            listing = "; ".join(i["name"] for i in items) or "none"
            return f"ERROR: {'no' if not cands else 'several'} favorite(s) named '{name}' in {zname}. Favorites there: {listing}"
        f = cands[0]
        services = (await _sh(host, f"{SCLI} servicesforzone {q(zname)}")).splitlines()
        svc = next((s for s in services if s.startswith(f"{zname}-{f['server']}-") and s.endswith("SVC_AV_SAVANTMUSIC")), None)
        report = []
        active = (await _read_states(host, [f"{zname}.ActiveService"]))[f"{zname}.ActiveService"]
        if svc and active != svc:
            await _sh(host, f"{SCLI} servicerequestcommand {q(svc + '-PowerOn')}")
            report.append(f"{zname} turned on with {f['server']} (was: {active or 'off'})")
        await api.put(h, api.path("control", "music", "zones", zname, "servers", f["server"], "node", "play", f["id"]))
        if volume is not None and svc:
            vol = max(0, min(100, int(volume)))
            await _sh(host, f"{SCLI} servicerequestcommand {q(svc + '-SetVolume')} VolumeValue {vol}")
        names = [f"{zname}.ActiveService", f"{zname}.CurrentVolume"]
        v, ok = await _poll(host, names, lambda v: v[names[0]] == svc and
                            (volume is None or _num(v[names[1]]) == max(0, min(100, int(volume)))), seconds=6, step=2)
        playing = await _now_playing(host, svc, zname, f["server"])
    except HostError as e:
        return f"ERROR: {e}"
    report.append(f"{zname}: '{f['name']}' sent to {f['server']}; active service {v[names[0]] or 'none'}, "
                  f"volume {v[names[1]] or '?'} ({'applied' if ok else 'NOT confirmed'})")
    if playing:
        report.append(f"now playing: {playing}")
    return "\n".join(report)


async def _now_playing(host: str | None, svc: str | None, zone: str, server: str) -> str:
    """Song / artist from the music server's states (<server>.<logical>.CurrentSongName).
    Custom streams often show 'Custom Stream URL' for a few seconds."""
    if not svc:
        return ""
    logical = svc[len(f"{zone}-{server}-"):].rsplit("-", 2)[0]
    names = [f"{server}.{logical}.CurrentSongName", f"{server}.{logical}.CurrentArtistName"]
    v = await _read_states(host, names)
    return " — ".join(x for x in (v[names[0]], v[names[1]]) if x)


# --------------------------------------------------------------------- scenes


INTERNAL_SCENE_OWNERS = {"AVAutomation"}


async def _scenes(host: str | None, internal: bool = False) -> list[dict]:
    """Scenes from the OpenAPI (/config/v2/scenes). Scenes owned by AVAutomation
    are made by the host itself (music room grouping): hidden unless asked."""
    raw = await api.get(get_host(host), "/config/v2/scenes", cache=False) or []
    out = []
    for sc in raw:
        if not internal and sc.get("ownerId") in INTERNAL_SCENE_OWNERS:
            continue
        rooms = sorted(((sc.get("definition") or {}).get("power") or {}).get("rooms") or {})
        d = sc.get("definition") or {}
        services = [
            {"type": x.get("serviceType"), "requests": x.get("requests")}
            for x in ((sc.get("sceneSummary") or {}).get("services") or [])
        ]
        does = {}
        media = []
        for comp, av in (d.get("av") or {}).items():
            item = ((av.get("media") or {}).get("Query arguments") or {}).get("item")
            try:
                title = json.loads(item).get("title") if item else None
            except (TypeError, ValueError):
                title = None
            media.append({"source": comp, "rooms": av.get("rooms"), "plays": title})
        if media:
            does["av"] = media
        if d.get("volume"):
            does["volume"] = d["volume"]
        light = {}
        for comp, li in (d.get("lighting") or {}).items():
            light.update(li.get("states") or {})
        if light:
            does["lighting"] = light
        for k in ("hvac", "shades", "security"):
            if d.get(k):
                does[k] = d[k]
        out.append(
            {
                "name": sc.get("name"),
                "alias": sc.get("alias") or None,
                "id": sc.get("id"),
                "user": sc.get("user") or sc.get("ownerId"),
                "rooms": rooms or sc.get("tags") or [],
                "services": services,
                "does": does,
                "on": sc.get("isSceneOn"),
                "scheduled": sc.get("isScheduled"),
                "internal": sc.get("ownerId") in INTERNAL_SCENE_OWNERS,
            }
        )
    return out


@mcp.tool(annotations=READ)
async def list_scenes(internal: bool = False, host: str | None = None) -> str:
    """List the Savant scenes: name, id, user, rooms, services, whether on.
    Scenes the host makes itself (owner AVAutomation, music grouping) are
    hidden unless internal=true; never activate those.
    Returns JSON."""
    try:
        sc = await _scenes(host, internal)
    except HostError as e:
        return f"ERROR: {e}"
    if not sc:
        return "No user scene on this host" + ("" if internal else " (internal=true lists the host's own).")
    return json.dumps(sc, ensure_ascii=False, indent=1)


@mcp.tool(annotations=WRITE)
async def activate_scene(name: str, host: str | None = None) -> str:
    """Activate a user scene by name (case and accents ignored; exact match
    first, then contains). Changes the live system: say which scene and
    what it does (rooms/services from list_scenes) before running it."""
    try:
        h = get_host(host)
        found = api.match(await _scenes(host), name, keys=("name", "alias"))
        if not found:
            return f"ERROR: no user scene matches {name!r} (see list_scenes)."
        if len(found) > 1:
            return "ERROR: several scenes match: " + ", ".join(s["name"] for s in found)
        sc = found[0]
        res = await run(h, f"{SCLI} activateScene {q(sc['name'])} {q(sc['id'])} {q(sc['user'])}")
        text = "\n".join(l for l in res.text().splitlines() if not l.startswith("Block_release")).strip()
        # isSceneOn stays false even when the scene applied: check the
        # devices themselves (list_lights, read_state) instead.
        return json.dumps(
            {"activated": sc["name"], "id": sc["id"], "does": sc.get("does"), "output": text or None},
            ensure_ascii=False,
        )
    except HostError as e:
        return f"ERROR: {e}"


# --------------------------------------------------------------------- logs / shell

LOGS = {
    "daemon": "/var/log/daemon.log",
    "auth": "/var/log/auth.log",
    "kern": "/var/log/kern.log",
}


@mcp.tool(annotations=READ)
async def read_log(
    source: str = "journal",
    grep: str | None = None,
    lines: int = 150,
    since: str | None = None,
    include_rotated: bool = False,
    host: str | None = None,
) -> str:
    """Read host logs. source: 'journal' (systemd journal, where the Savant
    daemons log: the main one; `since` like '-2h', '-1d', '2026-12-09 08:00'),
    'daemon' (syslog daemon.log, mostly avahi/system noise), 'auth', 'kern'. `grep` is a case-insensitive extended regex.
    include_rotated adds yesterday's file (daemon.log.1). Returns the last `lines` lines."""
    lines = max(1, min(int(lines), 1000))
    filt = f" | grep -aiE {q(grep)}" if grep else ""
    if source == "journal":
        s = f" --since {q(since)}" if since else ""
        script = f"journalctl --no-pager -o short-iso{s}{filt} | tail -n {lines} | cut -c1-800"
    elif source in LOGS:
        f = LOGS[source]
        files = f"{f}.1 {f}" if include_rotated else f
        script = f"cat {files} 2>/dev/null{filt} | tail -n {lines} | cut -c1-800"
    else:
        return f"ERROR: unknown source '{source}'. Use: daemon, auth, kern, journal."
    return await _sh(host, script, timeout=60)


@mcp.tool(annotations=DANGER)
async def run_shell(command: str, host: str | None = None, timeout: int = 30) -> str:
    """Run an arbitrary bash command on the host as user RPM, for troubleshooting
    beyond the other tools. Prefer read-only commands; never edit system files,
    restart services or reboot without the user's explicit agreement."""
    # A non-login SSH shell lacks /usr/local/bin and the Savant libs: add them so
    # `sclibridge` and the other Savant tools work by their bare name.
    env = ("export PATH=/usr/local/bin:/usr/local/sbin:$PATH "
           "LD_LIBRARY_PATH=/usr/local/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}; ")
    return await _sh(host, env + command, timeout=min(max(int(timeout), 1), 300))


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
