"""API tests against a stub client (no hardware)."""

from __future__ import annotations

from datetime import time

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

AUTH = ("user", "secret")


class StubClient:
    is_connected = True

    def __init__(self) -> None:
        self.params = {"p04_dhw_temp_day": 45.0}
        self.written: list[tuple[str, object]] = []

    async def disconnect(self) -> None:
        pass

    async def read_block(self, key):
        return {"outside_temp": 3.5, "compressor": True}

    async def read_energy(self, key):
        return 1234

    async def read_param(self, key):
        return self.params.get(key, 0)

    async def write_param(self, key, value):
        if float(value) > 65:
            raise ValueError("out of range")
        self.written.append((key, value))
        return value

    async def read_program(self, key):
        return time(6, 0), time(22, 15)

    async def write_program(self, key, start, end):
        return start, end

    async def get_firmware(self):
        return "5.39"


def make() -> tuple[TestClient, StubClient]:
    stub = StubClient()
    settings = Settings(None, None, 115200, *AUTH, 0)
    return TestClient(create_app(settings, lambda _: stub)), stub


def test_reads_are_open():
    client, _ = make()
    assert client.get("/").status_code == 200
    assert client.get("/api/blocks/sGlobal").json()["compressor"] is True
    assert client.get("/api/energy/heat_hc_total").json() == {
        "value": 1234,
        "unit": "kWh",
    }
    assert client.get("/api/params/p04_dhw_temp_day").json()["value"] == 45.0
    assert client.get("/api/programs/dhw_1").json() == {
        "start": "06:00",
        "end": "22:15",
    }
    assert "blocks" in client.get("/api/meta").json()


def test_unsupported_registers_read_as_null():
    from thzprotocol import ThzUnknownRegisterError

    client, stub = make()

    async def read_param(key):
        if key == "heating_rel_power":
            raise ThzUnknownRegisterError("unknown")
        return 1

    stub.read_param = read_param
    params = client.get("/api/params").json()
    assert params["heating_rel_power"] is None
    assert params["p04_dhw_temp_day"] == 1
    assert (
        client.get("/api/meta").json()["params"]["heating_rel_power"]["writable"]
        is False
    )


def test_unknown_keys_404():
    client, _ = make()
    assert client.get("/api/blocks/nope").status_code == 404
    assert client.get("/api/params/nope").status_code == 404


def test_writes_require_basic_auth():
    client, stub = make()
    body = {"value": 50}
    assert client.put("/api/params/p04_dhw_temp_day", json=body).status_code == 401
    bad = client.put("/api/params/p04_dhw_temp_day", json=body, auth=("user", "x"))
    assert bad.status_code == 401
    assert not stub.written
    ok = client.put("/api/params/p04_dhw_temp_day", json=body, auth=AUTH)
    assert ok.status_code == 200
    assert stub.written == [("p04_dhw_temp_day", 50)]


def test_write_validation_and_programs():
    client, _ = make()
    r = client.put("/api/params/p04_dhw_temp_day", json={"value": 99}, auth=AUTH)
    assert r.status_code == 422
    r = client.put(
        "/api/programs/dhw_1", json={"start": "05:30", "end": None}, auth=AUTH
    )
    assert r.json() == {"start": "05:30", "end": None}
    r = client.put("/api/programs/dhw_1", json={"start": "xx"}, auth=AUTH)
    assert r.status_code == 422
    assert client.put("/api/programs/dhw_1", json={}).status_code == 401
