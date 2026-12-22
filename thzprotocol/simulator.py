"""A simulated heat pump for running the service without hardware.

``SimulatedTransport`` plugs in where ``SerialTransport`` / ``TcpTransport``
would, and answers the real wire protocol (STX/DLE handshake, framing,
checksums, byte stuffing), so the whole stack above it — client, register
parsing, API, web UI — runs unchanged. Enable it with ``THZ_MOCK=1``.

The device state lives in a ``SimulatedDevice`` that outlives reconnects:
writable parameters, weekly programs and the clock keep what was written,
status blocks are generated from register tables and drift over time.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
import math
import struct
import time as _time
from typing import Any

from .datatypes import FieldType
from .errors import ThzConnectionError, ThzTimeoutError
from .framing import (
    DLE,
    FOOTER,
    HEADER_GET,
    HEADER_SET,
    NAK,
    STX,
    checksum,
    escape,
    unescape,
)
from .mappings import FAULT_CODES, OP_MODE_HC, SEASON_MODE, WEEKDAY
from .programs import PROGRAM_SLOTS, encode_slot
from .registers import BLOCKS, ENERGY, BlockDef, FieldDef
from .transport import Transport
from .writeparams import (
    ALL_PARAMS,
    CLOCK_PARAMS,
    WriteParamDef,
    WriteType,
    decode_value,
    encode_value,
)

_ERR_CRC = bytes((0x01, 0x02))
_ERR_UNKNOWN_COMMAND = bytes((0x01, 0x03))
_ERR_UNKNOWN_REGISTER = bytes((0x01, 0x04))
_ERR_VALUE_REJECTED = bytes((0x01, 0x05))

_PARAM_DEFAULTS: dict[str, float | str] = {
    "op_mode": "automatic",
    "p01_room_temp_day": 21.0,
    "p02_room_temp_night": 17.0,
    "p04_dhw_temp_day": 45.0,
    "p05_dhw_temp_night": 38.0,
    "p07_fan_stage_day": 1,
    "p08_fan_stage_night": 1,
    "p09_fan_stage_standby": 0,
    "p13_gradient_hc1": 0.4,
    "p14_low_end_hc1": 1.0,
    "p15_room_influence_hc1": 50,
    "p11_dhw_temp_manual": 45.0,
    "p19_flow_proportion_hc1": 50,
    "p21_hyst1": 2.0,
    "p22_hyst2": 2.0,
    "p23_hyst3": 2.0,
    "p24_hyst4": 2.0,
    "p25_hyst5": 2.0,
    "p29_hyst_asymmetry": 2,
    "p30_integral_component": 100,
    "p49_summer_mode_temp": 18.0,
    "p50_summer_mode_hysteresis": 2.0,
    "p83_dhw_temp_solar": 60.0,
    # Read-only status and setup values (a THZ 504 as seen in upstream issue #10).
    "heating_rel_power": 37,
    "compressor_rel_power": 16,
    "compressor_speed_069c": 50,
    "compressor_speed_069d": 45,
    "dew_point_hc1": 8.6,
    "p37_airflow_inlet_stage1": 120,
    "p38_airflow_inlet_stage2": 145,
    "p39_airflow_inlet_stage3": 247,
    "p40_airflow_outlet_stage1": 132,
    "p41_airflow_outlet_stage2": 153,
    "p42_airflow_outlet_stage3": 260,
    "p03_room_temp_standby_hc1": 10.0,
    "p06_dhw_temp_standby": 10.0,
    "p33_booster_timeout_dhw": 180,
    "p35_pasteurisation_interval": 30,
    "p35_pasteurisation_temp": 40.0,
    "p36_dhw_max_time": 6,
    "p54_min_pump_cycles": 1,
    "p55_max_pump_cycles": 48,
    "p77_out_temp_filter_time": 6,
    "p99_dhw_max_flow_temp": 75.0,
    "p99_hc1_max_flow_temp": 40.0,
    "set_humidity_min": 50,
    "set_humidity_max": 60,
}

_PROGRAM_DEFAULTS = {
    "hc1_1": (time(6, 0), time(22, 0)),
    "dhw_1": (time(5, 0), time(21, 0)),
}

_ENERGY_DEFAULTS = {
    "heat_hc_day": 12400,
    "heat_hc_total": 8300,
    "heat_dhw_day": 3100,
    "heat_dhw_total": 2100,
    "electr_hc_day": 3600,
    "electr_hc_total": 2400,
    "electr_dhw_day": 1100,
    "electr_dhw_total": 800,
    "cool_hc_total": 150,
}

_WEEKDAY_CODES = {name: code for code, name in WEEKDAY.items()}
_OP_MODE_HC_CODES = {name: code for code, name in OP_MODE_HC.items()}
_SEASON_CODES = {name: code for code, name in SEASON_MODE.items()}
_FAULT_CODES = {name: code for code, name in FAULT_CODES.items()}
_CLOCK_BY_ADDR = {bytes.fromhex(p.command): key for key, p in CLOCK_PARAMS.items()}


def _initial_data(param: WriteParamDef, value: float | str) -> bytes:
    """Register bytes for a starting value, bypassing write ranges and flags.

    Read-only registers have no range (min = max = 0) and refuse encoding.
    """
    match param.type:
        case WriteType.TEMP5:
            return (round(value * 10) & 0xFFFF).to_bytes(2, "big")
        case WriteType.TEMP4:
            return (round(value * 2560) & 0xFFFF).to_bytes(2, "big")
        case WriteType.GRADIENT6:
            return (round(value * 100) & 0xFFFF).to_bytes(2, "big")
        case WriteType.CLEAN1:
            return (round(value) & 0xFFFF).to_bytes(2, "big")
        case WriteType.CLEAN0:
            return bytes((round(value) & 0xFF,))
    return bytes.fromhex(encode_value(param, value))  # OPMODE2


def _encode_field(field: FieldDef, value: Any) -> str:
    """Inverse of ``datatypes.convert``: a value -> ``field.length`` nibbles."""
    n = field.length
    mask = 16**n - 1
    match field.type:
        case FieldType.HEX:
            return f"{round(value * field.divisor):0{n}X}"
        case FieldType.HEX2INT:
            return f"{round(value * field.divisor) & mask:0{n}X}"
        case FieldType.YEAR:
            return f"{value - 2000:0{n}X}"
        case FieldType.OPMODEHC:
            return f"{_OP_MODE_HC_CODES[value]:0{n}X}"
        case FieldType.SOMWINMODE:
            return _SEASON_CODES[value]
        case FieldType.WEEKDAY:
            return _WEEKDAY_CODES[value]
        case FieldType.FAULTMAP:
            return f"{_FAULT_CODES[value]:0{n}X}"
        case FieldType.HEXDATE | FieldType.TURNHEXDATE | FieldType.TURNHEX2TIME:
            high, low = value.replace(":", ".").split(".")
            text = f"{int(high) * 100 + int(low):04X}"
            return text if field.type is FieldType.HEXDATE else text[2:] + text[:2]
        case FieldType.SWVER:
            major, minor = value.split(".")
            return f"{int(major):02X}{int(minor):02X}"
        case FieldType.HEX2ASCII:
            return value.encode("ascii").hex().upper().ljust(n, "0")[:n]
        case FieldType.ESP_MANT:
            return struct.pack(">f", value * field.divisor).hex().upper()
        case FieldType.RAW:
            return str(value)
    raise ValueError(f"cannot encode {field.type}")  # pragma: no cover


def encode_block(block: BlockDef, values: dict[str, Any]) -> bytes:
    """Build the data bytes (after the command echo) for a block response.

    Fields missing from ``values`` stay zero. Offsets are FHEM nibble
    positions in checksum + command echo + data, so those two are laid out
    first and cut off again at the end.
    """
    command = bytes.fromhex(block.command)
    size = max(f.offset + f.length for f in block.fields)
    nibbles = list("00" + command.hex().upper() + "0" * (size + size % 2))
    for field in block.fields:
        if field.key not in values:
            continue
        value = values[field.key]
        if field.type in (FieldType.BIT, FieldType.NBIT):
            on = bool(value) if field.type is FieldType.BIT else not value
            if on:
                current = int(nibbles[field.offset], 16)
                nibbles[field.offset] = f"{current | 1 << field.bit:X}"
        else:
            text = _encode_field(field, value)
            nibbles[field.offset : field.offset + field.length] = text
    payload = bytes.fromhex("".join(nibbles[: size + size % 2]))
    return payload[1 + len(command) :]


class SimulatedDevice:
    """Register state and response generation of a pretend LWZ 304 Trend."""

    def __init__(self) -> None:
        self._started = _time.monotonic()
        self._clock_offset = timedelta(0)
        self._regs: dict[bytes, bytes] = {}
        self._block_by_cmd = {bytes.fromhex(b.command): b for b in BLOCKS.values()}
        for key, param in ALL_PARAMS.items():
            if key in CLOCK_PARAMS:
                continue
            value = _PARAM_DEFAULTS.get(key, param.min)
            self._regs[bytes.fromhex(param.command)] = _initial_data(param, value)
        for slot_key, slot in PROGRAM_SLOTS.items():
            window = _PROGRAM_DEFAULTS.get(slot_key, (None, None))
            data = bytes.fromhex(encode_slot(*window))
            for command in slot.write_commands:
                self._regs[bytes.fromhex(command)] = data
        for key in ENERGY:
            self.set_energy(key, _ENERGY_DEFAULTS.get(key, 0))

    # ---- state helpers ----

    def set_energy(self, key: str, total: int) -> None:
        meter = ENERGY[key]
        for command, value in (
            (meter.cmd_low, total % 1000),
            (meter.cmd_high, total // 1000),
        ):
            self._regs[bytes.fromhex(command)] = (value & 0xFFFF).to_bytes(2, "big")

    def param(self, key: str) -> float | int | str:
        param = ALL_PARAMS[key]
        address = bytes.fromhex(param.command)
        return decode_value(param, b"\x00" + address + self._regs[address])

    def device_time(self) -> datetime:
        return datetime.now().replace(microsecond=0) + self._clock_offset

    # ---- request handling ----

    def respond(self, command: bytes, *, is_set: bool) -> tuple[bytes, bytes | None]:
        """Return ``(header, data)``; ``data`` is None for an error header."""
        header = HEADER_SET if is_set else HEADER_GET
        if is_set:
            return self._handle_set(header, command)
        if command in self._block_by_cmd:
            block = self._block_by_cmd[command]
            return header, encode_block(block, self._block_values(block.key))
        address = command[:3]
        if address in _CLOCK_BY_ADDR:
            return header, bytes((self._clock_value(_CLOCK_BY_ADDR[address]),))
        if command in self._regs:
            return header, self._regs[command]
        return _ERR_UNKNOWN_REGISTER, None

    def _handle_set(self, header: bytes, command: bytes) -> tuple[bytes, bytes | None]:
        address, value = command[:3], command[3:]
        if address in _CLOCK_BY_ADDR:
            return self._set_clock(header, _CLOCK_BY_ADDR[address], value)
        if address not in self._regs or len(value) != len(self._regs[address]):
            return _ERR_UNKNOWN_REGISTER, None
        self._regs[address] = value
        return header, b""

    def _clock_value(self, key: str) -> int:
        now = self.device_time()
        return {
            "clock_year": now.year - 2000,
            "clock_month": now.month,
            "clock_day": now.day,
            "clock_hour": now.hour,
            "clock_minute": now.minute,
        }[key]

    def _set_clock(
        self, header: bytes, key: str, value: bytes
    ) -> tuple[bytes, bytes | None]:
        field = key.removeprefix("clock_")
        number = value[0]
        now = self.device_time()
        try:
            new = now.replace(**{field: number + 2000 if field == "year" else number})
        except ValueError:
            return _ERR_VALUE_REJECTED, None
        self._clock_offset += new - now
        return header, b""

    # ---- generated status blocks ----

    def _block_values(self, key: str) -> dict[str, Any]:
        t = _time.monotonic() - self._started
        outside = round(6 + 4 * math.sin(t / 900), 1)
        running = self.param("op_mode") != "standby" and int(t // 120) % 2 == 0
        dhw_set = float(self.param("p04_dhw_temp_day"))
        room_set = float(self.param("p01_room_temp_day"))
        bump = 7 if running else 0
        flow = round(30 + bump + math.sin(t / 60), 1)
        ret = round(flow - (4 if running else 1), 1)
        dhw = round(dhw_set - 3 + math.sin(t / 300), 1)
        absent = -60.0  # "sensor not connected" marker
        stage = 2 if running else 0

        match key:
            case "sGlobal":
                return {
                    "collector_temp": absent,
                    "outside_temp": outside,
                    "flow_temp": flow,
                    "return_temp": ret,
                    "hot_gas_temp": round(31 + 25 * running, 1),
                    "dhw_temp": dhw,
                    "flow_temp_hc2": absent,
                    "inside_temp": absent,
                    "evaporator_temp": round(outside - 3 * running, 1),
                    "condenser_temp": round(ret + 2 * running, 1),
                    "heating_circuit_pump": running,
                    "compressor": running,
                    "evu_release": True,
                    "high_pressure_sensor": False,
                    "low_pressure_sensor": True,
                    "output_ventilator_power": 35.0 * (1 + running),
                    "input_ventilator_power": 35.0 * (1 + running),
                    "output_ventilator_speed": 1000 + 400 * running,
                    "input_ventilator_speed": 1000 + 400 * running,
                    "outside_temp_filtered": round(outside - 1, 1),
                    "rel_humidity": 45.0,
                    "dew_point": 8.5,
                    "pressure_low": 11.98,
                    "pressure_high": 12.15 + 8 * running,
                    "actual_power_qc": 3.5 * running,
                    "actual_power_pel": 1.2 * running,
                    "flow_rate": 12.5 * running,
                    "pressure_hc_water": 1.66,
                    "humidity_air_out": 35.0,
                }
            case "sHC1":
                return {
                    "outside_temp": outside,
                    "return_temp": ret,
                    "integral_heat": 12 * stage,
                    "flow_temp": flow,
                    "heat_set_temp": round(flow + 1, 1),
                    "heat_temp": flow,
                    "hc_booster_stage": 0,
                    "season_mode": "summer" if outside > 15 else "winter",
                    "integral_switch": self.param("p30_integral_component"),
                    "hc_op_mode": "normal",
                    "room_set_temp": room_set,
                    "inside_temp_rc": round(room_set - 0.5, 1),
                }
            case "sHC2":
                return {
                    "outside_temp": outside,
                    "return_temp": absent,
                    "flow_temp": absent,
                    "season_mode": "winter",
                    "hc_op_mode": "normal",
                }
            case "sDHW":
                return {
                    "dhw_temp": dhw,
                    "outside_temp": outside,
                    "dhw_set_temp": dhw_set,
                    "dhw_op_mode": "normal",
                }
            case "sControl":
                return {
                    "heat_request": 2 if running else 5,
                    "hc_stage": stage,
                    "defrost_evaporator": "10",
                }
            case "sFan":
                return {
                    "input_fan_speed": 40 + 20 * running,
                    "output_fan_speed": 40 + 20 * running,
                    "fanstage_airflow_inlet": 120,
                    "fanstage_airflow_outlet": 120,
                    "input_fan_power": 35,
                    "output_fan_power": 35,
                }
            case "sSol":
                return {"collector_temp": absent, "dhw_temp": dhw, "flow_temp": absent}
            case "sHistory":
                return {
                    "compressor_heating": 4120,
                    "compressor_cooling": 0,
                    "compressor_dhw": 1310,
                    "booster_dhw": 12,
                    "booster_heating": 7,
                }
            case "sLast10errors":
                return {
                    "number_of_faults": 1,
                    "fault0_code": "F04_LowPressureGuardFault",
                    "fault0_time": "13:37",
                    "fault0_date": "03.06",
                    "fault1_code": "n.a.",
                    "fault1_time": "00:00",
                    "fault1_date": "00.00",
                    "fault2_code": "n.a.",
                    "fault2_time": "00:00",
                    "fault2_date": "00.00",
                    "fault3_code": "n.a.",
                    "fault3_time": "00:00",
                    "fault3_date": "00.00",
                }
            case "sTimedate":
                now = self.device_time()
                return {
                    "weekday": WEEKDAY[str(now.weekday())],
                    "hour": now.hour,
                    "minute": now.minute,
                    "second": now.second,
                    "year": now.year,
                    "month": now.month,
                    "day": now.day,
                }
            case "sFirmware":
                return {"firmware_version": "05.09"}
            case "sFirmwareId":
                return {"hardware": 1, "software": "5.09", "build_date": "JAN 01 2026"}
            case "sDisplay":
                return {"compressor": running, "heating_hc": running}
        return {}  # pragma: no cover - every BLOCKS key is handled above


class SimulatedTransport(Transport):
    """In-process transport that speaks the THZ handshake as the device."""

    def __init__(self, device: SimulatedDevice | None = None) -> None:
        self._device = device or SimulatedDevice()
        self._buffer = bytearray()
        self._open = False
        self._state = "idle"
        self._pending: bytes = b""

    def __str__(self) -> str:
        return "simulated heat pump"

    async def _open_stream(self):  # pragma: no cover - never called
        raise NotImplementedError

    @property
    def is_open(self) -> bool:
        return self._open

    async def open(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False

    async def write(self, data: bytes) -> None:
        if not self._open:
            raise ThzConnectionError("simulated transport is not open")
        if data == bytes((STX,)) and self._state == "idle":
            self._buffer += bytes((DLE,))
        elif self._state == "idle" and data.endswith(FOOTER):
            self._on_request(data)
        elif data == bytes((DLE,)) and self._state == "await_cts":
            self._buffer += self._pending
            self._state = "await_final"
        elif data == bytes((DLE,)) and self._state == "await_final":
            self._state = "idle"
        else:
            self._buffer += bytes((NAK,))
            self._state = "idle"

    def _on_request(self, raw: bytes) -> None:
        data = unescape(raw)
        header, body = data[:2], data[2:-2]
        if header not in (HEADER_GET, HEADER_SET) or not body:
            self._buffer += bytes((NAK,))
            return
        command = body[1:]
        if body[0] != checksum(header, command):
            reply_header, reply = _ERR_CRC, None
        else:
            reply_header, reply = self._device.respond(
                command, is_set=header == HEADER_SET
            )
        body_out = command + (reply or b"")
        frame = (
            reply_header
            + escape(bytes((checksum(reply_header, body_out),)) + body_out)
            + FOOTER
        )
        self._pending = frame
        self._buffer += bytes((DLE, STX))
        self._state = "await_cts"

    async def read_exactly(self, count: int, timeout: float) -> bytes:
        if len(self._buffer) < count:
            raise ThzTimeoutError(f"simulator: no data for read_exactly({count})")
        result = bytes(self._buffer[:count])
        del self._buffer[:count]
        return result

    async def read_until(self, separator: bytes, timeout: float) -> bytes:
        index = self._buffer.find(separator)
        if index == -1:
            raise ThzTimeoutError("simulator: separator never arrived")
        end = index + len(separator)
        result = bytes(self._buffer[:end])
        del self._buffer[:end]
        return result

    async def flush_input(self) -> None:
        self._buffer.clear()
        self._state = "idle"


__all__ = ["SimulatedDevice", "SimulatedTransport", "encode_block"]
