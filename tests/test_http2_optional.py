"""HTTP/2 is an optional feature: without the ngh2 package everything
else has to keep working, and asking for HTTP/2 has to say what is
missing.

Each case runs in a fresh interpreter in which ngh2 cannot be imported,
whether or not it is installed here.
"""

import subprocess
import sys
import textwrap

import pytest

# A ``None`` entry in sys.modules makes the import system raise
# ImportError for that name, exactly as if the package were absent.
HIDE_NGH2 = "import sys; sys.modules['ngh2'] = None\n"


def run_without_ngh2(code: str) -> str:
    """Run *code* in a subprocess that has no ngh2 and return its stdout."""
    result = subprocess.run(
        [sys.executable, "-c", HIDE_NGH2 + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_package_imports_without_ngh2():
    out = run_without_ngh2(
        """
        import geventhttpclient
        import geventhttpclient.http2
        from geventhttpclient import HTTPClient, Session, UserAgent, httpx
        from geventhttpclient.http2 import HTTP2Error

        assert issubclass(HTTP2Error, ConnectionError)
        assert not geventhttpclient.http2.is_available()
        # HTTP/1.1 clients are unaffected.
        HTTPClient("example.com", ssl=True).close()
        UserAgent().close()
        Session().close()
        httpx.Client().close()
        print("ok")
        """
    )
    assert out == "ok"


@pytest.mark.parametrize(
    "construct",
    [
        "HTTPClient('example.com', ssl=True, http2=True)",
        # Reported up front, not once an https URL is requested.
        "HTTPClient('example.com', http2=True)",
        "HTTPClientPool(http2=True)",
        "UserAgent(http2=True)",
        "Session(http2=True)",
        "httpx.Client(http2=True)",
    ],
)
def test_requesting_http2_without_ngh2_names_the_extra(construct):
    out = run_without_ngh2(
        f"""
        from geventhttpclient import HTTPClient, Session, UserAgent, httpx
        from geventhttpclient.client import HTTPClientPool

        try:
            {construct}
        except ImportError as e:
            print(e)
        """
    )
    assert "geventhttpclient[http2]" in out


def test_http2_names_need_ngh2_on_access():
    out = run_without_ngh2(
        """
        import geventhttpclient.http2

        try:
            geventhttpclient.http2.HTTP2Session
        except ImportError as e:
            print(e.name)
        """
    )
    assert out == "ngh2"
