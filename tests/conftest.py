import asyncio
import socket
import sys

import pytest


def _thread_wakeup_blocked() -> bool:
    # asyncio silently ignores send failures on its local wakeup socket.
    reader, writer = socket.socketpair()
    with reader, writer:
        try:
            writer.send(b"\0")
        except PermissionError:
            return True
    return False


@pytest.fixture(scope="session", autouse=True)
def asyncio_thread_wakeups():
    """Keep worker callbacks running in Linux sandboxes that block socket.send."""
    if sys.platform != "linux" or not _thread_wakeup_blocked():
        yield
        return

    new_event_loop = asyncio.events.new_event_loop

    def polling_loop():
        loop = new_event_loop()

        # Keep polling until loop.close(), including during executor shutdown.
        def wakeup():
            loop.call_later(0.001, wakeup)

        wakeup()
        return loop

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncio.events, "new_event_loop", polling_loop)
        yield
