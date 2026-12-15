"""Focused compatibility tests without requiring a Home Assistant installation."""

import asyncio
import importlib.util
import logging
import ssl
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import aiohttp
import pytest

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "pettracer"


@pytest.fixture
def modules(monkeypatch):
    """Load the real integration modules against minimal Home Assistant interfaces."""
    def stub(name, **attributes):
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    stub("custom_components", __path__=[str(COMPONENT.parent)])
    stub("custom_components.pettracer", __path__=[str(COMPONENT)])
    stub("homeassistant", __path__=[])
    stub("homeassistant.components", __path__=[])
    stub("homeassistant.helpers", __path__=[])
    stub("homeassistant.core", HomeAssistant=type("HomeAssistant", (), {}))
    stub("homeassistant.config_entries", ConfigEntry=type("ConfigEntry", (), {}))
    stub("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    stub("homeassistant.helpers.entity", DeviceInfo=dict)
    stub("homeassistant.helpers.aiohttp_client", async_get_clientsession=Mock())
    stub("homeassistant.helpers.update_coordinator", CoordinatorEntity=type("CoordinatorEntity", (), {}))
    stub("homeassistant.components.device_tracker", TrackerEntity=type("TrackerEntity", (), {}), SourceType=SimpleNamespace(GPS="gps"))
    stub("homeassistant.components.binary_sensor", BinarySensorEntity=type("BinarySensorEntity", (), {}), BinarySensorDeviceClass=object)
    stub("homeassistant.components.select", SelectEntity=type("SelectEntity", (), {}))
    stub("homeassistant.components.switch", SwitchEntity=type("SwitchEntity", (), {}), SwitchDeviceClass=SimpleNamespace(SWITCH="switch"))
    stub("homeassistant.components.sensor", SensorEntity=type("SensorEntity", (), {}), SensorDeviceClass=SimpleNamespace(BATTERY="battery", VOLTAGE="voltage"), SensorStateClass=SimpleNamespace(MEASUREMENT="measurement"))
    stub("homeassistant.const", PERCENTAGE="%", UnitOfElectricPotential=SimpleNamespace(MILLIVOLT="mV"))
    stub("custom_components.pettracer.coordinator", PetTracerCoordinator=object)

    def load(name):
        fullname = f"custom_components.pettracer.{name}"
        spec = importlib.util.spec_from_file_location(fullname, COMPONENT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, fullname, module)
        spec.loader.exec_module(module)
        return module

    load("const")
    return SimpleNamespace(**{name: load(name) for name in (
        "device_tracker", "sensor", "binary_sensor", "select", "switch", "stomp_client"
    )})


@pytest.mark.parametrize("module_name,class_name", [
    ("device_tracker", "PetTracerTracker"),
    ("sensor", "PetTracerBatterySensor"),
    ("sensor", "PetTracerVoltageSensor"),
    ("binary_sensor", "PetTracerBinarySensor"),
    ("select", "PetTracerModeSelect"),
    ("switch", "PetTracerLEDSwitch"),
    ("switch", "PetTracerBuzzerSwitch"),
])
@pytest.mark.parametrize("firmware,expected", [(109, "109"), (0, "0"), (None, None)])
def test_device_info_normalizes_api_fields(modules, module_name, class_name, firmware, expected):
    entity_class = getattr(getattr(modules, module_name), class_name)
    entity = entity_class.__new__(entity_class)
    entity._dev_id = "123"
    entity.coordinator = SimpleNamespace(data={"123": {"sw": firmware, "details": {"name": 42}}})

    info = entity.device_info
    assert info["sw_version"] == expected
    assert info["name"] == "42"
    for field in ("name", "model", "hw_version", "serial_number", "sw_version"):
        assert info.get(field) is None or isinstance(info[field], str)


def test_tracker_does_not_override_battery_level(modules):
    assert "battery_level" not in modules.device_tracker.PetTracerTracker.__dict__


@pytest.mark.parametrize("port", ["", ":443"])
def test_websocket_certificate_fallback_is_reused(modules, monkeypatch, caplog, port):
    stomp = modules.stomp_client
    delays = []

    class WebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class CertificateFailure:
        async def __aenter__(self):
            raise aiohttp.ClientConnectorCertificateError(
                SimpleNamespace(host="pt.pettracer.com", port=443, is_ssl=True),
                ssl.SSLCertVerificationError("incomplete chain"),
            )

        async def __aexit__(self, *args):
            pass

    session = SimpleNamespace(ws_connect=Mock(side_effect=[CertificateFailure(), WebSocket(), WebSocket()]))
    hass = object()
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))
    client = stomp.StompClient(hass, f"wss://pt.pettracer.com{port}/sc", "token", [], lambda data: None)
    monkeypatch.setattr(client, "_generate_server_id", lambda: "123")
    monkeypatch.setattr(client, "_generate_session_id", lambda: "abcdefgh")

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            client._running = False

    monkeypatch.setattr(stomp.asyncio, "sleep", sleep)
    client._running = True
    with caplog.at_level(logging.INFO, logger="custom_components.pettracer"):
        asyncio.run(client._connect_loop())

    path = "/sc/123/abcdefgh/websocket?access_token=token"
    assert session.ws_connect.call_args_list == [
        ((f"wss://pt.pettracer.com{port}" + path,), {"heartbeat": 30}),
        ((f"wss://portal.pettracer.com{port}" + path,), {"heartbeat": 30, "headers": {"Host": "pt.pettracer.com"}}),
        ((f"wss://portal.pettracer.com{port}" + path,), {"heartbeat": 30, "headers": {"Host": "pt.pettracer.com"}}),
    ]
    assert delays == [10, 20]
    assert len([record for record in caplog.records if "fallback" in record.message.lower()]) == 1


def test_websocket_direct_connection_has_no_host_override(modules, monkeypatch):
    stomp = modules.stomp_client
    client = stomp.StompClient(object(), "wss://pt.pettracer.com/sc", "token", [], lambda data: None)

    class WebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            client._running = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    session = SimpleNamespace(ws_connect=Mock(return_value=WebSocket()))
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))
    client._running = True
    asyncio.run(client._connect_loop())

    session.ws_connect.assert_called_once()
    assert session.ws_connect.call_args.args[0].startswith("wss://pt.pettracer.com/sc/")
    assert session.ws_connect.call_args.kwargs == {"heartbeat": 30}


@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError("down"), TimeoutError("timeout")])
@pytest.mark.parametrize("host", ["pt.pettracer.com", "other.example"])
def test_websocket_non_certificate_errors_do_not_fallback(modules, monkeypatch, error, host):
    stomp = modules.stomp_client
    delays = []
    session = SimpleNamespace(ws_connect=Mock(side_effect=error))
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))
    client = stomp.StompClient(object(), f"wss://{host}/sc", "token", [], lambda data: None)

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 7:
            client._running = False

    monkeypatch.setattr(stomp.asyncio, "sleep", sleep)
    client._running = True
    asyncio.run(client._connect_loop())

    assert delays == [10, 20, 40, 80, 160, 300, 300]
    assert all(call.args[0].startswith(f"wss://{host}/sc/") for call in session.ws_connect.call_args_list)
    assert all(call.kwargs == {"heartbeat": 30} for call in session.ws_connect.call_args_list)


@pytest.mark.parametrize("host", ["pt.pettracer.com", "other.example"])
def test_websocket_certificate_failure_respects_host_and_backoff(modules, monkeypatch, caplog, host):
    stomp = modules.stomp_client
    delays = []
    certificate_error = aiohttp.ClientConnectorCertificateError(
        SimpleNamespace(host=host, port=443, is_ssl=True),
        ssl.SSLCertVerificationError("incomplete chain"),
    )
    session = SimpleNamespace(ws_connect=Mock(side_effect=[certificate_error] + [
        aiohttp.ClientConnectionError("down") for _ in range(7)
    ]))
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))
    client = stomp.StompClient(object(), f"wss://{host}/sc", "token", [], lambda data: None)

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 7:
            client._running = False

    monkeypatch.setattr(stomp.asyncio, "sleep", sleep)
    client._running = True
    with caplog.at_level(logging.ERROR, logger="custom_components.pettracer"):
        asyncio.run(client._connect_loop())

    assert delays == [10, 20, 40, 80, 160, 300, 300]
    calls = session.ws_connect.call_args_list
    assert calls[0].args[0].startswith(f"wss://{host}/sc/")
    assert calls[0].kwargs == {"heartbeat": 30}
    if host == "pt.pettracer.com":
        assert len(calls) == 8
        assert all(call.args[0].startswith("wss://portal.pettracer.com/sc/") for call in calls[1:])
        assert all(call.kwargs == {"heartbeat": 30, "headers": {"Host": host}} for call in calls[1:])
        assert "WebSocket connection error: down" in caplog.text
    else:
        assert len(calls) == 7
        assert all(call.args[0].startswith(f"wss://{host}/sc/") for call in calls)
        assert all(call.kwargs == {"heartbeat": 30} for call in calls)
        assert "WebSocket connection error:" in caplog.text


def test_websocket_backoff_uses_managed_session_and_throttles_logs(modules, monkeypatch, caplog):
    stomp = modules.stomp_client
    clock = [0]
    delays = []
    session = SimpleNamespace(ws_connect=Mock(side_effect=OSError("certificate verify failed")), close=Mock())
    hass = object()
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))
    monkeypatch.setattr(stomp, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    client = stomp.StompClient(hass, "wss://pt.pettracer.com/sc", "secret-token", [], lambda data: None)

    async def sleep(delay):
        delays.append(delay)
        clock[0] += delay
        if len(delays) == 9:
            client._running = False

    monkeypatch.setattr(stomp.asyncio, "sleep", sleep)
    client._running = True
    with caplog.at_level(logging.DEBUG, logger="custom_components.pettracer"):
        asyncio.run(client._connect_loop())

    assert delays == [10, 20, 40, 80, 160, 300, 300, 300, 300]
    assert len([record for record in caplog.records if record.levelno == logging.ERROR]) == 5
    assert "secret-token" not in caplog.text
    assert stomp.async_get_clientsession.call_args_list == [((hass,), {})] * 9
    assert all(call.kwargs == {"heartbeat": 30} for call in session.ws_connect.call_args_list)
    session.close.assert_not_called()
    assert client._ws is None
    assert not client._connected


def test_websocket_stable_connection_resets_backoff(modules, monkeypatch):
    stomp = modules.stomp_client
    clock = [0]
    delays = []

    class StableWebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            clock[0] += 61

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    session = SimpleNamespace(ws_connect=Mock(side_effect=[OSError("down"), OSError("down"), StableWebSocket(), OSError("down")]))
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))
    monkeypatch.setattr(stomp, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    client = stomp.StompClient(object(), "wss://pt.pettracer.com/sc", "token", [], lambda data: None)

    async def sleep(delay):
        delays.append(delay)
        clock[0] += delay
        if len(delays) == 4:
            client._running = False

    monkeypatch.setattr(stomp.asyncio, "sleep", sleep)
    client._running = True
    asyncio.run(client._connect_loop())
    assert delays == [10, 20, 10, 20]


def test_stopping_during_backoff_keeps_managed_session_open(modules, monkeypatch):
    stomp = modules.stomp_client
    session = SimpleNamespace(ws_connect=Mock(side_effect=OSError("down")), close=Mock())
    monkeypatch.setattr(stomp, "async_get_clientsession", Mock(return_value=session))

    async def run():
        hass = SimpleNamespace(loop=asyncio.get_running_loop())
        client = stomp.StompClient(hass, "wss://pt.pettracer.com/sc", "token", [], lambda data: None)
        await client.start()
        await asyncio.sleep(0)
        await client.stop()
        assert client._reconnect_task.done()
        assert not client._connected
        assert client._ws is None

    asyncio.run(run())
    session.ws_connect.assert_called_once()
    session.close.assert_not_called()