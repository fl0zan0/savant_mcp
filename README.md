# savant_mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude Code, Claude Desktop, or any MCP
client) **troubleshoot and control a Savant home-automation host in natural language**: "why is the kitchen music
not playing?", "set the living room to 21 °C", "dim the stairs to 30 %", "what's the weather on the host?".

It reaches the host over SSH and uses what the host itself provides: `sclibridge`, journald, the status files, and the
local Savant OpenAPI (`openapi-go`).

> **Unofficial.** This project is not affiliated with, endorsed by, or supported by Savant Systems, Inc. "Savant" is
> their trademark. It drives a live home system: you use it at your own risk. Read before you write, and keep the
> assistant asking before it changes anything.

## Requirements

- A Savant host running Savant Embedded Linux (Smart Host / Pro Host family), da Vinci 11 or 12. Tested on a
  da Vinci 12.0 host and on 12.1 Beta (SEL 24.04).
- SSH access to the host with the `RPM` account and **a key** (the server never uses passwords).
- Python 3.11+ and [uv](https://docs.astral.sh/uv/) on the machine that runs the MCP client.

### Install your SSH key on the host

```sh
ssh-keygen -t ed25519 -f ~/.ssh/savant_mcp -C savant_mcp
```

Then add `~/.ssh/savant_mcp.pub` to `/home/RPM/.ssh/authorized_keys` on the host **on a new line**. The file starts with a
JSON line managed by Savant (`{"public":"ssh-rsa …`) that has no final newline: appending without one breaks both
entries. Keep a backup of the file before editing it. Check with:

```sh
ssh -i ~/.ssh/savant_mcp RPM@<host> uptime
```

## Install

Directly from GitHub:

```sh
claude mcp add savant -- uvx --from git+https://github.com/fl0zan0/savant_mcp savant-mcp
```

Or from a checkout:

```sh
git clone https://github.com/fl0zan0/savant_mcp && cd savant_mcp
uv sync
claude mcp add savant -- uv --directory "$PWD" run savant-mcp
```

For other MCP clients, the command is `savant-mcp` (stdio transport).

### Hosts

Copy `hosts.example.toml` to `hosts.toml` and fill in your host(s). The file is looked up in this order:
`$SAVANT_MCP_HOSTS`, `./hosts.toml`, the checkout's `hosts.toml`, then `~/.config/savant-mcp/hosts.toml`.
The first host is the default; every tool takes an optional `host` (name or IP).

```toml
[hosts.home]
address = "192.0.2.10"
user = "RPM"
key = "~/.ssh/savant_mcp"
```

## Tools

| Area | Tools |
|---|---|
| Health and logs | `list_hosts`, `host_status`, `read_log` |
| Discovery and states | `list_zones`, `list_services`, `list_commands`, `find_states`, `read_state` |
| Lighting | `list_lights`, `set_light` (by room and name: level, on/off, colour temperature; read back) |
| Climate | `list_thermostats`, `set_thermostat` (setpoint, mode, and on 12.1 fan speed and humidity; read back) |
| Music | `list_favorites`, `play_favorite` (from the room's favourites or home screen only, no search) |
| Scenes | `list_scenes`, `activate_scene` |
| Savant 12.1 | `get_weather` (host weather service, in °C), `get_energy` (energy monitors, W per channel), `audio_interrupt` (AIS chime) |
| Low level | `write_state`, `service_request`, `run_shell` |

- Start any troubleshooting with `host_status`: uptime, disk, memory, Savant daemons, errors and crashes.
- `list_commands` gives a service's valid requests and their arguments. Use it before `service_request`: the host
  accepts any request name without an error, so a typo silently does nothing.
- `find_states` runs `sclibridge statenames`, which is costly for the host: always give a narrow filter.
- `run_shell` is marked destructive: arbitrary commands as `RPM`. `sclibridge` is on its `PATH`.

Tools that change the house are annotated as write tools, so the MCP client can ask for confirmation.

### Status

- Read tools, lights, thermostats (setpoint and mode), favourites and scenes: tested on a real host.
- Not yet tested on a real host: `write_state`, `service_request`, `audio_interrupt` (needs an Audio Interrupt
  Service, i.e. the host's audio output wired in Blueprint), and the 12.1 fan speed / humidity of `set_thermostat`
  (needs a thermostat profile with `SetFanSpeed*` / `SetHumiditySetPoint`).

## How it works

- Each call sends a bash script on stdin to `ssh … bash -s`, so the host's login shell never re-parses it. The SSH
  connection is shared (ControlMaster, kept 120 s).
- Lights, thermostats, favourites, scenes and command lists use the host's local OpenAPI (`http://127.0.0.1:3062`,
  called with `curl` inside the SSH session), several requests per round trip, cached for 5 minutes.
- Everything else uses `sclibridge` (`readstate`, `writestate`, `servicerequestcommand`, `activateScene`…) and
  `journalctl`.

## License

MIT, see [LICENSE](LICENSE).
