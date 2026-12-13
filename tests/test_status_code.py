import re

import pytest
from pydantic import ValidationError

from transect.checks.status_code import StatusConfig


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
