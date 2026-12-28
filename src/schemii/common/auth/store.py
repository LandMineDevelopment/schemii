"""Transactional account storage; PostgreSQL is authoritative on every request."""
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from threading import Event, Lock, RLock
from typing import Literal
from weakref import WeakValueDictionary
import hashlib
import json
import time

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_file_id, is_working_id
from schemii.common.connections.operations import GrantLifetime, TargetPermissions
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.metadata.database import MetadataConnectionFactory

from .versions import advance_versions
from .records import AccountRow, AuthState, Role, RoleRow, User

PRODUCT_CAPABILITIES = ('schemii:access', 'schemoo:access', 'schemer:access')
SCHEMER_AUTHOR = 'schemer:author'
WORKING_FLAGS = ('allow_row_updates', 'allow_schema_changes', 'allow_schema_apply', 'allow_import', 'allow_ai_write')
FILE_FLAGS = ('allow_analytics', 'allow_ai', *WORKING_FLAGS)
_GRANT_TABLES: tuple[tuple[Literal["connections", "dashboards"], str, tuple[str, ...]], ...] = (
    ("connections", "auth_role_connections", ("connection_id", "owner_id", "allow_authoring", *FILE_FLAGS)),
    ("dashboards", "auth_role_dashboards", (
        "dashboard_id", "owner_id", "connection_id", "connection_owner_id", "can_export", "can_drill",
    )),
)


def _authoring_capabilities(product, connection_id, required):
    access = f'{product}:access'
    if access not in PRODUCT_CAPABILITIES or not set(required) <= set(FILE_FLAGS):
        raise ValueError('Unknown product or grant')
    if set(required).intersection(WORKING_FLAGS) and (
            product != 'schemii' or not connection_id or not is_working_id(connection_id)):
        raise ValueError('Working writes require a Schemii working copy')
    return [access, SCHEMER_AUTHOR] if product == 'schemer' else [access]


def _grant_priority(product, required):
    if product == 'schemer':
        return ('allow_ai',)
    # A saved schema review pins its role. Prefer one that can also apply it.
    if 'allow_schema_changes' in required:
        return ('allow_schema_apply', 'allow_ai_write', 'allow_row_updates')
    return ('allow_row_updates',)


def authoring_order(product, required=()):
    """Use the same eligible role for placement and the report's source read."""
    return ', '.join([*(f'g.{flag} DESC' for flag in _grant_priority(product, required)), 'g.role_id'])


def authoring_query(user_id, product, *, connection_id=None, required=(), role_id=None):
    """One membership must convey the product, source and all operation rights."""
    capabilities = _authoring_capabilities(product, connection_id, required)
    params = [user_id, SCHEMII_CONNECTION_OWNER_ID, capabilities]
    sql = """
        SELECT g.*, metadata.grant_revision(a.user_id, g.connection_id) AS grant_revision
        FROM metadata.auth_role_connections g
        JOIN metadata.auth_roles r ON r.id=g.role_id
        JOIN metadata.auth_user_roles ur ON ur.role_id=r.id
        JOIN metadata.auth_accounts a ON a.user_id=ur.user_id
        WHERE ur.user_id=%s AND NOT a.disabled AND g.owner_id=%s
          AND g.allow_authoring AND r.capabilities ?& %s
    """
    if product != 'schemii' and 'allow_analytics' not in required:
        sql += " AND (g.connection_id ~ '^pg_' OR g.allow_analytics)"
    if connection_id is not None:
        sql += ' AND g.connection_id=%s'
        params.append(connection_id)
    if role_id is not None:
        sql += ' AND g.role_id=%s'
        params.append(role_id)
    sql += ''.join(' AND g.' + key for key in FILE_FLAGS if key in required)
    return sql + ' ORDER BY ' + authoring_order(product, required), tuple(params)


def memory_authoring_grants(roles, product, *, connection_id=None, required=(), role_id=None):
    capabilities = set(_authoring_capabilities(product, connection_id, required))
    rows = []
    for role in roles:
        if role_id is not None and role['id'] != role_id:
            continue
        if not capabilities.issubset(role['capabilities']):
            continue
        for grant in role['connections']:
            key = grant['connection_id']
            if connection_id is not None and key != connection_id:
                continue
            if grant['owner_id'] != SCHEMII_CONNECTION_OWNER_ID or grant['allow_authoring'] is not True:
                continue
            if product != 'schemii' and is_file_id(key) and grant.get('allow_analytics') is not True:
                continue
            if all(grant.get(flag) is True for flag in required):
                rows.append(dict(grant, role_id=role['id']))
    priority = _grant_priority(product, required)
    return sorted(rows, key=lambda row: (tuple(row.get(flag) is not True for flag in priority), row['role_id']))


def _report_grants(roles, dashboard_id):
    grants = []
    for role in roles:
        for grant in role["dashboards"]:
            if (grant["dashboard_id"] != dashboard_id
                    or grant["connection_owner_id"] != SCHEMII_CONNECTION_OWNER_ID):
                continue
            source = next((c for c in role["connections"]
                           if c["connection_id"] == grant["connection_id"]
                           and c["owner_id"] == grant["connection_owner_id"]
                           and (not is_file_id(c["connection_id"]) or c.get("allow_analytics") is True)), None)
            grants.append({
                **grant, "role_id": role["id"], "has_access": "schemer:access" in role["capabilities"],
                "connected": source is not None,
                "source_grant": dict(source, role_id=role["id"]) if source else None,
            })
    return grants


def _grant_key(permissions, report=None):
    permissions = permissions.role_rights()
    return permissions if report is None else (
        permissions, report['owner_id'], report['can_export'], report['can_drill'])


def _grants(state, actor, product, key, dashboard_id):
    user = state['users'].get(actor)
    if not user or user['disabled']:
        return set()
    roles = [role for role in state['roles'].values() if actor in role['user_ids']]
    if dashboard_id is not None:
        return {
            _grant_key(TargetPermissions.from_grant(key, row['source_grant'], report_only=True), row)
            for row in _report_grants(roles, dashboard_id)
            if row['connection_id'] == key and row['has_access'] and row['connected']
        }
    grants = {TargetPermissions.from_grant(key, row).role_rights()
              for row in memory_authoring_grants(roles, product, connection_id=key)}
    required = set(_authoring_capabilities(product, key, ()))
    if any(required.issubset(role['capabilities']) for role in roles):
        grants.add(TargetPermissions())
    return grants


class _GrantHistory:
    """Only retained evidence and in-flight checks keep this source alive."""

    def __init__(self):
        self.versions: defaultdict[object, Event] = defaultdict(Event)

    def advance(self, before, after):
        # A previous removal is committed even if its callback hasn't run yet.
        # Fence it before a new writer can restore the same grant.
        for key in self.versions.keys() - before:
            self.versions[key].set()
        # Share signals with in-flight lookups only for previously visible grants.
        self.versions = defaultdict(Event, {key: self.versions[key] for key in before})
        return [self.versions[key] for key in before - after]


def _lock_identity(cursor):
    # Account edits, setup, session issuance and revocation must serialize together.
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (0x53434841555448,))


class AuthStore:
    def __init__(self, connection_factory=None):
        self.factory = connection_factory
        self.on_grant_change = None
        self._observed: WeakValueDictionary[tuple[str, str, str, str | None], _GrantHistory] = WeakValueDictionary()
        self._observed_lock = Lock()
        self.lock = RLock()
        self.state: AuthState = {"users": {}, "sessions": {}, "roles": {}, "attempts": {}, "audit": []}
        self.user_ids_by_name: dict[str, str] = {}
        self._role_ids_by_user: dict[str, list[str]] | None = None
        self._expiry_after = {"auth_sessions": "", "auth_login_attempts": ""}

    def observe_grants(self, actor, product, key, dashboard_id=None):
        """Start before resolving authority. Never cache a decision or session."""
        with self._observed_lock:
            history = self._observed.setdefault((actor, product, key, dashboard_id), _GrantHistory())
            versions = history.versions

        def bind(permissions, report=None):
            grant = _grant_key(permissions, report)
            with self._observed_lock:
                version = versions[grant]
                current = history.versions[grant]
            if current is not version or version.is_set():
                raise ConnectionNotFoundError("Connection access changed")
            return replace(permissions, lifetime=GrantLifetime(history, version))

        return bind

    def _grant_change(self, before, after):
        if before["roles"] == after["roles"] and before["users"] == after["users"]:
            return None
        with self._observed_lock:
            observed = list(self._observed.items())
        lost = []
        for source, history in observed:
            previous, current = _grants(before, *source), _grants(after, *source)
            with self._observed_lock:
                lost.extend(history.advance(previous, current))
        notify = self.on_grant_change(before, after) if self.on_grant_change is not None else None

        def committed():
            # An aborted removal must leave every live reader intact.
            for version in lost:
                version.set()
            if notify:
                notify()

        return committed if lost else notify

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[AuthState]:
        if self.factory is None:
            with self.lock:
                state = deepcopy(self.state)
                yield state
                if write:
                    # Secondary keys on the memory store, published under the same
                    # lock as the records. Never store a resolved session or rights.
                    user_ids_by_name = {u["username"]: key for key, u in state["users"].items()}
                    memberships: dict[str, list[str]] = {}
                    for key, role in state["roles"].items():
                        for member in role["user_ids"]:
                            memberships.setdefault(member, []).append(key)
                    committed = self._grant_change(self.state, state)
                    self.user_ids_by_name = user_ids_by_name
                    self._role_ids_by_user = memberships
                    self.state = state
                    if committed:
                        committed()
            return
        with self.factory() as connection:
            with connection.cursor() as cursor:
                # Serialize identity mutations (including bootstrap and last-admin checks).
                if write:
                    _lock_identity(cursor)
                else:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SELECT a.*, u.display_name FROM metadata.auth_accounts a JOIN metadata.users u ON u.id=a.user_id")
                account: AccountRow
                users: dict[str, User] = {}
                for account in cursor.fetchall():
                    users[account['user_id']] = {**account, 'id': account['user_id']}
                cursor.execute("SELECT * FROM metadata.auth_sessions WHERE expires_at > extract(epoch from now())")
                sessions = {r['token_hash']: r for r in cursor.fetchall()}
                cursor.execute("SELECT * FROM metadata.auth_roles ORDER BY name")
                role_row: RoleRow
                roles: dict[str, Role] = {}
                for role_row in cursor.fetchall():
                    roles[role_row['id']] = {**role_row, 'user_ids': [], 'connections': [], 'dashboards': []}
                cursor.execute("SELECT * FROM metadata.auth_user_roles")
                for row in cursor.fetchall(): roles[row['role_id']]['user_ids'].append(row['user_id'])
                for collection, table, _ in _GRANT_TABLES:
                    cursor.execute('SELECT * FROM metadata.' + table)
                    for row in cursor.fetchall():
                        role_id = row.pop('role_id')
                        roles[role_id][collection].append(row)
                cursor.execute('SELECT * FROM metadata.auth_login_attempts WHERE expires_at > extract(epoch from now())')
                attempts = {r['username']: r for r in cursor.fetchall()}
                state = {'users': users, 'sessions': sessions, 'roles': roles, 'attempts': attempts, 'audit': []}
                if not write:
                    yield state
                    return
                before = deepcopy(state)
                yield state
                for user in state['users'].values():
                    if user == before['users'].get(user['id']): continue
                    cursor.execute("INSERT INTO metadata.users(id,display_name) VALUES(%s,%s) ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name", (user['id'], user['display_name']))
                    cursor.execute("INSERT INTO metadata.auth_accounts(user_id,username,password_hash,is_admin,disabled) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,password_hash=excluded.password_hash,is_admin=excluded.is_admin,disabled=excluded.disabled", tuple(user[k] for k in ('id','username','password_hash','is_admin','disabled')))
                for user_id in before['users'].keys() - state['users'].keys():
                    # Preserve metadata.users and owned work; dependent sign-in grants cascade.
                    cursor.execute('DELETE FROM metadata.auth_accounts WHERE user_id=%s',(user_id,))
                for username in before['attempts'].keys() - state['attempts'].keys():
                    cursor.execute('DELETE FROM metadata.auth_login_attempts WHERE username=%s',(username,))
                for username, attempt in state['attempts'].items():
                    if attempt != before['attempts'].get(username):
                        cursor.execute('INSERT INTO metadata.auth_login_attempts VALUES(%s,%s,%s) ON CONFLICT(username) DO UPDATE SET attempts=excluded.attempts,expires_at=excluded.expires_at',(username,attempt['attempts'],attempt['expires_at']))
                for token in before['sessions'].keys() - state['sessions'].keys():
                    cursor.execute('DELETE FROM metadata.auth_sessions WHERE token_hash=%s',(token,))
                cursor.execute('DELETE FROM metadata.auth_sessions WHERE expires_at <= extract(epoch from now())')
                cursor.execute('DELETE FROM metadata.auth_login_attempts WHERE expires_at <= extract(epoch from now())')
                for token, session in state['sessions'].items():
                    if token not in before['sessions']:
                        cursor.execute('INSERT INTO metadata.auth_sessions VALUES(%s,%s,%s)', (token,session['user_id'],session['expires_at']))
                for role_id in before['roles'].keys() - state['roles'].keys():
                    cursor.execute('DELETE FROM metadata.auth_roles WHERE id=%s',(role_id,))
                for role in state['roles'].values():
                    if role == before['roles'].get(role['id']): continue
                    previous = before['roles'].get(role['id'])
                    if previous:
                        if (role['name'],role['capabilities']) != (previous['name'],previous['capabilities']):
                            cursor.execute('UPDATE metadata.auth_roles SET name=%s,capabilities=%s::jsonb WHERE id=%s',
                                           (role['name'],json.dumps(role['capabilities']),role['id']))
                    else:
                        cursor.execute('INSERT INTO metadata.auth_roles VALUES(%s,%s,%s::jsonb)',
                                       (role['id'],role['name'],json.dumps(role['capabilities'])))
                    for user_id in set(previous['user_ids']) - set(role['user_ids']) if previous else ():
                        cursor.execute('DELETE FROM metadata.auth_user_roles WHERE role_id=%s AND user_id=%s',(role['id'],user_id))
                    for user_id in set(role['user_ids']) - set(previous['user_ids'] if previous else []):
                        cursor.execute('INSERT INTO metadata.auth_user_roles(user_id,role_id) VALUES(%s,%s)',(user_id,role['id']))
                    for collection, table, columns in _GRANT_TABLES:
                        if previous and role[collection] == previous[collection]:
                            continue
                        cursor.execute('DELETE FROM metadata.'+table+' WHERE role_id=%s',(role['id'],))
                        names = ','.join(('role_id', *columns))
                        placeholders = ','.join(['%s'] * (len(columns) + 1))
                        for grant in role[collection]:
                            cursor.execute(
                                f'INSERT INTO metadata.{table} ({names}) VALUES ({placeholders})',
                                (role['id'], *(grant[column] for column in columns)),
                            )
                for audit in state['audit']:
                    cursor.execute('INSERT INTO metadata.auth_audit(actor_id,action,target_id) VALUES(%s,%s,%s)',audit)
                # The identity writer still owns the advisory lock here. The
                # previous grants are committed; the replacement can roll back.
                advance_versions(cursor, before, state)
                committed = self._grant_change(before, state)
        if committed:
            committed()

    @contextmanager
    def session_writer(self):
        """Open a short identity write without materializing the account inventory."""
        with self.factory() as connection, connection.cursor() as cursor:
            _lock_identity(cursor)
            yield cursor

    def prune_expired(self, cursor):
        """Advance a bounded sweep under the writer lock. Neither expiry column is indexed.

        The two primary-key bookmarks only affect reclamation. Expiry is always
        checked on use, including after a restart or a rolled-back sweep.
        """
        for table, key in (("auth_sessions", "token_hash"), ("auth_login_attempts", "username")):
            cursor.execute(f"""
                WITH batch AS MATERIALIZED (
                    SELECT {key}, expires_at FROM metadata.{table}
                    WHERE {key} > %s ORDER BY {key} LIMIT 16
                ), expired AS (
                    DELETE FROM metadata.{table}
                    WHERE {key} = ANY(ARRAY(
                        SELECT {key} FROM batch WHERE expires_at <= extract(epoch FROM now())
                    ))
                )
                SELECT CASE WHEN count(*) = 16 THEN max({key}) ELSE '' END AS bookmark
                FROM batch
            """, (self._expiry_after[table],))
            self._expiry_after[table] = cursor.fetchone()["bookmark"]

    def _memory_roles_for(self, actor):
        """Read under the writer lock. The index and role records commit together."""
        roles = self.state["roles"]
        if self._role_ids_by_user is None:
            # Directly seeded initial state has no index until its first write.
            for key, role in roles.items():
                if actor in role["user_ids"]:
                    yield key, role
            return
        for key in self._role_ids_by_user.get(actor, ()):
            yield key, roles[key]

    def memory_capabilities(self, actor):
        with self.lock:
            user = self.state["users"].get(actor)
            if not user or user["disabled"]:
                return []
            return sorted({capability for _, role in self._memory_roles_for(actor)
                           for capability in role["capabilities"]})

    def memory_actor_roles(self, actor):
        """Read only the active actor's rights, without copying other members or sessions."""
        with self.lock:
            user = self.state["users"].get(actor)
            if not user or user["disabled"]:
                return {}
            return {
                role_id: {key: deepcopy(role[key]) for key in ("capabilities", "connections", "dashboards")}
                for role_id, role in self._memory_roles_for(actor)
            }

    def authoring_grants(self, actor, product, *, connection_id=None, required=(), role_id=None):
        filters = dict(connection_id=connection_id, required=required, role_id=role_id)
        if self.factory:
            sql, params = authoring_query(actor, product, **filters)
            return self.query(sql + (' LIMIT 1' if connection_id is not None else ''), params)
        with self.lock:
            user = self.state["users"].get(actor)
            if not user or user["disabled"]:
                return []
            roles = (role for _, role in self._memory_roles_for(actor))
            return memory_authoring_grants(roles, product, **filters)

    def memory_report_grants(self, actor, token, dashboard_id):
        # Read under the writer lock without cloning the whole account inventory.
        with self.lock:
            user = self.state["users"].get(actor)
            if not user or user["disabled"]:
                return None
            if token is not None:
                token_hash = hashlib.sha256(token.encode()).hexdigest()
                session = self.state["sessions"].get(token_hash)
                if not session or session["user_id"] != actor or session["expires_at"] <= time.time():
                    return None
            return _report_grants((role for _, role in self._memory_roles_for(actor)), dashboard_id)

    def query(self, sql, parameters=()):
        if isinstance(self.factory, MetadataConnectionFactory):
            return self.factory.query_auth(sql, parameters)
        with self.factory() as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql,parameters)
                return cursor.fetchall()
