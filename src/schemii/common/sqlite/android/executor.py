"""Signed ABI for one owner attachment. Slice 5 exposes control only.

The embedding process establishes the paired APK, native image and import
policy before Python starts. Nothing here selects storage or opens a database.
"""

from __future__ import annotations

from importlib import import_module
from importlib.machinery import BuiltinImporter, FrozenImporter
import os
from socket import socket
import sys
from typing import Any

from .protocol import Bootstrap
from .version import CONTRACT


class OwnerUnavailable(RuntimeError):
    """Do not forward loader or metadata diagnostics across the channel."""


def _require(valid: object) -> None:
    if not valid:
        raise OwnerUnavailable


def _isolated() -> None:
    flags = sys.flags
    _require(
        sys.platform == "android"
        and sys.implementation.name == "cpython"
        and sys.version_info[:2] == (3, 14)
        and flags.isolated
        and flags.no_site
        and flags.dont_write_bytecode
        and not sys.path
        and tuple(sys.meta_path) == (BuiltinImporter, FrozenImporter)
        and os.environ.get("PSYCOPG_IMPL") == "c"
    )


def _check_cache() -> None:
    # Closing sys.path is not sufficient if a previous import already placed
    # file-backed code in the module cache. Cython also makes in-memory modules.
    for module in tuple(sys.modules.values()):
        if getattr(module, "__file__", None):
            spec = getattr(module, "__spec__", None)
            _require(spec and spec.loader in (BuiltinImporter, FrozenImporter))


def _native_modules() -> None:
    for name in (
        "_sqlite3",
        "pydantic_core._pydantic_core",
        "psycopg_c.pq",
        "psycopg_c._psycopg",
    ):
        spec = sys.modules[name].__spec__
        _require(spec is not None and spec.loader is BuiltinImporter)


def _read_probe() -> None:
    import sqlite3

    from ..ddl.definitions import SQLiteDefinition
    from .reads import user_statement

    _require(hasattr(sqlite3.Connection, "deserialize"))
    definition = SQLiteDefinition.model_validate_json(
        b'{"ordinal":0,"kind":"table","name":"t","table_name":"t","sql":"CREATE TABLE t(i)"}'
    )
    _require(definition.table_name == "t")
    query = user_statement(
        dict(
            method="query", sql="SELECT ?", parameters=[["integer", "9007199254740993"]]
        )
    )
    _require(query.parameters == (9007199254740993,))


def _metadata_probe() -> None:
    from psycopg import pq

    # Exercise the linked libpq without opening a socket or reading credentials.
    _require(pq.__impl__ == "c" and pq.version() > 0)
    options = pq.Conninfo.parse(b"dbname=schemii_check")
    _require(any(o.keyword == b"dbname" and o.val == b"schemii_check" for o in options))


def attach(channel: socket, boot: Bootstrap, host: Any, /) -> Any:
    """Take the local stream once. The service retains the control until drain."""
    try:
        _isolated()
        _check_cache()
        _require(type(boot) is Bootstrap)
        control = import_module("sqlite_ipc.control")
        _require(control.V1 == CONTRACT)
        _read_probe()
        _metadata_probe()
        _check_cache()
        _native_modules()
        return control.Control(host, boot, channel)
    except BaseException:
        try:
            host.invalidate(host.epoch)
        finally:
            channel.close()
        raise OwnerUnavailable("SQLite owner attachment refused") from None
