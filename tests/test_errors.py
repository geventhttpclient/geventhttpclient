import http.client
import importlib

import pytest

import geventhttpclient
from geventhttpclient import errors

# name, the module that defined or exported it before errors.py, its bases
ERRORS = [
    ("HTTPParseError", "response", (http.client.HTTPException,)),
    ("HTTPConnectionClosed", "response", (errors.HTTPParseError,)),
    ("HTTPProtocolViolationError", "response", (errors.HTTPParseError,)),
    ("ConnectTimeoutError", "connectionpool", (TimeoutError,)),
    ("InvalidURL", "url", (Exception,)),
    ("ConnectionError", "useragent", (Exception,)),
    ("RetriesExceeded", "useragent", (errors.ConnectionError,)),
    ("BadStatusCode", "useragent", (errors.ConnectionError,)),
    ("EmptyResponse", "useragent", (errors.ConnectionError,)),
    ("UnrewoundBodyError", "useragent", (errors.ConnectionError,)),
    ("UnsupportedRedirectSchemeError", "useragent", (errors.ConnectionError,)),
]


@pytest.mark.parametrize(
    ("name", "old_module", "bases"), ERRORS, ids=[name for name, _, _ in ERRORS]
)
def test_error_is_one_class_on_every_import_path(name, old_module, bases):
    error = getattr(errors, name)
    assert name in errors.__all__
    assert name in geventhttpclient.__all__
    assert getattr(geventhttpclient, name) is error
    assert getattr(importlib.import_module(f"geventhttpclient.{old_module}"), name) is error
    assert error.__bases__ == bases
