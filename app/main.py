"""FastAPI entry point: ``uvicorn app.main:app`` (or ``python -m app``)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from contextlib import asynccontextmanager
from datetime import time
import logging
from pathlib import Path
import secrets
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from thzprotocol import (
    BLOCKS,
    ENERGY,
    SerialTransport,
    TcpTransport,
    ThzClient,
    ThzConnectionError,
    ThzError,
    ThzProtocolError,
    ThzUnknownCommandError,
    ThzUnknownRegisterError,
    Transport,
)
from thzprotocol.programs import PROGRAM_SLOTS
from thzprotocol.simulator import SimulatedDevice, SimulatedTransport
from thzprotocol.writeparams import ALL_PARAMS

from .config import Settings

_LOGGER = logging.getLogger(__name__)
_STATIC = Path(__file__).parent / "static"

_basic = HTTPBasic(realm="lwz-thz-api")

# A register this unit's firmware does not have (newer models answer more).
_UNSUPPORTED = (ThzUnknownRegisterError, ThzUnknownCommandError)


class ParamValue(BaseModel):
    value: float | str


class ProgramValue(BaseModel):
    start: str | None = None  # "HH:MM", null = window disabled
    end: str | None = None


def _make_transport(settings: Settings) -> Transport:
    if settings.tcp:
        host, _, port = settings.tcp.rpartition(":")
        return TcpTransport(host, int(port))
    if settings.port:
        return SerialTransport(settings.port, settings.baud)
    raise ThzConnectionError("no device configured: set THZ_PORT or THZ_TCP")


def _fmt_time(value: time | None) -> str | None:
    return value.strftime("%H:%M") if value else None


def _parse_time(value: str | None) -> time | None:
    if value in (None, ""):
        return None
    try:
        return time.fromisoformat(value)
    except ValueError as err:
        raise HTTPException(422, f"invalid time {value!r}, expected HH:MM") from err


def create_app(
    settings: Settings | None = None,
    client_factory: Callable[[Settings], ThzClient] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()

    def default_factory(s: Settings) -> ThzClient:
        if s.mock:
            device = SimulatedDevice()  # shared, so state survives reconnects
            _LOGGER.warning("THZ_MOCK is set: using a simulated heat pump")
            return ThzClient(lambda: SimulatedTransport(device))
        return ThzClient(lambda: _make_transport(s))

    client = (client_factory or default_factory)(settings)

    async def poll_loop() -> None:
        while True:
            for key in BLOCKS:
                try:
                    app.state.cache[key] = await client.read_block(key)
                except ThzError as err:
                    _LOGGER.warning("poll %s failed: %s", key, err)
            await asyncio.sleep(settings.poll_interval)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = None
        if settings.poll_interval > 0:
            task = asyncio.create_task(poll_loop())
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.disconnect()

    app = FastAPI(title="LWZ / THZ API", version="1.0", lifespan=lifespan)
    app.state.cache = {}
    app.state.client = client

    @app.exception_handler(ThzConnectionError)
    async def _conn_err(_: Request, err: ThzConnectionError) -> JSONResponse:
        return JSONResponse({"detail": f"device unavailable: {err}"}, status_code=503)

    @app.exception_handler(ThzProtocolError)
    async def _proto_err(_: Request, err: ThzProtocolError) -> JSONResponse:
        return JSONResponse({"detail": f"device error: {err}"}, status_code=502)

    @app.exception_handler(ThzError)
    async def _thz_err(_: Request, err: ThzError) -> JSONResponse:
        return JSONResponse({"detail": str(err)}, status_code=502)

    def require_auth(
        credentials: Annotated[HTTPBasicCredentials, Depends(_basic)],
    ) -> str:
        ok_user = secrets.compare_digest(
            credentials.username.encode(), settings.username.encode()
        )
        ok_pass = secrets.compare_digest(
            credentials.password.encode(), settings.password.encode()
        )
        if not (ok_user and ok_pass):
            raise HTTPException(
                401,
                "invalid credentials",
                headers={"WWW-Authenticate": 'Basic realm="lwz-thz-api"'},
            )
        return credentials.username

    Auth = Depends(require_auth)

    # ---- metadata (open) ----

    @app.get("/api/meta", tags=["meta"])
    async def meta() -> dict[str, Any]:
        """Everything readable/writable, for building UIs."""
        return {
            "blocks": {
                key: {
                    "command": block.command,
                    "fields": [f.key for f in block.fields],
                }
                for key, block in BLOCKS.items()
            },
            "energy": {k: {"unit": m.unit} for k, m in ENERGY.items()},
            "params": {
                key: {
                    "type": p.type.value,
                    "min": p.min,
                    "max": p.max,
                    "step": p.step,
                    "writable": p.writable,
                }
                for key, p in ALL_PARAMS.items()
            },
            "programs": list(PROGRAM_SLOTS),
        }

    @app.get("/api/health", tags=["meta"])
    async def health() -> dict[str, Any]:
        return {"connected": client.is_connected, "polling": settings.poll_interval}

    # ---- getters (open) ----

    @app.get("/api/firmware", tags=["read"])
    async def firmware() -> dict[str, str]:
        return {"firmware": await client.get_firmware()}

    @app.get("/api/blocks", tags=["read"])
    async def get_blocks(cached: bool = False) -> dict[str, Any]:
        """Read all status blocks (``cached=true`` serves the poll cache)."""
        if cached:
            return app.state.cache
        return {key: await client.read_block(key) for key in BLOCKS}

    @app.get("/api/blocks/{key}", tags=["read"])
    async def get_block(key: str, cached: bool = False) -> dict[str, Any]:
        if key not in BLOCKS:
            raise HTTPException(404, f"unknown block {key!r}")
        if cached and key in app.state.cache:
            return app.state.cache[key]
        return await client.read_block(key)

    @app.get("/api/energy", tags=["read"])
    async def get_energies() -> dict[str, Any]:
        """All meters; a meter the unit does not know has ``value: null``."""
        result: dict[str, Any] = {}
        for key, m in ENERGY.items():
            try:
                value = await client.read_energy(key)
            except _UNSUPPORTED:
                value = None
            result[key] = {"value": value, "unit": m.unit}
        return result

    @app.get("/api/energy/{key}", tags=["read"])
    async def get_energy(key: str) -> dict[str, Any]:
        if key not in ENERGY:
            raise HTTPException(404, f"unknown meter {key!r}")
        return {"value": await client.read_energy(key), "unit": ENERGY[key].unit}

    @app.get("/api/params", tags=["read"])
    async def get_params() -> dict[str, Any]:
        """All parameters; one the unit does not know has the value ``null``."""
        result: dict[str, Any] = {}
        for key in ALL_PARAMS:
            try:
                result[key] = await client.read_param(key)
            except _UNSUPPORTED:
                result[key] = None
        return result

    @app.get("/api/params/{key}", tags=["read"])
    async def get_param(key: str) -> dict[str, Any]:
        if key not in ALL_PARAMS:
            raise HTTPException(404, f"unknown parameter {key!r}")
        return {"key": key, "value": await client.read_param(key)}

    @app.get("/api/programs", tags=["read"])
    async def get_programs() -> dict[str, Any]:
        result = {}
        for key in PROGRAM_SLOTS:
            start, end = await client.read_program(key)
            result[key] = {"start": _fmt_time(start), "end": _fmt_time(end)}
        return result

    @app.get("/api/programs/{key}", tags=["read"])
    async def get_program(key: str) -> dict[str, Any]:
        if key not in PROGRAM_SLOTS:
            raise HTTPException(404, f"unknown program {key!r}")
        start, end = await client.read_program(key)
        return {"start": _fmt_time(start), "end": _fmt_time(end)}

    @app.get("/api/raw/{command}", tags=["read"])
    async def raw(command: str) -> dict[str, str]:
        """Send a raw get command (hex, e.g. FB) and return the payload hex."""
        try:
            payload = await client.request(command)
        except ValueError as err:
            raise HTTPException(422, "command must be hex") from err
        return {"command": command.upper(), "payload": payload.hex(" ")}

    # ---- setters (basic auth) ----

    @app.put("/api/params/{key}", tags=["write"], dependencies=[Auth])
    async def set_param(key: str, body: ParamValue) -> dict[str, Any]:
        """Write a parameter; returns the value read back from the device."""
        if key not in ALL_PARAMS:
            raise HTTPException(404, f"unknown parameter {key!r}")
        try:
            readback = await client.write_param(key, body.value)
        except ValueError as err:
            raise HTTPException(422, str(err)) from err
        return {"key": key, "value": readback}

    @app.put("/api/programs/{key}", tags=["write"], dependencies=[Auth])
    async def set_program(key: str, body: ProgramValue) -> dict[str, Any]:
        if key not in PROGRAM_SLOTS:
            raise HTTPException(404, f"unknown program {key!r}")
        start, end = await client.write_program(
            key, _parse_time(body.start), _parse_time(body.end)
        )
        return {"start": _fmt_time(start), "end": _fmt_time(end)}

    @app.get("/api/auth/check", tags=["write"], dependencies=[Auth])
    async def auth_check() -> dict[str, bool]:
        """Lets the UI validate credentials without touching the device."""
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(_STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=_STATIC), name="static")
    return app


app = create_app()
