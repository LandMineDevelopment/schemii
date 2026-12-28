"""Typed account records before and after assembling a transaction snapshot."""

from typing import TypedDict


class _UserFields(TypedDict):
    username: str
    display_name: str
    password_hash: str
    is_admin: bool
    disabled: bool


class AccountRow(_UserFields):
    user_id: str


class _UserRecord(_UserFields):
    id: str


class User(_UserRecord, total=False):
    # Only rows loaded from PostgreSQL retain their original account key.
    user_id: str


class RoleRow(TypedDict):
    id: str
    name: str
    capabilities: list[str]


class Role(RoleRow):
    user_ids: list[str]
    connections: list[dict[str, str | bool]]
    dashboards: list[dict[str, str | bool]]


class _Session(TypedDict):
    user_id: str
    expires_at: float


class _Attempt(TypedDict):
    attempts: int
    expires_at: float


class AuthState(TypedDict):
    users: dict[str, User]
    sessions: dict[str, _Session]
    roles: dict[str, Role]
    attempts: dict[str, _Attempt]
    audit: list[tuple[str | None, str, str | None]]
