"""Where a simplified handler parameter comes from, declared in ``Annotated``.

``Header``, ``Cookie`` and ``Query`` read one scalar (``str``, ``int``,
``float``, ``bool``, optionally ``| None``); ``Header`` and ``Query`` also read
``list[...]`` of one.  ``name`` is the name on the wire; omitted, it is the
parameter name, with ``_`` read as ``-`` for a header.  ``Form`` reads an
``application/x-www-form-urlencoded`` body into a dataclass.
"""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Header:
    """A request header field; matched case-insensitively."""
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Cookie:
    """A cookie from the ``Cookie`` header."""
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Query:
    """A query parameter under a name other than the parameter's."""
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Form:
    """The urlencoded form body, bound to the annotated dataclass."""
