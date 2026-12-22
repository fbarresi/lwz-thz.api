# Stiebel Eltron LWZ / Tecalor THZ — FastAPI service

[![CI](https://github.com/fbarresi/lwz-thz.api/actions/workflows/ci.yml/badge.svg)](https://github.com/fbarresi/lwz-thz.api/actions/workflows/ci.yml)
[![Docker](https://github.com/fbarresi/lwz-thz.api/actions/workflows/docker.yml/badge.svg)](https://github.com/fbarresi/lwz-thz.api/actions/workflows/docker.yml)
[![Docker Hub](https://img.shields.io/docker/pulls/fbarresi/lwz-thz-api?logo=docker)](https://hub.docker.com/r/fbarresi/lwz-thz-api)

REST API and single-page web UI for **Stiebel Eltron LWZ** and **Tecalor THZ**
heat pumps connected via their **serial service interface** (USB, 115200 baud,
or a ser2net TCP endpoint). Forked from
[mochlast/lwz-thz](https://github.com/mochlast/lwz-thz) (a Home Assistant
integration); the protocol library (`thzprotocol/`) is kept, the Home Assistant
parts are gone.

Protocol knowledge is derived from the FHEM module 00_THZ.pm (GPL-2.0,
immi / Robert Penz et al.).

## Run

```bash
uv sync                     # installs dependencies from pyproject.toml (the project is run from the checkout, not installed)
# without uv: pip install fastapi uvicorn pyserial pyserial-asyncio-fast
export THZ_PORT=/dev/ttyUSB1          # or THZ_TCP=192.168.1.10:2000
export THZ_USERNAME=admin THZ_PASSWORD=change-me
uvicorn app.main:app --host 0.0.0.0 --port 8000     # or: python -m app
```

Open `http://localhost:8000/` for the UI, `/docs` for the OpenAPI docs.

### Try it without a heat pump

Set `THZ_MOCK=1` instead of `THZ_PORT` / `THZ_TCP` to run against a built-in
simulated device (`thzprotocol/simulator.py`):

```bash
THZ_MOCK=1 uvicorn app.main:app --port 8000          # PowerShell: $env:THZ_MOCK=1
```

The simulator speaks the real serial protocol (handshake, framing, checksums),
so the whole stack runs unchanged. Status blocks drift over time (the
compressor cycles every two minutes), and written parameters, weekly programs
and the device clock keep their new values until the server stops. Writes still
require the Basic-auth credentials.

| Variable | Default | Meaning |
|---|---|---|
| `THZ_PORT` | – | serial device (`/dev/ttyUSB1`, `COM3`) |
| `THZ_MOCK` | off | `1` = use the built-in simulated heat pump (no hardware) |
| `THZ_TCP` | – | `host:port` of a ser2net endpoint (alternative to `THZ_PORT`) |
| `THZ_BAUD` | `115200` | serial baudrate |
| `THZ_USERNAME` / `THZ_PASSWORD` | `admin` / `admin` | HTTP Basic credentials for write endpoints — **change them** |
| `THZ_POLL_INTERVAL` | `0` (off) | seconds between background refreshes of all status blocks into a cache served by `?cached=true` |

The device is only contacted on request; telegrams are serialized with the
protocol's required gaps, so a full refresh takes a while.

## Docker

```bash
docker run -d -p 8000:8000 --device /dev/ttyUSB0 \
  -e THZ_PORT=/dev/ttyUSB0 -e THZ_USERNAME=admin -e THZ_PASSWORD=change-me \
  fbarresi/lwz-thz-api:latest
```

Or `docker compose up -d` (see `docker-compose.yml`). 
With a ser2net endpoint use `-e THZ_TCP=host:port` and no `--device`.

## API

Reads are open; writes need HTTP Basic auth.

| Method | Path | Auth | CLI equivalent |
|---|---|---|---|
| GET | `/api/meta` | – | lists blocks, meters, params (type/min/max/step), programs |
| GET | `/api/health` | – | |
| GET | `/api/firmware` | – | `get sFirmware` |
| GET | `/api/blocks`, `/api/blocks/{block}` | – | `get all` / `get <block>` |
| GET | `/api/energy`, `/api/energy/{meter}` | – | `energy` |
| GET | `/api/params`, `/api/params/{param}` | – | `params` |
| GET | `/api/programs`, `/api/programs/{slot}` | – | weekly time windows (Mo–Su) |
| GET | `/api/raw/{hexcommand}` | – | `raw` |
| PUT | `/api/params/{param}` body `{"value": 21.5}` | **Basic** | `set` (verified by read-back) |
| PUT | `/api/programs/{slot}` body `{"start":"06:00","end":"22:00"}` | **Basic** | |

`op_mode` takes a mode name (`automatic`, `day`, `setback`, `standby`, `dhw`,
`manual`, `emergency`). Out-of-range values return 422; device unavailable 503;
device/protocol errors 502.

`/api/params` and `/api/energy` list every register, including cooling
parameters and read-only status/setup values (`writable: false` in
`/api/meta`; writing them returns 422). A register the unit does not have reads
as `null`, and an unconnected sensor (-60 °C) reads as `null` in blocks. Reads
are retried once on timeout/checksum errors; writes never are.

```bash
curl localhost:8000/api/blocks/sGlobal
curl -u admin:change-me -X PUT -H 'content-type: application/json' \
     -d '{"value": 48}' localhost:8000/api/params/p04_dhw_temp_day
```

## Web UI

`/` shows status blocks, energy meters, parameters and programs. Everything
can be viewed without login; pressing **Set** prompts for the Basic credentials
(kept in the browser session only).

## CLI

The original standalone CLI still works without the web service:

```bash
python thz_cli.py ports
python thz_cli.py --port /dev/ttyUSB1 get all
python thz_cli.py --tcp 192.168.1.10:2000 set p04_dhw_temp_day 48
```

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pytest -q
```

Use HTTPS (e.g. a reverse proxy) when exposing the service: Basic auth sends
credentials in clear text.

## Credits & License

GPL-2.0-only. See `LICENSE`.
