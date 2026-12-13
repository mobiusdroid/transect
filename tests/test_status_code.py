import asyncio
import re

import httpx
import pytest
from pydantic import ValidationError

from transect.checks.status_code import StatusCheck, StatusConfig

# far more than a check should ever download; the server never sends it
ENDLESS = 10**12


@pytest.mark.parametrize("config, host, url", [
    ({"scheme": "https"}, "example.com", "https://example.com/"),
    ({"scheme": "http"}, "example.com", "http://example.com/"),
    ({"port": 443}, "example.com", "https://example.com/"),  # 443 implies https
    ({"port": 80}, "example.com", "http://example.com/"),  # 80 implies http
    ({"scheme": "https", "port": 443}, "example.com", "https://example.com/"),  # default port left out
    ({"scheme": "https", "port": 8443}, "example.com", "https://example.com:8443/"),
    ({"scheme": "http", "port": 443}, "example.com", "http://example.com:443/"),  # explicit scheme wins
    ({"scheme": "https", "path": "/health?full=1"}, "example.com", "https://example.com/health?full=1"),
    ({"scheme": "http", "port": 8080}, "2001:db8::1", "http://[2001:db8::1]:8080/"),
    ({"scheme": "https"}, "192.0.2.1", "https://192.0.2.1/"),
])
def test_url_for(config, host, url):
    """url_for builds the URL from the scheme, port, path and host, with brackets around IPv6 addresses."""
    assert StatusConfig(**config).url_for(host) == url

@pytest.mark.parametrize("config, message", [
    ({}, "set scheme (http or https), port, or both"),
    ({"port": 8080}, "port 8080 doesn't imply http or https; set scheme as well"),
    ({"scheme": "ftp"}, "Input should be 'http' or 'https'"),
    ({"port": 0}, "greater than or equal to 1"),
    ({"port": 65536}, "less than or equal to 65535"),
    ({"scheme": "https", "path": "health"}, "should match pattern"),
])
def test_rejects_invalid_config(config, message):
    """StatusConfig rejects an unknown scheme, a port that doesn't imply one, out-of-range ports and relative paths."""
    with pytest.raises(ValidationError, match=re.escape(message)):
        StatusConfig(**config)


async def check_against(routes: dict[str, str], **config) -> dict:
    r"""Run the check against a local server whose responses never send their body.

    Args:
        routes: The status line and extra headers to answer each path with, e.g.
            {"/": "302 Found\r\nLocation: /final", "/final": "200 OK"}.
        **config: StatusConfig fields besides scheme and port.

    Returns:
        The check's results.
    """
    async def respond(reader, writer):
        """Send the headers for the requested path, promising a huge body, then wait for the client to close."""
        path = (await reader.readuntil(b"\r\n\r\n")).split(b" ")[1].decode()
        writer.write(f"HTTP/1.1 {routes[path]}\r\nContent-Length: {ENDLESS}\r\n\r\n".encode())
        await writer.drain()
        await reader.read()  # returns once the check closes the connection
        writer.close()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        config = StatusConfig(scheme="http", port=port, timeout=2, **config)
        return (await StatusCheck().run("127.0.0.1", config)).results

def test_does_not_download_the_body():
    """The status code is returned without waiting for the body."""
    assert asyncio.run(check_against({"/": "200 OK"})) == {"status_code": 200}

@pytest.mark.parametrize("follow_redirects, status_code", [(True, 200), (False, 302)])
def test_does_not_download_redirect_bodies(follow_redirects, status_code):
    """Redirects are followed, or not, without waiting for any response's body."""
    routes = {"/": "302 Found\r\nLocation: /final", "/final": "200 OK"}
    results = asyncio.run(check_against(routes, follow_redirects=follow_redirects))
    assert results == {"status_code": status_code}

def test_too_many_redirects():
    """A redirect loop stops after httpx's redirect limit."""
    with pytest.raises(httpx.TooManyRedirects):
        asyncio.run(check_against({"/": "302 Found\r\nLocation: /"}))
