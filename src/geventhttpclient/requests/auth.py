"""The auth of the requests interface, like ``requests.auth``.

Only ``HTTPBasicAuth`` is provided. requests applies an auth by calling it
on a PreparedRequest, which a Session does not build: here, ``auth=`` turns
an auth into the value of the Authorization header, so ``AuthBase`` for an
auth of one's own, ``HTTPDigestAuth`` and ``HTTPProxyAuth`` do not exist.
"""

from geventhttpclient.auth import BasicAuth


def _decode_credential(value: str | bytes) -> str:
    """Return value as str; bytes are decoded as latin-1, which encodes
    them back unchanged."""
    return value.decode("latin-1") if isinstance(value, bytes) else value


class HTTPBasicAuth(BasicAuth):
    """HTTP Basic authentication like ``requests.auth.HTTPBasicAuth``.

    Like in requests, the credentials are encoded as latin-1, bytes are
    sent as they are, a code point beyond latin-1 raises UnicodeEncodeError,
    ``username`` and ``password`` are the values as given, and two auths with
    the same username and password are equal. Unlike in requests, the
    credentials cannot be changed after construction, and the auth is not
    called on a request: ``auth=`` turns it into the Authorization header.
    """

    def __init__(self, username: str | bytes, password: str | bytes) -> None:
        self._given_username = username
        self._given_password = password
        super().__init__(
            _decode_credential(username), _decode_credential(password), encoding="latin-1"
        )

    @property
    def username(self) -> str | bytes:  # type: ignore[override]  # requests keeps bytes as bytes
        return self._given_username

    @property
    def password(self) -> str | bytes:  # type: ignore[override]  # requests keeps bytes as bytes
        return self._given_password

    def __eq__(self, other: object) -> bool:
        """Return True if other has the same username and password, like
        requests."""
        return self.username == getattr(other, "username", None) and self.password == getattr(
            other, "password", None
        )


__all__ = ["HTTPBasicAuth"]
