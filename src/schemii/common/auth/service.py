"""Password sessions and explicit, revocable role grants."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
import secrets
from uuid import uuid4

from fastapi import HTTPException

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_file_id, is_working_id
from schemii.common.backends.budgets import ReadBudget
from . import sessions
from .sessions import public_user, SESSION_SECONDS as SESSION_SECONDS
from .store import (AuthStore, FILE_FLAGS, PRODUCT_CAPABILITIES, SCHEMER_AUTHOR,
                    WORKING_FLAGS, authoring_query, memory_authoring_grants)

COOKIE = 'schemii_session'
PROVISIONER_ROLE_ID = 'role_application_provisioners'
BOOTSTRAP_PRODUCTS_ROLE_ID = 'role_bootstrap_products'
DIRECT_ROLE_PREFIX = 'role_personal_'
PROVISION_CAPABILITY = 'accounts:provision'
_CAPABILITIES_QUERY = """
    SELECT r.capabilities FROM metadata.auth_roles r
    JOIN metadata.auth_user_roles ur ON ur.role_id=r.id
    JOIN metadata.auth_accounts a ON a.user_id=ur.user_id
    WHERE ur.user_id=%s AND NOT a.disabled
"""


def password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return salt.hex() + ':' + digest.hex()


def password_matches(password, stored):
    salt, expected = stored.split(':')
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return hmac.compare_digest(actual.hex(), expected)


def direct_role_id(user_id):
    return DIRECT_ROLE_PREFIX + user_id


def public_access(access):
    """Keep PostgreSQL's existing shape. Expose only applicable file permissions."""
    connections = [grant.copy() for grant in access['connections']]
    for grant in connections:
        key = grant['connection_id']
        for flag in FILE_FLAGS:
            if not is_file_id(key) or (flag in WORKING_FLAGS and not is_working_id(key)):
                grant.pop(flag, None)
            else:
                grant.setdefault(flag, False)
    return {**access, 'connections': connections}


def account_grants(state, user_id, memberships):
    """Use the same editable grants for account listings and optimistic checks."""
    direct = state['roles'].get(direct_role_id(user_id))
    return {
        'role_ids': [role['id'] for role in memberships if role['id'] != PROVISIONER_ROLE_ID
                     and not role['id'].startswith(DIRECT_ROLE_PREFIX)],
        'direct_access': public_access({key: direct[key] if direct else []
                                       for key in ('capabilities', 'connections', 'dashboards')}),
    }


def assign_direct_access(state, user_id, username, access):
    """Reuse the role authorization path for permissions assigned to one person."""
    role_id = direct_role_id(user_id)
    if not any(access[key] for key in ('capabilities','connections','dashboards')):
        state['roles'].pop(role_id, None)
        return
    state['roles'][role_id] = dict(id=role_id, name=f'Direct access: {username}',
        capabilities=access['capabilities'], user_ids=[user_id],
        connections=access['connections'], dashboards=access['dashboards'])


def has_managed_files(access):
    return any(is_file_id(g['connection_id'])
               for key in ('connections', 'dashboards') for g in access[key])


def role_rights(role, *, include_members=True):
    """Compare permissions independent of database row order, including optional rights."""
    rights: set[tuple[str, ...]] = {('capability', c) for c in role['capabilities']}
    if include_members:
        rights.update(('member', member) for member in role.get('user_ids', ()))
    for grant in role['connections']:
        key = grant['owner_id'], grant['connection_id']
        rights.add(('connection', *key))
        rights.update((flag, *key) for flag in ('allow_authoring', *FILE_FLAGS) if grant.get(flag) is True)
    for grant in role['dashboards']:
        dashboard = (grant['owner_id'], grant['dashboard_id'],
                     grant['connection_owner_id'], grant['connection_id'])
        rights.add(('dashboard', *dashboard))
        for permission in ('can_export', 'can_drill'):
            if grant[permission]:
                rights.add((permission, *dashboard))
    return frozenset(rights)


def _check_expected_account(state, user_id, expected):
    if expected is None:
        return
    user = state['users'].get(user_id)
    memberships = (role for role in state['roles'].values() if user_id in role['user_ids'])
    grants = account_grants(state, user_id, memberships)
    if (user is None or user['display_name'] != expected.display_name
            or user['is_admin'] != expected.is_admin or user['disabled'] != expected.disabled
            or set(grants['role_ids']) != set(expected.role_ids)
            or role_rights(grants['direct_access']) != role_rights(expected.direct_access.model_dump())):
        raise HTTPException(409, 'Account changed. Reload the account and try again.')


def _reduces_direct_access(state, user_id, data, direct_access):
    """A direct revocation cannot also activate the account or add another role."""
    user = state['users'].get(user_id)
    direct = state['roles'].get(direct_role_id(user_id))
    if not user or not direct or (user['disabled'] and data.disabled is False):
        return False
    if data.is_admin and not user['is_admin']:
        return False
    if any(user_id not in state['roles'].get(key, {}).get('user_ids', ()) for key in data.role_ids or ()):
        return False
    return role_rights(dict(direct_access, user_ids=[user_id])) < role_rights(direct)


def _selected_roles(state, role_ids):
    selected = set(role_ids)
    if len(selected) != len(role_ids) or PROVISIONER_ROLE_ID in selected or any(
            role_id.startswith(DIRECT_ROLE_PREFIX) for role_id in selected):
        raise HTTPException(422, 'Invalid role selection')
    if selected - state['roles'].keys():
        raise HTTPException(422, 'Unknown role')
    return {key: state['roles'][key] for key in role_ids}


def _check_expected_roles(state, user_id, data):
    """Compare exactly the roles being joined, independent of their other members."""
    expected = getattr(data, 'expected_roles', None)
    if expected is None:
        return
    roles = state['roles']
    selected = set(data.role_ids or ())
    additions = {key for key in selected if key in roles and user_id not in roles[key]['user_ids']}
    if (selected - roles.keys() or len(expected) != len(additions)
            or {item.id for item in expected} != additions
            or any(roles[item.id]['name'] != item.name
                   or role_rights(roles[item.id], include_members=False) != role_rights(item.model_dump())
                   for item in expected)):
        raise HTTPException(409, 'Selected roles changed. Reload the roles and try again.')


def _file_memberships(selected, user_id):
    """Only joining a role conveys its grants. Retention and removal need no probe."""
    return {key: role_rights(role) for key, role in selected.items()
            if user_id not in role['user_ids'] and has_managed_files(role)}


@dataclass(frozen=True)
class AccountGrantReview:
    """Request-local evidence for a membership addition or a partial revocation."""
    memberships: dict[str, frozenset] = field(default_factory=dict)
    direct_reduction: bool = False
    budget: ReadBudget | None = None

    def check_account(self, state, actor, direct_access, user_id=None, data=None):
        _check_expected_roles(state, user_id, data)
        if self.memberships or (direct_access and has_managed_files(direct_access)):
            require_provisioner(state, actor)
        if self.direct_reduction and not _reduces_direct_access(state, user_id, data, direct_access):
            raise HTTPException(409, 'Direct access changed. Reload the account and try again.')


@contextmanager
def grant_transaction(store, budget: ReadBudget | None):
    """Check the clock and stop signal under lock, while rollback is still possible."""
    if budget:
        budget.check()
    with store.transaction(write=True) as state:
        if budget:
            budget.check()
        yield state
        if budget:
            budget.check()


def require_provisioner(state, actor):
    """Recheck the actor under the same identity lock without another checkout."""
    if PROVISION_CAPABILITY not in _AuthReadSnapshot(True, state).capabilities(actor):
        raise HTTPException(403, 'Administrator access required')


def assign_roles(state, user_id, role_ids, review):
    """Check even an empty review: a previously PostgreSQL-only role may have changed."""
    selected = _selected_roles(state, role_ids)
    if _file_memberships(selected, user_id) != review.memberships:
        raise HTTPException(409, 'Role access changed. Reload the account and try again.')
    for role_id, role in state['roles'].items():
        if role_id == PROVISIONER_ROLE_ID or role_id.startswith(DIRECT_ROLE_PREFIX):
            continue
        members = role['user_ids']
        if role_id in selected and user_id not in members:
            if len(members) >= 1000:
                raise HTTPException(409, f'Role “{role["name"]}” already has 1000 members')
            members.append(user_id)
        elif role_id not in selected and user_id in members:
            role['user_ids'] = [member for member in members if member != user_id]


class AuthService:
    def __init__(self, connection_factory=None, *, enabled=None, setup_token=None):
        if os.getenv('SCHEMII_AUTH_ENABLED', '0') not in {'0','1'}:
            raise ValueError('SCHEMII_AUTH_ENABLED must be 0 or 1')
        self.enabled = os.getenv('SCHEMII_AUTH_ENABLED', '0') == '1' if enabled is None else enabled
        self.store = AuthStore(connection_factory)
        token_file = os.getenv('SCHEMII_SETUP_TOKEN_FILE')
        self.setup_token = setup_token or (Path(token_file).read_text().strip() if token_file else os.getenv('SCHEMII_SETUP_TOKEN', ''))
        self._dummy_hash = password_hash(secrets.token_urlsafe(32))
        if self.store.factory and not self.enabled and not self.setup_required():
            raise ValueError('Existing accounts require SCHEMII_AUTH_ENABLED=1; refusing unauthenticated downgrade')
        if self.enabled and not self.setup_token and self.setup_required():
            raise ValueError('First account requires SCHEMII_SETUP_TOKEN_FILE')

    def watch_snapshot_grants(self, on_change):
        # Preserve each role grant, including when another role keeps the same file visible.
        def grants(state, actors):
            snapshot = _AuthReadSnapshot(self.enabled, state)
            return {actor: snapshot.authoring_grants(actor, 'schemii') for actor in actors}

        def changed(before, after):
            return on_change(lambda actors: grants(before, actors), lambda actors: grants(after, actors))

        self.store.on_grant_change = changed

    def setup_required(self):
        if self.store.factory:
            return not self.store.query("SELECT 1 FROM metadata.auth_accounts LIMIT 1")
        with self.store.lock:
            return not self.store.state["users"]

    def read_snapshot(self):
        """Read current account authority once for a bounded inventory request."""
        with self.store.transaction() as state:
            return _AuthReadSnapshot(self.enabled, state)

    def user(self, user_id):
        if self.store.factory:
            rows=self.store.query("SELECT a.user_id AS id,a.username,a.is_admin,a.disabled,u.display_name FROM metadata.auth_accounts a JOIN metadata.users u ON u.id=a.user_id WHERE a.user_id=%s AND NOT a.disabled",(user_id,))
            return public_user(rows[0]) if rows else None
        with self.store.lock:
            users = self.store.state["users"]
            assert isinstance(users, dict)
            user = users.get(user_id)
            return public_user(user) if user and not user["disabled"] else None

    def is_admin(self, user_id):
        if not self.enabled: return True
        return PROVISION_CAPABILITY in self.capabilities(user_id)

    def capabilities(self, user_id):
        if not self.enabled: return sorted((*PRODUCT_CAPABILITIES, SCHEMER_AUTHOR, PROVISION_CAPABILITY))
        if self.store.factory:
            rows=self.store.query(_CAPABILITIES_QUERY, (user_id,))
            return sorted({c for row in rows for c in row['capabilities']})
        return self.store.memory_capabilities(user_id)

    def has_capabilities(self, user_id, required):
        if self.store.factory:
            return bool(self.store.query(_CAPABILITIES_QUERY + ' AND r.capabilities ?& %s LIMIT 1',
                                         (user_id, list(required))))
        return any(set(required) <= set(r['capabilities']) for r in self.store.memory_actor_roles(user_id).values())

    @staticmethod
    def lock_capability(cursor, user_id, capability, *additional):
        """Hold one qualifying account membership through the caller's write."""
        cursor.execute(_CAPABILITIES_QUERY + ' AND r.capabilities ?& %s LIMIT 1 FOR SHARE',
                       (user_id, [capability, *additional]))
        return cursor.fetchone() is not None

    @staticmethod
    def lock_authoring_grant(cursor, user_id, connection_id, product, *, required=(), role_id=None):
        """Pin the account, membership, role and grant on the metadata writer."""
        if not connection_id:
            return None
        sql, params = authoring_query(user_id, product, connection_id=connection_id,
                                      required=required, role_id=role_id)
        # A working writer must fail closed if revocation is already in flight.
        lock = ' LIMIT 1 FOR SHARE OF a, ur, r, g'
        cursor.execute(sql + lock + (' SKIP LOCKED' if required else ''), params)
        return cursor.fetchone()

    def connection_access(self, user_id, connection_id, product, *, required=(), role_id=None):
        if not connection_id:
            return None
        rows = self.store.authoring_grants(user_id, product, connection_id=connection_id,
                                           required=required, role_id=role_id)
        return rows[0] if rows else None

    def authoring_grants(self, user_id, product):
        return ((row['role_id'], row) for row in self.store.authoring_grants(user_id, product))

    def authorized_connection_ids(self, user_id, product):
        return {grant['connection_id'] for _, grant in self.authoring_grants(user_id, product)}

    def dashboard_grants(self, user_id):
        if not self.store.factory:
            return self.read_snapshot().dashboard_grants(user_id)
        return self.store.query("""
            SELECT g.* FROM metadata.auth_role_dashboards g
            JOIN metadata.auth_user_roles ur ON ur.role_id=g.role_id
            JOIN metadata.auth_accounts a ON a.user_id=ur.user_id
            WHERE ur.user_id=%s AND NOT a.disabled AND g.connection_owner_id=%s
        """, (user_id, SCHEMII_CONNECTION_OWNER_ID))

    def resolve(self, token):
        return sessions.resolve_session(self.store, token, with_capabilities=False)

    def authorize_session(self, token):
        return sessions.resolve_session(self.store, token, with_capabilities=True)

    def status(self, token):
        if not self.enabled:
            return dict(enabled=False, setup_required=False, authenticated=True)
        if not token:
            return dict(enabled=True, setup_required=self.setup_required(), authenticated=False)
        return dict(enabled=True, **sessions.session_status(self.store, token))

    def review_account_grants(self, user_id, data, direct_access, budget=None):
        """Reject stale selections before probing targets that may no longer exist."""
        managed_files = bool(direct_access and has_managed_files(direct_access))
        can_reduce = user_id is not None and managed_files
        expected = getattr(data, 'expected', None)
        precheck = expected and direct_access and direct_access['connections']
        if not data.role_ids and not data.expected_roles and not can_reduce and not precheck:
            return AccountGrantReview(budget=budget if managed_files else None), []
        with self.store.transaction() as state:
            _check_expected_account(state, user_id, expected)
            _check_expected_roles(state, user_id, data)
            selected = _selected_roles(state, data.role_ids or [])
            memberships = _file_memberships(selected, user_id)
            reduction = can_reduce and _reduces_direct_access(state, user_id, data, direct_access)
            review = AccountGrantReview(memberships, reduction, budget if managed_files or memberships else None)
            return review, [selected[key] for key in memberships]

    def create_user(self, data, actor=None, setup_token=None, *, review=None):
        review = review or AccountGrantReview()
        direct_access = data.direct_access.model_dump() if getattr(data, 'direct_access', None) is not None else None
        hashed = password_hash(data.password)
        with grant_transaction(self.store, review.budget) as state:
            setup = setup_token is not None
            if not setup:
                review.check_account(state, actor, direct_access, data=data)
            if setup and (state['users'] or not self.setup_token or not hmac.compare_digest(setup_token,self.setup_token)):
                raise HTTPException(403,'Account setup is unavailable or token is invalid')
            username = data.username.casefold()
            if any(u['username'] == username for u in state['users'].values()):
                raise ApiProblem(409, "username_taken", "Username already exists. Choose a different username.")
            user_id = 'user_local_prototype' if setup else 'user_' + uuid4().hex
            user = dict(id=user_id,username=username,display_name=data.display_name,password_hash=hashed,is_admin=True if setup else data.is_admin,disabled=False)
            state['users'][user_id] = user
            if user['is_admin']:
                provisioners = state['roles'].setdefault(PROVISIONER_ROLE_ID, dict(
                    id=PROVISIONER_ROLE_ID, name='Application provisioners',
                    capabilities=[PROVISION_CAPABILITY], user_ids=[], connections=[], dashboards=[]))
                provisioners['user_ids'].append(user_id)
            if setup:
                state['roles'][BOOTSTRAP_PRODUCTS_ROLE_ID] = dict(
                    id=BOOTSTRAP_PRODUCTS_ROLE_ID, name='Bootstrap product access',
                    capabilities=[*PRODUCT_CAPABILITIES, SCHEMER_AUTHOR],
                    user_ids=[user_id], connections=[], dashboards=[])
            else:
                assign_roles(state, user_id, getattr(data, 'role_ids', []), review)
                if direct_access is not None:
                    assign_direct_access(state, user_id, username, direct_access)
            state['audit'].append((actor or user_id,'account.create',user_id))
        return public_user(user)

    def login(self, username, password):
        token, identity = self.login_session(username, password)
        return token, identity.user

    def login_session(self, username, password):
        username = username.casefold()
        candidate = sessions.begin_login(self.store, username)
        # Always do password work, including for missing and disabled accounts,
        # without holding a connection, admission permit or identity lock.
        stored = candidate["password_hash"] if candidate else self._dummy_hash
        if password_matches(password, stored) and candidate:
            token = secrets.token_urlsafe(32)
            identity = sessions.finish_login(self.store, username, candidate, token)
            if identity:
                return token, identity
        raise ApiProblem(401, "invalid_credentials",
                         "Incorrect username or password. Check both fields and try again.")

    def logout(self, token):
        sessions.logout(self.store, token)

    def update_user(self, user_id, data, actor, *, review=None):
        review = review or AccountGrantReview()
        updates = data.model_dump(exclude_unset=True, exclude={'expected', 'expected_roles', 'role_ids', 'direct_access'})
        role_ids = data.role_ids
        direct_access = data.direct_access.model_dump() if data.direct_access is not None else None
        if 'password' in updates: updates['password_hash'] = password_hash(updates.pop('password'))
        with grant_transaction(self.store, review.budget) as state:
            _check_expected_account(state, user_id, data.expected)
            user = state['users'].get(user_id)
            if user is None: raise HTTPException(404,'Account not found')
            review.check_account(state, actor, direct_access, user_id, data)
            next_user = {**user,**updates}
            if user['is_admin'] and not user['disabled'] and (next_user['disabled'] or not next_user['is_admin']):
                if not any(u['id'] != user_id and u['is_admin'] and not u['disabled'] for u in state['users'].values()):
                    raise HTTPException(409,'Keep at least one active administrator')
            state['users'][user_id] = next_user
            provisioners = state['roles'].get(PROVISIONER_ROLE_ID)
            if next_user['is_admin'] and provisioners is None:
                provisioners = state['roles'][PROVISIONER_ROLE_ID] = dict(
                    id=PROVISIONER_ROLE_ID, name='Application provisioners',
                    capabilities=[PROVISION_CAPABILITY], user_ids=[], connections=[], dashboards=[])
            if provisioners:
                provisioners['user_ids'] = [member for member in provisioners['user_ids'] if member != user_id]
                if next_user['is_admin']: provisioners['user_ids'].append(user_id)
            if next_user['disabled'] or 'password_hash' in updates:
                state['sessions'] = {key:s for key,s in state['sessions'].items() if s['user_id'] != user_id}
            if role_ids is not None:
                assign_roles(state, user_id, role_ids, review)
            if direct_access is not None:
                assign_direct_access(state, user_id, user['username'], direct_access)
            state['audit'].append((actor,'account.update',user_id))
        return public_user(next_user)

    def delete_user(self, user_id, actor):
        """Remove sign-in and grants while preserving the person's owned work."""
        with self.store.transaction(write=True) as state:
            user = state['users'].get(user_id)
            if user is None:
                raise HTTPException(404, 'Account not found')
            if user['is_admin'] and not user['disabled'] and not any(
                    other['id'] != user_id and other['is_admin'] and not other['disabled']
                    for other in state['users'].values()):
                raise HTTPException(409, 'Keep at least one active administrator')
            del state['users'][user_id]
            state['roles'].pop(direct_role_id(user_id), None)
            state['sessions'] = {key: session for key, session in state['sessions'].items()
                                 if session['user_id'] != user_id}
            state['attempts'].pop(user['username'], None)
            for role in state['roles'].values():
                if user_id in role['user_ids']:
                    role['user_ids'] = [member for member in role['user_ids'] if member != user_id]
            state['audit'].append((actor, 'account.delete', user_id))

    def audit(self, actor, action, target):
        if self.store.factory:
            with self.store.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute('INSERT INTO metadata.auth_audit(actor_id,action,target_id) VALUES(%s,%s,%s)',(actor,action,target))
        else:
            with self.store.transaction(write=True) as state:
                state['audit'].append((actor,action,target))


class _AuthReadSnapshot:
    """Detached current authority, using the individual memory-read policy."""

    def __init__(self, enabled, state):
        self.enabled = enabled
        self.users = state['users']
        self.roles = state['roles']
        self.active_user_ids = tuple(user_id for user_id, user in self.users.items() if not user['disabled'])
        self._user_roles: dict[str, list[dict]] = {}
        for role in self.roles.values():
            for user_id in role['user_ids']:
                self._user_roles.setdefault(user_id, []).append(role)

    def user(self, user_id):
        user = self.users.get(user_id)
        return public_user(user) if user and not user['disabled'] else None

    def capabilities(self, user_id):
        if not self.enabled:
            return sorted((*PRODUCT_CAPABILITIES, SCHEMER_AUTHOR, PROVISION_CAPABILITY))
        if not self.user(user_id):
            return []
        return sorted({capability for role in self._user_roles.get(user_id, ())
                       for capability in role['capabilities']})

    def authorized_connection_ids(self, user_id, product):
        return {grant['connection_id'] for _, grant in self.authoring_grants(user_id, product)}

    def has_capabilities(self, user_id, required):
        return bool(self.user(user_id)) and any(
            set(required) <= set(r['capabilities']) for r in self._user_roles.get(user_id, ()))

    def authoring_grants(self, user_id, product):
        if self.user(user_id):
            for row in memory_authoring_grants(self._user_roles.get(user_id, ()), product):
                yield row['role_id'], row

    def dashboard_grants(self, user_id):
        if not self.user(user_id):
            return []
        return [{**grant, 'role_id': role['id']} for role in self._user_roles.get(user_id, ())
                for grant in role['dashboards'] if grant['connection_owner_id'] == SCHEMII_CONNECTION_OWNER_ID]
