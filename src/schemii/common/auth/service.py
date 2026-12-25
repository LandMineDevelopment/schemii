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
from .store import AuthStore

COOKIE = 'schemii_session'
PROVISIONER_ROLE_ID = 'role_application_provisioners'
BOOTSTRAP_PRODUCTS_ROLE_ID = 'role_bootstrap_products'
DIRECT_ROLE_PREFIX = 'role_personal_'
PRODUCT_CAPABILITIES = ('schemii:access', 'schemoo:access', 'schemer:access')
SCHEMER_AUTHOR = 'schemer:author'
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
    """Keep the existing grant shape on profiles that cannot grant row updates."""
    connections = [grant.copy() for grant in access['connections']]
    for grant in connections:
        if not is_working_id(grant['connection_id']):
            grant.pop('allow_row_updates', None)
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
        if grant['allow_authoring']:
            rights.add(('author', *key))
        if grant.get('allow_row_updates') is True:
            rights.add(('row_updates', *key))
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
        # Reuse the same-role check without another checkout or a file probe.
        def grants(state, actors):
            snapshot = _AuthReadSnapshot(self.enabled, state)
            return {actor: snapshot.authorized_connection_ids(actor, 'schemii') for actor in actors}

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

    @classmethod
    def lock_authoring_grant(cls, cursor, user_id, connection_id, product, *, row_updates=False):
        """Keep one qualifying account, membership, role and managed grant locked."""
        query, parameters = cls._authoring_grant_query(user_id, product)
        lock = ' LIMIT 1 FOR SHARE'
        if row_updates:
            if product != 'schemii' or not is_working_id(connection_id):
                return False
            # Skip an in-flight revocation. A different qualifying role may
            # still grant this edit, even when a read-only role sorts first.
            query += ' AND g.allow_row_updates'
            lock += ' SKIP LOCKED'
        cursor.execute('SELECT 1' + query + ' AND g.connection_id=%s' + lock,
                       (*parameters, connection_id))
        return cursor.fetchone() is not None

    def connection_access(self, user_id, connection_id, product):
        """Resolve one unambiguous managed profile with all rights on the same role."""
        if self.store.factory:
            query, parameters = self._authoring_grant_query(user_id, product)
            rows = self.store.query(
                'SELECT g.role_id,g.owner_id,g.connection_id' + query + ' AND g.connection_id=%s',
                (*parameters, connection_id),
            )
        else:
            rows = [
                dict(role_id=role_id, owner_id=grant['owner_id'], connection_id=connection_id)
                for role_id, grant in self.read_snapshot().authoring_grants(user_id, product)
                if grant['connection_id'] == connection_id
            ]
        owners = {row['owner_id'] for row in rows}
        if len(owners) > 1: raise HTTPException(409, 'Conflicting database identities are assigned by roles')
        return sorted(rows, key=lambda row: row['role_id'])[0] if rows else None

    def authorized_connection_ids(self, user_id, product):
        """Managed picker IDs only. Execution always rechecks the individual grant."""
        if not self.store.factory:
            return self.read_snapshot().authorized_connection_ids(user_id, product)
        query, parameters = self._authoring_grant_query(user_id, product)
        rows = self.store.query('SELECT DISTINCT g.connection_id' + query, parameters)
        return {row['connection_id'] for row in rows}

    @staticmethod
    def _authoring_grant_query(user_id, product):
        """Require the grant and every product right on the same role."""
        capability = f'{product}:access'
        if capability not in PRODUCT_CAPABILITIES:
            raise ValueError('Unknown product')
        parameters = [user_id, SCHEMII_CONNECTION_OWNER_ID, capability]
        query = """
            FROM metadata.auth_role_connections g
            JOIN metadata.auth_roles r ON r.id=g.role_id
            JOIN metadata.auth_user_roles ur ON ur.role_id=r.id
            JOIN metadata.auth_accounts a ON a.user_id=ur.user_id
            WHERE ur.user_id=%s AND NOT a.disabled AND g.owner_id=%s
              AND g.allow_authoring AND r.capabilities ? %s
        """
        if product == 'schemer':
            query += ' AND r.capabilities ? %s'
            parameters.append(SCHEMER_AUTHOR)
        return query, tuple(parameters)

    def _grants(self, user_id, key):
        if self.store.factory:
            table={'connections':'auth_role_connections','dashboards':'auth_role_dashboards'}[key]
            owner_field = 'owner_id' if key == 'connections' else 'connection_owner_id'
            return self.store.query('SELECT g.* FROM metadata.'+table+' g JOIN metadata.auth_user_roles ur ON ur.role_id=g.role_id JOIN metadata.auth_accounts a ON a.user_id=ur.user_id WHERE ur.user_id=%s AND NOT a.disabled AND g.'+owner_field+'=%s',(user_id,SCHEMII_CONNECTION_OWNER_ID))
        with self.store.transaction() as state:
            return _AuthReadSnapshot(self.enabled, state)._grants(user_id, key)

    def connection_grants(self, user_id): return self._grants(user_id, 'connections')
    def dashboard_grants(self, user_id): return self._grants(user_id, 'dashboards')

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
        direct = getattr(data, 'direct_access', None)
        direct_access = direct.model_dump() if direct is not None else None
        hashed = password_hash(data.password)
        with grant_transaction(self.store, review.budget) as state:
            setup = setup_token is not None
            if not setup:
                review.check_account(state, actor, direct_access, data=data)
            if setup and (state['users'] or not self.setup_token or not hmac.compare_digest(setup_token,self.setup_token)):
                raise HTTPException(403,'Account setup is unavailable or token is invalid')
            username = data.username.casefold()
            if any(u['username'] == username for u in state['users'].values()): raise HTTPException(409,'Username already exists')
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
        capability = f'{product}:access'
        if capability not in PRODUCT_CAPABILITIES:
            raise ValueError('Unknown product')
        if not self.user(user_id):
            return
        for role in self._user_roles.get(user_id, ()):
            if capability not in role['capabilities']:
                continue
            if product == 'schemer' and SCHEMER_AUTHOR not in role['capabilities']:
                continue
            for grant in role['connections']:
                if grant['owner_id'] == SCHEMII_CONNECTION_OWNER_ID and grant['allow_authoring']:
                    yield role['id'], grant

    def _grants(self, user_id, key):
        if not self.user(user_id):
            return []
        owner_field = 'owner_id' if key == 'connections' else 'connection_owner_id'
        return [{**grant, 'role_id': role['id']} for role in self._user_roles.get(user_id, ())
                for grant in role[key] if grant[owner_field] == SCHEMII_CONNECTION_OWNER_ID]

    def connection_grants(self, user_id):
        return self._grants(user_id, 'connections')

    def dashboard_grants(self, user_id):
        return self._grants(user_id, 'dashboards')
