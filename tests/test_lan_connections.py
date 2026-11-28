"""Connection hygiene against a real keep-alive socket.

The adapter's HTTP service has room for very few connections, so these tests
run a fake adapter on localhost that keeps every connection open and records
when the client closes its side. aioresponses can't show any of this: it
never opens a socket.
"""

import asyncio
import json

import aiohttp
from mitsubishi_comfort._lan import adapter_lock
from mitsubishi_comfort.device import Device


class FakeAdapter:
    """HTTP/1.1 server that never closes a connection on its own."""

    def __init__(self, *, stall: bool = False) -> None:
        self.stall = stall
        self.opened = 0
        self.closed_by_client = 0
        self.active = 0
        self.max_active = 0
        self._server: asyncio.base_events.Server | None = None
        self._handlers: set[asyncio.Task] = set()

    @property
    def address(self) -> str:
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"{host}:{port}"

    async def __aenter__(self) -> "FakeAdapter":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc) -> None:
        self._server.close()
        # wait_closed() waits for every handler, so end stalled ones first.
        for task in self._handlers:
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        await asyncio.wait_for(self._server.wait_closed(), timeout=5)

    async def _handle(self, reader, writer) -> None:
        self._handlers.add(asyncio.current_task())
        self.opened += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                await reader.readexactly(length)
                if self.stall:
                    await asyncio.sleep(3600)
                body = json.dumps({"r": {"ok": True}}).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Connection: keep-alive\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            # EOF from the client: it sent the first FIN.
            self.closed_by_client += 1
        finally:
            self.active -= 1
            writer.close()

    async def wait_all_closed(self) -> None:
        for _ in range(100):
            if self.active == 0:
                return
            await asyncio.sleep(0.01)


def _device(address, device_credentials, session=None, **kwargs) -> Device:
    return Device(
        name="Fake",
        address=address,
        password_b64=device_credentials["password"],
        crypto_serial_hex=device_credentials["crypto_serial"],
        serial="W1",
        session=session,
        **kwargs,
    )


async def test_injected_session_connection_stays_pooled(device_credentials):
    """Documents why LAN devices should own their session: aiohttp pools the
    connection before the caller sees the response, so with an injected
    session the socket stays open after the burst."""
    async with FakeAdapter() as adapter, aiohttp.ClientSession() as shared:
        device = _device(adapter.address, device_credentials, shared)
        async with device._burst():
            assert await device.request(b"{}") == {"r": {"ok": True}}

        assert adapter.active == 1
        assert not shared.closed


async def test_owned_session_reuses_connection_within_a_burst(
    device_credentials,
):
    """An owned session keeps one connection for the whole burst and drops
    it when the burst ends."""
    async with FakeAdapter() as adapter:
        device = _device(adapter.address, device_credentials)
        async with device._burst():
            for _ in range(3):
                assert await device.request(b"{}") == {"r": {"ok": True}}
        await adapter.wait_all_closed()

        assert adapter.opened == 1
        assert adapter.closed_by_client == 1


async def test_response_timeout_applies_with_injected_session(
    device_credentials,
):
    """The device's own read timeout holds even though the shared session
    was created with aiohttp's five-minute default."""
    async with FakeAdapter(stall=True) as adapter, aiohttp.ClientSession() as shared:
        device = _device(
            adapter.address, device_credentials, shared, response_timeout=0.2
        )
        result = await asyncio.wait_for(device.request(b"{}"), timeout=5)

    assert result == {}


async def test_bursts_serialized_across_instances(device_credentials):
    """A setup retry or reload creates a second Device for the same unit; the
    two must never reach the adapter at once."""
    async with FakeAdapter() as adapter, aiohttp.ClientSession() as shared:
        first = _device(adapter.address, device_credentials, shared)
        second = _device(adapter.address, device_credentials, shared)

        async def burst(device: Device) -> None:
            async with device._burst():
                for _ in range(3):
                    assert await device.request(b"{}") == {"r": {"ok": True}}

        await asyncio.gather(burst(first), burst(second), burst(first))
        await adapter.wait_all_closed()

        assert first._burst_lock is second._burst_lock
        assert adapter.max_active == 1


async def test_adapter_lock_is_per_address():
    lock = adapter_lock("192.0.2.1")
    assert adapter_lock("192.0.2.1") is lock
    assert adapter_lock("192.0.2.2") is not lock


async def test_device_without_address_gets_private_lock(device_credentials):
    first = _device(None, device_credentials)
    second = _device(None, device_credentials)
    async with first._burst():
        pass
    async with second._burst():
        pass
    assert first._burst_lock is not second._burst_lock
