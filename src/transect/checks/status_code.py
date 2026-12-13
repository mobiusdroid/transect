"""The status_code check: the HTTP status code a host returns for a GET request."""
from typing import Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from transect.checks.base import Check, CheckResult

DEFAULT_PORTS = {"http": 80, "https": 443}

class StatusConfig(BaseModel):
    """Requires a scheme or a port. Ports 80 and 443 imply http and https; any other port needs the scheme too."""
    scheme: Literal["http", "https"] | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    path: str = Field(default="/", pattern=r"^/")  # may include a query string, e.g. /health?full=1
    timeout: float = 10.0
    follow_redirects: bool = True
    model_config = {"json_schema_extra": {
        "anyOf": [{"required": ["scheme"]}, {"required": ["port"]}],
        "examples": [{"scheme": "https", "path": "/health"}],
    }}

    @model_validator(mode="after")
    def _scheme_or_port(self):
        """Fill in the scheme from port 80 or 443, and reject configs that leave the scheme unknown.

        Returns:
            The config, with its scheme set.

        Raises:
            ValueError: If neither scheme nor port is set, or the port doesn't imply a scheme.
        """
        if self.scheme is None:
            if self.port is None:
                raise ValueError("set scheme (http or https), port, or both")
            implied = {port: scheme for scheme, port in DEFAULT_PORTS.items()}.get(self.port)
            if implied is None:
                raise ValueError(f"port {self.port} doesn't imply http or https; set scheme as well")
            self.scheme = implied
        return self

    def url_for(self, host: str) -> str:
        """Build the URL to request for 'host', leaving out the port when it's the scheme's default.

        Args:
            host: A DNS name or IP address.

        Returns:
            The URL, such as https://example.com/health or http://[::1]:8080/.
        """
        if ":" in host:  # IPv6 addresses need brackets in a URL
            host = f"[{host}]"
        port = "" if self.port in (None, DEFAULT_PORTS[self.scheme]) else f":{self.port}"
        return f"{self.scheme}://{host}{port}{self.path}"

class StatusCheck(Check):
    """Send a GET request to the configured URL and record the response's status code."""
    name = "status_code"
    Config = StatusConfig

    async def run(self, host, config):
        """GET the URL built from 'host' and 'config'. 4xx and 5xx responses are results, not errors.

        Args:
            host: A DNS name or IP address.
            config: Where to send the request, and how long to wait.

        Returns:
            {"status_code": ...}, the response's status code.

        Raises:
            httpx.HTTPError: If no response arrived, such as a refused connection or a timeout; the runner
                records it as the run's error.
        """
        async with httpx.AsyncClient(timeout=config.timeout, follow_redirects=config.follow_redirects) as c:
            r = await c.get(config.url_for(host))
        return CheckResult(results={"status_code": r.status_code})
