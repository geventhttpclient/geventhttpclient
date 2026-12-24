import builtins
import http.client
import importlib
import importlib.util
import socket
import warnings

import pytest

import geventhttpclient
from geventhttpclient import errors

# name, the module that defined or exported it before errors.py (errors for a
# new one), its bases
ERRORS = [
    ("HTTPParseError", "response", (http.client.HTTPException,)),
    ("HTTPConnectionClosed", "response", (errors.HTTPParseError,)),
    ("HTTPProtocolViolationError", "response", (errors.HTTPParseError,)),
    ("ConnectTimeoutError", "connectionpool", (TimeoutError,)),
    ("WriteTimeoutError", "errors", (TimeoutError,)),
    ("HostResolutionError", "errors", (socket.gaierror,)),
    ("PoolClosedError", "errors", (RuntimeError,)),
    ("InvalidURL", "url", (ValueError,)),
    ("MissingSchemeError", "errors", (errors.InvalidURL,)),
    ("UnsupportedSchemeError", "errors", (errors.InvalidURL,)),
    ("RequestError", "useragent", (Exception,)),
    ("RetriesExceeded", "useragent", (errors.RequestError,)),
    ("TooManyRedirectsError", "errors", (errors.RetriesExceeded,)),
    ("ProxyError", "errors", (errors.RequestError, builtins.ConnectionError, RuntimeError)),
    ("BadStatusCode", "useragent", (errors.RequestError,)),
    ("EmptyResponse", "useragent", (errors.RequestError,)),
    ("UnrewoundBodyError", "useragent", (errors.RequestError,)),
    ("UnsupportedRedirectSchemeError", "useragent", (errors.RequestError,)),
    ("StreamConsumedError", "errors", (RuntimeError,)),
    ("ContentDecodingError", "errors", (ValueError,)),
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


@pytest.mark.parametrize(
    "module_name",
    ["geventhttpclient.errors", "geventhttpclient.useragent", "geventhttpclient"],
    ids=["errors", "useragent", "root"],
)
def test_connection_error_is_a_deprecated_alias_of_request_error(module_name):
    module = importlib.import_module(module_name)
    with pytest.warns(
        DeprecationWarning, match="ConnectionError is deprecated, use RequestError"
    ) as record:
        alias = module.ConnectionError
    assert alias is errors.RequestError
    assert record[0].filename == __file__

    # run the code of the module again, as only its first import runs it; the
    # copy is not registered in sys.modules
    spec = importlib.util.spec_from_file_location(module_name, module.__file__)
    namespace: dict[str, object] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        exec(f"from {module_name} import *", namespace)  # noqa: S102
    assert "ConnectionError" not in namespace
