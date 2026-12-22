"""The simulated device answers the real protocol for everything the API reads."""

from __future__ import annotations

from datetime import time

import pytest

from thzprotocol import BLOCKS, ENERGY, ThzClient
from thzprotocol.simulator import SimulatedDevice, SimulatedTransport
from thzprotocol.writeparams import ALL_PARAMS


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr("thzprotocol.client.INTER_REQUEST_GAP", 0)
    monkeypatch.setattr("thzprotocol.client.SET_READBACK_DELAY", 0)


@pytest.fixture
def client():
    device = SimulatedDevice()
    return ThzClient(lambda: SimulatedTransport(device))


async def test_all_blocks_energy_and_params_readable(client):
    for key in BLOCKS:
        assert await client.read_block(key)
    for key in ENERGY:
        assert await client.read_energy(key) >= 0
    for key in ALL_PARAMS:
        await client.read_param(key)
    assert await client.get_firmware() == "5.09"


async def test_block_values_round_trip(client):
    glob = await client.read_block("sGlobal")
    assert glob["collector_temp"] is None  # -60 °C marker = sensor not connected
    assert glob["low_pressure_sensor"] is True
    assert glob["pressure_low"] == 11.98
    fault = await client.read_block("sLast10errors")
    assert fault["fault0_code"] == "F04_LowPressureGuardFault"
    assert fault["fault0_time"] == "13:37"


async def test_param_write_is_verified_and_kept(client):
    assert await client.write_param("p04_dhw_temp_day", 50.5) == 50.5
    assert await client.write_param("op_mode", "standby") == "standby"
    assert (await client.read_block("sDHW"))["dhw_set_temp"] == 50.5


async def test_program_write(client):
    assert await client.read_program("hc1_1") == (time(6, 0), time(22, 0))
    await client.write_program("dhw_2", time(7, 30), time(8, 45))
    assert await client.read_program("dhw_2") == (time(7, 30), time(8, 45))


async def test_clock_write_moves_device_clock(client):
    before = (await client.read_block("sTimedate"))["hour"]
    new_hour = (before + 3) % 24
    await client.write_param("clock_hour", new_hour)
    assert (await client.read_block("sTimedate"))["hour"] == new_hour
