"""Per-adapter exchange locks shared by every Device for one LAN address."""

from __future__ import annotations

import asyncio
import weakref

# The WiFi adapters have room for very few connections, so at most one
# exchange may reach an address at a time. Keyed by (loop, address) because an
# asyncio.Lock binds to the loop it is first contended on. Values are weak:
# each holder keeps its lock alive, and an entry disappears once nothing
# references it.
_LOCKS: weakref.WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, str], asyncio.Lock
] = weakref.WeakValueDictionary()


def adapter_lock(address: str) -> asyncio.Lock:
    """Return the lock that serializes exchanges with the adapter at address.

    Every Device instance for the same address on the running loop gets the
    same lock, so setup retries and reloads can't reach one adapter in
    parallel. Callers must keep a reference for as long
    as they need the lock to stay shared.
    """
    key = (asyncio.get_running_loop(), address)
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    return lock

