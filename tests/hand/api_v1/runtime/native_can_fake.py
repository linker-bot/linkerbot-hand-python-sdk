"""Wire peers for tests that open the built-in HandRuntime."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event
from uuid import uuid4

from linkerbot_transport.canfd import PythonCANFDTransport
from linkerbot_transport.errors import TimeoutError
from linkerbot_transport.native import NativeDevice


@contextmanager
def _fd_bus(routes, respond):
    transport = PythonCANFDTransport("hand-" + uuid4().hex, "fake")
    peer = NativeDevice(
        transport,
        identity="peer",
        arm=False,
        send_period_s=0,
        fifo_capacity=256,
        join_timeout_s=2,
    )
    stop = Event()
    wire = []
    with closing(peer), ThreadPoolExecutor(max_workers=1) as pool:
        peer.open()
        inbox = peer.subscribe_routes(routes)

        def serve():
            while not stop.is_set():
                try:
                    request = inbox.receive(timeout_s=0.02).message
                except TimeoutError:
                    continue
                wire.append(request)
                for reply in respond(request):
                    peer.submit((reply,), endpoint_id="peer").result(timeout=1)

        task = pool.submit(serve)
        try:
            yield transport, wire
        finally:
            stop.set()
            task.result(timeout=3)
            inbox.close()
