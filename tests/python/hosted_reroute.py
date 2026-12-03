"""Requests to a hosted service's own address, answered by a loopback imitation.

``reroute`` changes httpx's transport for the whole process. A request whose URL
starts with one of the given hosted addresses goes to the loopback address paired
with it, with the rest of its URL, its headers and its body as sent. A request to
this computer goes as it is, and a request to any other address is refused, so
nothing leaves the machine. The code under test is not changed: its configuration,
its key lookup and its model adapters all see the hosted address.

The pty tests' driver scripts install it from the variable ``TEST_REROUTE``, a JSON
object of hosted address to loopback address.
"""

from __future__ import annotations

import httpx

LOOPBACK = ("127.0.0.1", "localhost", "::1")


def reroute(routes: dict[str, str]):
    """Send requests for each hosted base URL in ``routes`` to its loopback base URL.

    ``routes`` is read at each request, so routes added later apply too. Returns a
    function that puts httpx's transport back.
    """
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for hosted, loopback in routes.items():
            hosted, loopback = hosted.rstrip("/"), loopback.rstrip("/")
            if url == hosted or url.startswith((hosted + "/", hosted + "?")):
                request.url = httpx.URL(loopback + url[len(hosted) :])
                request.headers["host"] = request.url.netloc.decode("ascii")
                break
        else:
            if request.url.host not in LOOPBACK:
                raise httpx.ConnectError(f"the test reaches no other address: {url}")
        return await original(self, request)

    httpx.AsyncHTTPTransport.handle_async_request = handle

    def undo() -> None:
        httpx.AsyncHTTPTransport.handle_async_request = original

    return undo
