"""Account/session and administrator role management endpoints."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
import os

from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetIdentity
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_file_id, is_working_id
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.routes import discovery_errors
from schemii.common.metadata.models import get_current_principal
from schemii.common.connections.file_http import SnapshotRequestBudget as SnapshotWriteBudget
from schemii.common.backends.budgets import ReadBudget
from .service import (COOKIE, SESSION_SECONDS, PROVISIONER_ROLE_ID, PROVISION_CAPABILITY, SCHEMER_AUTHOR,
                      DIRECT_ROLE_PREFIX, account_grants, grant_transaction, has_managed_files, password_matches, public_access, public_user,
                      require_provisioner, role_rights)
from .store import FILE_FLAGS, WORKING_FLAGS

router = APIRouter(prefix='/api/v1')


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')


class AccountCreate(Input):
    username: str = Field(min_length=3,max_length=64,pattern=r'^[a-zA-Z0-9_.@-]+$')
    display_name: str = Field(min_length=1,max_length=128)
    password: str = Field(min_length=12,max_length=256)
    is_admin: bool = False


class Setup(AccountCreate):
    setup_token: str = Field(min_length=1,max_length=512)


class Login(Input):
    username: str = Field(min_length=1,max_length=64)
    password: str = Field(min_length=1,max_length=256)


class PasswordChange(Input):
    current_password: str = Field(min_length=1,max_length=256)
    password: str = Field(min_length=12,max_length=256)


def _explicit_file_access(value, info):
    if is_file_id(info.data.get("connection_id", "")) and type(value) is not bool:
        raise ValueError("Managed file access requires an explicit boolean")
    return value


GrantFlag = Annotated[bool, BeforeValidator(_explicit_file_access)]


class ConnectionGrant(Input):
    connection_id: str
    owner_id: str
    allow_authoring: GrantFlag = False
    allow_row_updates: bool = Field(default=False, strict=True)
    allow_analytics: bool = Field(default=False, strict=True)
    allow_ai: bool = Field(default=False, strict=True)
    allow_ai_write: bool = Field(default=False, strict=True)
    allow_schema_changes: bool = Field(default=False, strict=True)
    allow_schema_apply: bool = Field(default=False, strict=True)
    allow_import: bool = Field(default=False, strict=True)


class DashboardGrant(Input):
    dashboard_id: str
    owner_id: str
    connection_id: str
    connection_owner_id: str
    can_export: GrantFlag = False
    can_drill: GrantFlag = False


Capabilities = Annotated[
    list[Literal['schemii:access','schemoo:access','schemer:access','schemer:author']], Field(max_length=4)
]
Connections = Annotated[list[ConnectionGrant], Field(max_length=1000)]
Dashboards = Annotated[list[DashboardGrant], Field(max_length=1000)]
MemberIds = Annotated[list[str], Field(max_length=1000)]


class ExpectedAccess(Input):
    capabilities: Capabilities
    connections: Connections
    dashboards: Dashboards


class ExpectedRole(ExpectedAccess):
    name: str = Field(min_length=1,max_length=128)
    user_ids: MemberIds


class ExpectedMembership(ExpectedAccess):
    id: str
    name: str = Field(min_length=1,max_length=128)


ExpectedRoles = Annotated[list[ExpectedMembership], Field(max_length=1000)]


class ExpectedAccount(Input):
    display_name: str = Field(min_length=1,max_length=128)
    is_admin: bool = Field(strict=True)
    disabled: bool = Field(strict=True)
    role_ids: MemberIds
    direct_access: ExpectedAccess


class RoleAccess(Input):
    capabilities: Capabilities = Field(default_factory=list)
    connections: Connections = Field(default_factory=list)
    dashboards: Dashboards = Field(default_factory=list)


class RoleInput(RoleAccess):
    name: str = Field(min_length=1,max_length=128)
    user_ids: MemberIds = Field(default_factory=list)


class RoleUpdate(RoleInput):
    expected: ExpectedRole | None = None


class AccountProvision(AccountCreate):
    role_ids: MemberIds = Field(default_factory=list)
    direct_access: RoleAccess = Field(default_factory=RoleAccess)
    expected_roles: ExpectedRoles | None = None


class AccountUpdate(Input):
    display_name: str | None = Field(default=None,min_length=1,max_length=128)
    password: str | None = Field(default=None,min_length=12,max_length=256)
    is_admin: bool | None = None
    disabled: bool | None = None
    role_ids: MemberIds | None = None
    direct_access: RoleAccess | None = None
    expected: ExpectedAccount | None = None
    expected_roles: ExpectedRoles | None = None


def auth(request): return request.app.state.auth


def me_document(user, capabilities):
    return {'user':user,'is_admin':PROVISION_CAPABILITY in capabilities,'capabilities':capabilities}


def set_cookie(response,token):
    response.set_cookie(COOKIE,token,max_age=SESSION_SECONDS,httponly=True,secure=True,samesite='lax',path='/')
    response.headers['Cache-Control']='no-store'


def admin(request: Request, principal=Depends(get_current_principal)):
    if not auth(request).enabled or not auth(request).is_admin(principal.user_id): raise HTTPException(403,'Administrator access required')
    return principal.user_id


@router.get('/auth/status')
def status(request: Request):
    return auth(request).status(request.cookies.get(COOKIE))


def sign_in(service, data, response):
    token, identity = service.login_session(data.username, data.password)
    set_cookie(response, token)
    return me_document(identity.user, identity.capabilities)


@router.post('/auth/setup')
def setup(data: Setup,request: Request,response: Response):
    service=auth(request)
    if not service.enabled: raise HTTPException(403,'Authentication is disabled')
    service.create_user(data,setup_token=data.setup_token)
    return sign_in(service, data, response)


@router.post('/auth/login')
def login(data: Login,request: Request,response: Response):
    if not auth(request).enabled: raise HTTPException(403,'Authentication is disabled')
    return sign_in(auth(request), data, response)


@router.post('/auth/logout')
def logout(request: Request,response: Response):
    auth(request).logout(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE,path='/',secure=True,httponly=True,samesite='lax')
    return {'ok':True}


@router.get('/auth/me')
def me(request: Request,principal=Depends(get_current_principal)):
    service = auth(request)
    if service.enabled:
        identity = getattr(request.state, "session_identity", None)
        if not identity or identity.user["id"] != principal.user_id:
            raise HTTPException(401, "Sign in required")
        return me_document(identity.user, identity.capabilities)
    user = service.user(principal.user_id)
    if not user:
        user=dict(id=principal.user_id,username='local',display_name='Local user',is_admin=True,disabled=False)
    return me_document(user, service.capabilities(principal.user_id))


@router.post('/auth/change-password')
def change_password(data:PasswordChange,request:Request,principal=Depends(get_current_principal)):
    service=auth(request)
    with service.store.transaction(write=True) as state:
        user=state['users'].get(principal.user_id)
        if not user or not password_matches(data.current_password,user['password_hash']): raise HTTPException(403,'Current password is incorrect')
        # Keep check and mutation in one transaction to prevent concurrent password resets.
        from .service import password_hash
        user['password_hash']=password_hash(data.password)
        state['sessions']={k:s for k,s in state['sessions'].items() if s['user_id'] != principal.user_id}
        state['audit'].append((principal.user_id,'account.password',principal.user_id))
    return {'ok':True}


@router.get('/admin/accounts')
def accounts(request:Request,actor=Depends(admin)):
    with auth(request).store.transaction() as state:
        result=[]
        for user in state['users'].values():
            memberships=[role for role in state['roles'].values() if user['id'] in role['user_ids']]
            result.append({**public_user(user), **account_grants(state, user['id'], memberships),
                'effective_capabilities':sorted({capability for role in memberships for capability in role['capabilities']})})
        return result


@router.post('/admin/accounts',status_code=201)
def create_account(
    data: AccountProvision, request: Request, actor=Depends(admin), budget: SnapshotWriteBudget = None,
):
    if 'expected_roles' in data.model_fields_set and data.expected_roles is None:
        raise HTTPException(422, 'Expected roles cannot be null')
    with _validated_account(request, data, actor, budget=budget) as review:
        return auth(request).create_user(data, actor=actor, review=review)


@router.patch('/admin/accounts/{user_id}')
def update_account(
    user_id: str, data: AccountUpdate, request: Request, actor=Depends(admin),
    budget: SnapshotWriteBudget = None,
):
    if any(getattr(data, key) is None for key in data.model_fields_set): raise HTTPException(422,'Account fields cannot be null')
    # A full-form disable can leave unchanged direct grants untouched even offline.
    # The writer still compares the original access under the identity lock.
    expected = data.expected
    if (expected and not expected.disabled and data.disabled and data.direct_access is not None
            and role_rights(data.direct_access.model_dump()) == role_rights(expected.direct_access.model_dump())):
        data = data.model_copy(update={'direct_access': None})
    with _validated_account(request, data, actor, user_id, budget=budget) as review:
        return auth(request).update_user(user_id, data, actor, review=review)


@router.delete('/admin/accounts/{user_id}',status_code=204)
def delete_account(user_id:str,request:Request,actor=Depends(admin)):
    auth(request).delete_user(user_id,actor)


@router.get('/admin/roles')
def roles(request:Request,actor=Depends(admin)):
    with auth(request).store.transaction() as state:
        return [public_access(role) for role in state['roles'].values() if role['id'] != PROVISIONER_ROLE_ID
                and not role['id'].startswith(DIRECT_ROLE_PREFIX)]


def _grant_guard(request, budget):
    if budget:
        return request.app.state.services.connections.snapshots.grant_guard(
            deadline=budget.deadline, cancel=budget.cancel,
        )
    return nullcontext()


@contextmanager
def _validated_account(
    request: Request, data: AccountProvision | AccountUpdate, actor: str, user_id=None, *, budget=None,
):
    """Release the metadata read before probing. The writer compares the reviewed roles."""
    direct = data.direct_access.model_dump() if data.direct_access is not None else None
    review, roles = auth(request).review_account_grants(user_id, data, direct, budget or ReadBudget.start())
    with discovery_errors(for_grant=True), _grant_guard(request, review.budget):
        targets: dict[str, TargetIdentity] = {}
        if direct is not None:
            validate_access(request, direct, actor, reduction=review.direct_reduction, targets=targets,
                            budget=review.budget)
        for role in roles:
            # Joining a mixed role does not republish its PostgreSQL grants.
            access = {key: [g for g in role[key] if is_file_id(g['connection_id'])]
                      for key in ('connections', 'dashboards')}
            access['capabilities'] = role['capabilities']
            validate_access(request, access, actor, targets=targets, budget=review.budget)
        yield review


def _validate_access_fields(access):
    members = access.get('user_ids', ())
    if len(set(members)) != len(members): raise HTTPException(422,'Duplicate role members')
    if len(set(access['capabilities'])) != len(access['capabilities']): raise HTTPException(422,'Duplicate capabilities')
    if SCHEMER_AUTHOR in access['capabilities'] and 'schemer:access' not in access['capabilities']:
        raise HTTPException(422,'Schemer authoring requires Schemer access in the same role')
    for key,id_key in [('connections','connection_id'),('dashboards','dashboard_id')]:
        if len({g[id_key] for g in access[key]}) != len(access[key]): raise HTTPException(422,'Duplicate grants')
    capabilities = set(access['capabilities'])
    sources = {c['connection_id']: c for c in access['connections']}
    reports = set()
    for grant in access['dashboards']:
        if 'schemer:access' not in capabilities:
            raise HTTPException(422,'Shared dashboards require Schemer access in the same role')
        key = grant['connection_id']
        source = sources.get(key)
        if not source or source['owner_id'] != grant['connection_owner_id']:
            raise HTTPException(422,'Each dashboard requires its database connection in the same role')
        if is_file_id(key) and not source.get('allow_analytics'):
            raise HTTPException(422, 'Sharing a file dashboard requires analytics in the same role')
        reports.add(key)
    for key, grant in sources.items():
        if grant['owner_id'] != SCHEMII_CONNECTION_OWNER_ID:
            raise HTTPException(422,'Only Schemii-owned connections can be shared through roles')
        managed_file = is_file_id(key)
        if not managed_file and any(grant.get(flag) for flag in FILE_FLAGS):
            raise HTTPException(422, 'File permissions require a managed file')
        author = grant['allow_authoring']
        analytics = not managed_file or grant.get('allow_analytics')
        if author and 'schemii:access' not in capabilities and not (
                analytics and capabilities.intersection(('schemoo:access', SCHEMER_AUTHOR))):
            raise HTTPException(422, 'Authoring requires a matching product and source permission in the same role')
        if managed_file and not author and (key not in reports or grant.get('allow_ai')):
            raise HTTPException(422, 'Report-only file access requires a dashboard and cannot grant AI access')
        if any(grant.get(flag) for flag in WORKING_FLAGS) and not (
                is_working_id(key) and author and 'schemii:access' in capabilities):
            raise HTTPException(422, 'Working copy permissions require Schemii authoring in the same role')
        if grant.get('allow_schema_apply') and not grant.get('allow_schema_changes'):
            raise HTTPException(422, 'Applying schema changes requires schema review in the same role')
        if grant.get('allow_ai_write') and not (grant.get('allow_ai') and grant.get('allow_schema_apply')):
            raise HTTPException(422, 'AI schema apply requires AI and schema apply in the same role')


def matches_file_source(model, source):
    """A dashboard grant cannot substitute another profile for the same file."""
    return (source is not None and model.connection_owner_id == source.owner_id == SCHEMII_CONNECTION_OWNER_ID
            and model.connection_id == source.id and model.database == source.database)


def validate_access(request, access, actor, *, reduction=False, targets=None, budget=None):
    _validate_access_fields(access)
    if not access['connections'] and not access['dashboards']:
        return
    services = request.app.state.services
    if targets is None:
        targets = {}
    options = dict(deadline=budget.deadline, cancel=budget.cancel) if budget else {}
    with discovery_errors(for_grant=True):
        for grant in access['connections']:
            if budget:
                budget.check()
            if is_file_id(grant['connection_id']) and (reduction or grant['connection_id'] in targets):
                continue
            binding = services.connections.check_managed_operation(
                actor, grant['connection_id'], TargetOperation.ASSIGN_ROLE, **options,
            )
            if budget:
                budget.check()
            targets[grant['connection_id']] = binding.identity
        for grant in access['dashboards']:
            if budget:
                budget.check()
            # A strict reduction cannot introduce another dashboard or target.
            # Recheck that subset under the writer lock, even for an offline file.
            if reduction and is_file_id(grant['connection_id']):
                continue
            dashboard = services.dashboards.get(grant['owner_id'], grant['dashboard_id'])
            if budget:
                budget.check()
            model = services.models.get(grant['owner_id'], dashboard.model_id)
            if budget:
                budget.check()
            source = services.connections.get(model.connection_owner_id or grant['owner_id'], model.connection_id)
            if budget:
                budget.check()
            identity = services.connections.target_identity(source)
            target = targets[grant['connection_id']]
            if (is_file_id(grant['connection_id']) or is_file_id(model.connection_id)) and (
                    not matches_file_source(model, source) or identity != target):
                raise HTTPException(422, 'Report access must use the exact managed file in its model')
            if identity.resource != target.resource:
                raise HTTPException(422,'Report access must use the same database target as its model')


def _matches_role(role, expected):
    return (role is not None and role['name'] == expected.name
            and role_rights(role) == role_rights(expected.model_dump()))


def _check_expected_role(previous, expected):
    if expected is not None and not _matches_role(previous, expected):
        raise HTTPException(409, 'Role changed. Reload the role and try again.')


def save_role(request, data, actor, role_id=None, *, budget=None):
    if role_id == PROVISIONER_ROLE_ID or (role_id and role_id.startswith(DIRECT_ROLE_PREFIX)):
        raise HTTPException(403,'Reserved application role cannot be edited')
    expected = getattr(data, 'expected', None)
    role = data.model_dump(exclude={'expected'})
    managed_files = has_managed_files(role)
    budget = (budget or ReadBudget.start()) if managed_files else None
    if role_id and expected is not None and _matches_role(role, expected):
        # A follow-up policy retry only needs to confirm the previously saved role.
        # A read-only transaction neither republishes its grants nor writes an audit.
        _validate_access_fields(role)
        with discovery_errors(for_grant=True), auth(request).store.transaction() as state:
            if budget:
                budget.check()
                require_provisioner(state, actor)
            previous = state['roles'].get(role_id)
            _check_expected_role(previous, expected)
            return public_access(previous)
    reduction = False
    if role_id and (managed_files or (expected and role['connections'])):
        with auth(request).store.transaction() as state:
            previous = state['roles'].get(role_id)
            _check_expected_role(previous, expected)
            reduction = managed_files and previous is not None and role_rights(role) < role_rights(previous)
    with discovery_errors(for_grant=True), _grant_guard(request, budget):
        validate_access(request, role, actor, reduction=reduction, budget=budget)
        with grant_transaction(auth(request).store, budget) as state:
            if managed_files:
                require_provisioner(state, actor)
            _check_expected_role(state['roles'].get(role_id), expected)
            if role_id is not None and role_id not in state['roles']: raise HTTPException(404,'Role not found')
            if reduction and not role_rights(role) < role_rights(state['roles'][role_id]):
                raise HTTPException(409, 'Role access changed. Reload the role and try again.')
            if any(u not in state['users'] for u in role['user_ids']): raise HTTPException(422,'Unknown role member')
            if any(r['id'] != role_id and r['name'] == role['name'] for r in state['roles'].values()):
                raise ApiProblem(409, "role_name_taken", "Role name already exists. Choose a different name.")
            role['id']=role_id or 'role_'+uuid4().hex
            state['roles'][role['id']]=role
            state['audit'].append((actor,'role.save',role['id']))
    return public_access(role)


@router.post('/admin/roles',status_code=201)
def create_role(
    data: RoleInput, request: Request, actor=Depends(admin), budget: SnapshotWriteBudget = None,
):
    return save_role(request, data, actor, budget=budget)


@router.put('/admin/roles/{role_id}')
def update_role(
    role_id: str, data: RoleUpdate, request: Request, actor=Depends(admin),
    budget: SnapshotWriteBudget = None,
):
    if 'expected' in data.model_fields_set and data.expected is None:
        raise HTTPException(422, 'Expected role cannot be null')
    return save_role(request, data, actor, role_id, budget=budget)


@router.delete('/admin/roles/{role_id}',status_code=204)
def delete_role(role_id:str,request:Request,actor=Depends(admin)):
    if role_id == PROVISIONER_ROLE_ID or role_id.startswith(DIRECT_ROLE_PREFIX):
        raise HTTPException(403,'Reserved application role cannot be deleted')
    with auth(request).store.transaction(write=True) as state:
        if state['roles'].pop(role_id,None) is None: raise HTTPException(404,'Role not found')
        state['audit'].append((actor,'role.delete',role_id))


@router.get("/admin/runtime-observation")
def runtime_observation(request: Request, actor: str = Depends(admin)) -> dict:
    """Read aggregate process-local ownership; never query user data or database activity."""
    services = request.app.state.services
    sources = {}
    for name, owner in (("source", services.backends), ("console", services.console),
                        ("raw", getattr(request.app.state, "raw_console", None))):
        snapshot = getattr(owner, "observation_snapshot", None)
        sources[name] = ({"status": "available", "counts": snapshot()} if callable(snapshot)
                         else {"status": "unavailable", "reason": "adapter_has_no_snapshot"})
    metadata = getattr(services.metadata.connection_factory, "admission_snapshot", None)
    sources["metadata"] = ({"status": "available", "counts": asdict(metadata())}
                           if callable(metadata) else
                           {"status": "unavailable", "reason": "memory_or_adapter_has_no_admission"})
    return {"version": 1, "at": datetime.now(timezone.utc).isoformat(), "processPid": os.getpid(),
            "scope": "process_aggregate", "coherence": "each_owning_registry",
            "sources": sources,
            "databaseVisibility": {"status": "not_sampled", "reason": "no_source_activity_query"},
            "runOwnedBackends": {"status": "unavailable", "reason": "no_run_backend_attribution"},
            "activeJobs": {"status": "unavailable", "reason": "no_job_owner_snapshot"}}
