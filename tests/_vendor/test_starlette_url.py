import pytest
from prefect._vendor.starlette.datastructures import URL


def _scope(host: bytes) -> dict:
    return {
        "scheme": "http",
        "server": ("example.com", 80),
        "path": "/admin",
        "query_string": b"",
        "headers": [(b"host", host)],
    }


@pytest.mark.parametrize(
    "host",
    [b"foo/?x=", b"foo/#", b"foo/bar", b"user@foo", b"foo\\bar", b"foo bar"],
)
def test_url_from_scope_ignores_invalid_host_header(host):
    url = URL(scope=_scope(host))
    assert url.path == "/admin"
    assert url.netloc == "example.com"


@pytest.mark.parametrize(
    "host, netloc",
    [
        (b"foo.example.com", "foo.example.com"),
        (b"foo.example.com:8080", "foo.example.com:8080"),
        (b"[::1]:8080", "[::1]:8080"),
    ],
)
def test_url_from_scope_keeps_valid_host_header(host, netloc):
    url = URL(scope=_scope(host))
    assert url.path == "/admin"
    assert url.netloc == netloc
