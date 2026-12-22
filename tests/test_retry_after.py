"""Offline checks for both forms of the HTTP Retry-After header."""

import pytest

from freefall.providers import base


@pytest.mark.parametrize(
    "value, expected",
    [
        ("Fri, 31 Dec 1999 23:59:59 GMT", 3.0),
        ("Friday, 31-Dec-99 23:59:59 GMT", 3.0),
        ("Fri Dec 31 23:59:59 1999", 3.0),
        ("Fri, 31 Dec 1999 23:59:55 GMT", 0.0),
        ("Fri, 31 Dec 1999 23:59:56 GMT", 0.0),
        ("Sat, 01 Jan 2000 00:00:56 GMT", 60.0),
        ("Fri, 99 Dec 1999 23:59:59 GMT", None),
        ("not a date", None),
        ("7", 7.0),
        (" 1.5 ", 1.5),
        ("-1", None),
        ("nan", None),
        ("inf", None),
        (None, None),
    ],
)
def test_retry_after_formats(monkeypatch, value, expected):
    monkeypatch.setattr(base.time, "time", lambda: 946684796.0)
    assert base.parse_retry_after(value) == expected
