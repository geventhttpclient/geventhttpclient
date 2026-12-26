import re
from collections.abc import (
    Callable,
    ItemsView,
    Iterable,
    Iterator,
    KeysView,
    Mapping,
    ValuesView,
)
from typing import Any, Self, cast, overload

# RFC 9110 section 5.5: a field value carries no CR and no LF - request
# smuggling builds on exactly those bytes (RFC 9112 section 5.2 deprecates
# folding).
_FIELD_VALUE_RE = re.compile(r"\A[\t\x20-\x7e\x80-\xff]*\Z")
# RFC 9110 section 5.6.2: a token, which a field name (section 5.1) and a
# method (section 9.1) are.
_TOKEN_RE = re.compile(r"\A[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")

_dict_setitem = cast("Callable[[Headers, str, _StoredEntry], None]", dict.__setitem__)
_dict_getitem = cast("Callable[[Headers, str], _StoredEntry]", dict.__getitem__)
_dict_delitem = cast("Callable[[Headers, str], None]", dict.__delitem__)
_dict_contains = cast("Callable[[Headers, str], bool]", dict.__contains__)
_dict_setdefault = cast("Callable[[Headers, str, _StoredEntry], _StoredEntry]", dict.setdefault)
_dict_items = cast("Callable[[Headers], ItemsView[str, _StoredEntry]]", dict.items)
_dict_values = cast("Callable[[Headers], ValuesView[_StoredEntry]]", dict.values)


# the raw storage: per lowercased field the (original field, value) pair,
# or the list of the pairs of a multi line field
_StoredEntry = tuple[str, str] | list[tuple[str, str]]


class Headers(dict[str, _StoredEntry]):
    """
    :param headers:
        An iterable of field-value pairs.

    :param kwargs:
        Additional field-value pairs to pass in to ``Headers.extend``.

    A ``dict`` like container for storing HTTP Headers.

    According to RFC 7230, header field names have to be treated case-insentitive.
    This means `SET-COOKIE` as header field denotes the same field as `set-cookie`.

    In order to implement this behavior efficiently, all header names are lowered
    and used as dictionary key for fast access of certain header lines. The original
    case-sensitive header field is stored alongside the values under the hood.

    Iterating over Header.items() returns all field-value pairs with the original
    cases. The order of the returned items matches the input order, except that
    headers with a matching header field are grouped.

    Use Header.__setitem__() and Header.update() for overwriting the content
    of matching header fields and .add() and .extend() for appending header
    lines instead of overwriting them.

    A list or tuple value is stored as one field line per element (RFC 9110
    section 5.2): ``Headers({'X-Multi': ['a', 'b']})`` sends
    ``X-Multi: a`` and ``X-Multi: b`` as two lines, which recipients combine
    to ``a, b`` (section 5.3). It never ends up on the wire as a Python
    ``str`` of the list.

    Field names and values are plain str: the parser decodes the bytes of
    the wire as latin-1.

    The container does not validate the values: they are checked when the
    headers of a request are created, see ``format_header_value()``.

    >>> headers = Headers()
    >>> headers.add('Set-Cookie', 'foo=bar')
    >>> headers.add('set-cookie', 'baz=quxx')
    >>> headers['SET-cookie']
    ['foo=bar', 'baz=quxx']
    >>> headers['content-length'] = '7'
    >>> headers['Content-Length']
    '7'
    >>> headers
    Headers({'Set-Cookie': 'foo=bar, baz=quxx', 'content-length': '7'})
    """

    def __init__(
        self,
        headers: "Headers | Mapping[str, str | list[str] | tuple[str, ...]] | Iterable[tuple[str, str]] | None" = None,
        **kwargs: str,
    ) -> None:
        dict.__init__(self)
        if headers is not None:
            if isinstance(headers, type(self)):
                self._copy_from(headers)
            else:
                self.extend(headers)
        if kwargs:
            self.extend(kwargs)

    # the raw storage takes tuples and lists of tuples, the public surface
    # only takes and speaks str
    def __setitem__(self, field: str, value: str | list[str] | tuple[str, ...]) -> None:  # type: ignore[override]
        field_lower = field.lower()
        if isinstance(value, (list, tuple)):
            # one field line per element, see the class docstring
            _dict_setitem(self, field_lower, [(field, item) for item in value])
            return
        return _dict_setitem(self, field_lower, (field, value))

    def __getitem__(self, field: str) -> str | list[str]:  # type: ignore[override]
        vals = _dict_getitem(self, field.lower())
        if isinstance(vals, tuple):
            return vals[1]
        return [val[1] for val in vals]

    def __delitem__(self, field: str) -> None:
        return _dict_delitem(self, field.lower())

    def __contains__(self, field: str) -> bool:  # type: ignore[override]
        return _dict_contains(self, field.lower())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Mapping) and not hasattr(other, "keys"):
            return False
        if not isinstance(other, type(self)):
            other = type(self)(other)  # type: ignore[arg-type]
        return {f1: self[f1] for f1 in self} == {f2: other[f2] for f2 in other}

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __iter__(self) -> Iterator[str]:
        # dict(headers) and {**headers} copy the raw storage of dict
        # subclasses, unless __iter__ is overridden
        return dict.__iter__(self)

    # Both views dispatch through our accessors: values() reads the decoded
    # header values instead of the raw stored field/value tuples, and the keys
    # view keeps the case-insensitive membership of "field in headers".
    def values(self) -> ValuesView[str | list[str]]:  # type: ignore[override]
        return ValuesView(self)

    def keys(self) -> KeysView[str]:  # type: ignore[override]
        return KeysView(self)

    @overload  # type: ignore[override]
    def get(self, field: str) -> str | list[str] | None: ...

    @overload
    def get(self, field: str, default: str) -> str | list[str]: ...

    def get(self, field: str, default: str | None = None) -> str | list[str] | None:
        try:
            return self[field]
        except KeyError:
            return default

    __marker = object()

    @overload  # type: ignore[override]
    def pop(self, field: str) -> str | list[str]: ...

    @overload
    def pop(self, field: str, default: str) -> str | list[str]: ...

    @overload
    def pop(self, field: str, default: str | list[str] | None) -> str | list[str] | None: ...

    def pop(
        self, field: str, default: str | list[str] | object | None = __marker
    ) -> str | list[str] | None:
        """D.pop(field[,default]) -> value, remove specified field and return the corresponding value.
        If field is not found, d is returned if given, otherwise KeyError is raised.
        """
        # Using the MutableMapping function directly fails due to the private marker.
        # Using ordinary dict.pop would expose the internal structures.
        # So let's reinvent the wheel.
        try:
            value = self[field]
        except KeyError:
            if default is self.__marker:
                raise
            return default  # type: ignore[return-value]
        del self[field]
        return value

    def discard(self, field: str) -> None:
        try:
            del self[field]
        except KeyError:
            pass

    def setdefault(self, field: str, default: str = "") -> str | list[str]:  # type: ignore[override]
        """dict.setdefault, but reading and writing through the accessors,
        so the key is lowercased and the default is a header value."""
        try:
            return self[field]
        except KeyError:
            self[field] = default
            return default

    def __or__(self, other: Any) -> "Headers":  # type: ignore[override]
        merged = self.copy()
        merged.update(other)
        return merged

    def __ior__(self, other: Any) -> Self:  # type: ignore[override]
        self.update(other)
        return self

    def add(self, field: str, value: str | list[str] | tuple[str, ...]) -> None:
        """Add a (field, value) pair without overwriting the value if it already
        exists.

        A list or tuple value is added as one field line per element, in
        order, after any existing lines of the field.

        >>> headers = Headers(foo='bar')
        >>> headers.add('Foo', 'baz')
        >>> headers['foo']
        'bar, baz'
        """
        if isinstance(value, (list, tuple)):
            for item in value:
                self.add(field, item)
            return
        field_lower = field.lower()
        new_vals = field, value
        # Keep the common case aka no item present as fast as possible
        vals = _dict_setdefault(self, field_lower, new_vals)
        if new_vals is not vals:
            # new_vals was not inserted, as there was a previous one
            if isinstance(vals, tuple):
                # Only one item so far, create a list and append new_vals
                _dict_setitem(self, field_lower, [vals, new_vals])
            elif isinstance(vals, list):
                # Already several items got inserted, we have a list
                vals.append(new_vals)
            else:
                raise TypeError("invalid vals stored")

    def extend(self, *args: Any, **kwargs: str) -> None:
        """Generic import function for any type of header-like object.
        Adapted version of MutableMapping.update in order to insert items
        with self.add instead of self.__setitem__
        """
        if len(args) > 1:
            raise TypeError(f"extend() takes at most 1 positional argument ({len(args)} given)")
        other = args[0] if len(args) >= 1 else ()

        if isinstance(other, type(self)):
            for field, value in other.items():
                self.add(field, value)
        elif isinstance(other, Mapping) or hasattr(other, "keys"):
            for field in other:
                self.add(field, other[field])
        else:
            for field, value in other:
                self.add(field, value)

        for field, value in kwargs.items():
            self.add(field, value)

    def update(self, *args: Any, **kwargs: str) -> None:  # type: ignore[override]
        """Generic import function for any type of header-like object.
        Adapted version of MutableMapping.update in order to overwrite items
        while preserving case-sensitive header fields.
        """
        if len(args) > 1:
            raise TypeError(f"update() takes at most 1 positional argument ({len(args)} given)")
        other = args[0] if len(args) >= 1 else ()

        if isinstance(other, type(self)):
            for field in other:
                # copy the raw storage entry: items() yields multi line fields
                # line by line, and the per-line overwrite would keep only the
                # last line of the field
                _dict_setitem(self, field, _dict_getitem(other, field))
        elif isinstance(other, Mapping) or hasattr(other, "keys"):
            for field in other:
                self[field] = other[field]
        else:
            for field, value in other:
                self[field] = value

        for field, value in kwargs.items():
            self[field] = value

    def getlist(self, field: str) -> list[str]:
        """Returns a list of all the values for the named field. Returns an
        empty list if the field doesn't exist.
        """
        try:
            vals = _dict_getitem(self, field.lower())
        except KeyError:
            return []
        if isinstance(vals, tuple):
            return [vals[1]]
        return [val[1] for val in vals]

    @overload
    def get_all(self, field: str) -> list[str] | None: ...

    @overload
    def get_all(self, field: str, failobj: str) -> list[str]: ...

    def get_all(self, field: str, failobj: str | None = None) -> list[str] | str | None:
        values = self.getlist(field)
        if not values:
            return failobj
        return values

    def _copy_from(self, other: "Headers") -> None:
        for field in other:
            vals = _dict_getitem(other, field)
            if isinstance(vals, list):
                # No need to clone immutable tuples, only lists
                vals = list(vals)
            _dict_setitem(self, field, vals)

    def copy(self) -> "Headers":
        clone = type(self)()
        clone._copy_from(self)
        return clone

    def __len__(self) -> int:
        return sum(1 if isinstance(vals, tuple) else len(vals) for vals in _dict_values(self))

    def __repr__(self) -> str:
        return f"{type(self).__name__}({dict(self.itermerged())})"

    def __str__(self) -> str:
        """Return a similar string as the original HTTP text received for parsing. Lines with
        matching header fields are grouped.
        """
        return "\n".join(f"{field}: {value}" for field, value in self.items())

    def itermerged(self) -> Iterator[tuple[str, str]]:
        """Iterate over all headers, merging lines with duplicate header
        fields together into one item. The case of the first header field
        is preserved.
        """
        for vals in _dict_values(self):
            if isinstance(vals, tuple):
                yield vals
            else:
                yield vals[0][0], ", ".join(val[1] for val in vals)

    def compatible_dict(self) -> dict[str, str]:
        """Create a dictionary. Header lines with duplicate field names are
        merged into one line. This can be used for exchange with other
        libraries.
        """
        return dict(self.itermerged())

    def iterlower(self) -> Iterator[tuple[str, str]]:
        """Iterate over all header lines, including duplicate ones.
        The header fields are all lowered.
        """
        for field, vals in _dict_items(self):
            if isinstance(vals, tuple):
                yield field, vals[1]
            else:
                for val in vals:
                    yield field, val[1]

    def items(self) -> Iterator[tuple[str, str]]:  # type: ignore[override]
        """Iterate over all header lines, including duplicate ones."""
        for vals in _dict_values(self):
            if isinstance(vals, tuple):
                yield vals
            else:
                yield from vals

    # Compatibility with http.client
    getheaders = getlist
    getallmatchingheaders = getlist


# the header input the request surfaces accept: our own multimap or any
# plain mapping with str fields and str or str list values
HeadersDataType = Headers | Mapping[str, str | list[str]]


def parse_content_type_charset(content_type: str) -> str | None:
    """Extract the charset parameter of a Content-Type header value.

    Returns None when the header carries no (or an empty) charset. The
    parameter name match is case-insensitive, surrounding whitespace and
    quotes are stripped; the returned codec name is lowercased, codec lookups
    are case-insensitive anyway.
    """
    for parameter in content_type.split(";"):
        parameter = parameter.strip().lower()
        if parameter.startswith("charset="):
            charset = parameter[len("charset=") :].strip().strip("\"'")
            return charset or None
    return None


def is_token(value: object) -> bool:
    """Check whether value is a token of RFC 9110 section 5.6.2, like a
    field name or a method."""
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None


def format_header_field(field: object) -> str:
    """Return the text a request header field name is sent as.

    RFC 9110 section 5.1: a field name is a token. Anything else, which
    could split the request head, raises a ValueError.
    """
    if not is_token(field):
        raise ValueError(f"invalid header field name {field!r}")
    return field  # type: ignore[return-value]  # is_token checked it is a str


def format_header_value(field: str, value: object) -> str:
    """Return the text a request header value is sent as.

    Like ``http.client``: a str is sent as it is, an int as its digits and
    bytes are decoded as latin-1. Any other value raises a TypeError, also
    ``None``, which would put the literal string "None" on the wire. RFC 9110
    section 5.5: a field value carries no CR, LF or NUL, those bytes would
    split the request head; such a value raises a ValueError.
    """
    if isinstance(value, str):
        text = value
    elif isinstance(value, bytes):
        text = value.decode("latin-1")
    elif isinstance(value, int):
        text = str(value)
    else:
        raise TypeError(
            f"Header value must be str, bytes or int, not {type(value).__name__}: {field!r}"
        )
    if not _FIELD_VALUE_RE.fullmatch(text):
        raise ValueError(f"invalid value for header field {field!r}: {value!r}")
    return text


def check_header_values(headers: HeadersDataType) -> None:
    """Reject the headers whose value cannot be sent, see
    ``format_header_value()``.

    The httpx-like surface rejects a header whose value is ``None``, the
    requests-like surface leaves it out, see ``filter_invalid_fields()``.

    Only called when the headers of a request are created, never when the
    headers of a response are read.
    """
    for field, value in headers.items():
        for item in value if isinstance(value, (list, tuple)) else (value,):
            format_header_value(field, item)


def filter_invalid_fields(headers: HeadersDataType) -> Headers:
    """The headers without the fields whose value is ``None``.

    Such a field is left out completely, a field with several lines keeps
    the lines that have a value. This is what the requests-like surface
    does, like ``requests`` does.
    """
    if not isinstance(headers, Headers):
        headers = Headers(headers)
    filtered = type(headers)()
    for field, value in headers.items():
        if value is None:
            continue
        filtered.add(field, value)
    return filtered


def copy_headers(headers: HeadersDataType | None) -> Headers:
    """A case-insensitive copy of request headers, to add fields to without
    touching the caller's headers.

    Of two fields which differ only in case, the later one wins, as in
    :meth:`Headers.update`.
    """
    if isinstance(headers, Headers):
        return headers.copy()
    copied = Headers()
    copied.update(headers or {})
    return copied
