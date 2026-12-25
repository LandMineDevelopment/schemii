"""Revalidate each assistant dashboard, version, viewer role and contributing operation."""

from dataclasses import dataclass
from types import SimpleNamespace

from schemii.common.ai.inventory import Inventory, granted_operations, requirements
from schemii.common.ai.targets import fingerprint
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import (
    TargetBinding,
    TargetOperation,
    TargetChangedError,
)
from schemii.common.connections.routes import discovery_errors
from schemii.schemoo.store import ModelNotFoundError
from .access import prepare_dashboard
from .dashboard_store import DashboardNotFoundError
from .report_decision import inventory_decision


def report_target(bundle, *, expected=None):
    # The dashboard's role and effective viewer profile are authoritative.
    # Going through product authoring access here would lose that distinction.
    owner, services = bundle.owner, bundle.services
    root = bundle.request.app.state.services.connections
    with discovery_errors():
        try:
            model = services.models.get(owner, bundle.dashboard.model_id)
        except ModelNotFoundError as error:
            raise ApiProblem(
                404, "dashboard_not_found", "This dashboard is unavailable."
            ) from error
        profile = bundle.access.get(owner, model.connection_id)
        if (
            (model.connection_owner_id or owner) != (profile.owner_id or owner)
            or model.connection_id != profile.id
            or model.database != profile.database
        ):
            raise TargetChangedError()
        if expected is None:
            bundle.model_revision = model.revision
        binding = root.check_profile_operation(
            owner, "schemer", profile, TargetOperation.AI_READ, expected=expected
        )
        return root.check_profile_operation(
            owner, "schemer", profile, TargetOperation.REPORT_READ, expected=binding
        )


@dataclass(frozen=True)
class _ReportScope:
    """Keep the viewer's exact grant separate from the effective database."""

    binding: TargetBinding
    dashboard_id: str
    grant: tuple
    source: str | None

    def require_current(self, current):
        if self != current:
            raise TargetChangedError()


@dataclass(frozen=True)
class _ReportVersion:
    """Transient delivery evidence, separate from durable approval digests."""

    target: _ReportScope
    model_id: str
    model_revision: int


def authorize(services, owner, dashboard_id, request):
    if request is None:
        raise ApiProblem(
            403, "report_access_required", "Reload the report to verify access."
        )
    try:
        with discovery_errors():
            dashboard, scoped, permissions = prepare_dashboard(
                request, owner, dashboard_id
            )
    except DashboardNotFoundError as error:
        raise ApiProblem(
            404, "dashboard_not_found", "This dashboard is unavailable."
        ) from error
    access = (
        scoped.report_access
        if hasattr(scoped, "report_access")
        else scoped.connections.for_product("schemer")
    )
    bundle = SimpleNamespace(
        dashboard=dashboard,
        services=scoped,
        permissions=permissions,
        request=request,
        owner=owner,
        access=access,
    )
    bundle.binding = report_target(bundle)
    bundle.target = _ReportScope(
        bundle.binding,
        dashboard.id,
        tuple(sorted(access.grant.items())) if not permissions["edit"] else (),
        fingerprint(access.source) if not permissions["edit"] else None,
    )
    bundle.version = _ReportVersion(
        bundle.target, dashboard.model_id, bundle.model_revision
    )
    return bundle


def _matches_report(connections, owner, dashboard_revision, version, current):
    if (
        not current
        or current["revision"] != dashboard_revision
        or current["model_id"] != version.model_id
        or current["model_revision"] != version.model_revision
        or current["source"].database != current["database"]
    ):
        return False
    target = version.target
    try:
        with discovery_errors():
            for operation in (TargetOperation.AI_READ, TargetOperation.REPORT_READ):
                connections.check_profile_operation(
                    owner,
                    "schemer",
                    current["profile"],
                    operation,
                    expected=target.binding,
                )
            source = connections.target_identity(current["source"])
    except ApiProblem:
        return False
    return (
        fingerprint(source) == target.source
        if target.grant
        else source == target.binding.identity
    )


def _current_reports(request, owner, versions, required, *, cursor=None):
    """One bounded decision for the original viewer and all disclosed reports."""
    owned, shared = {}, {}
    for key, (_, version) in versions.items():
        target = version.target
        if target.grant:
            shared[key] = dict(target.grant)
        else:
            identity = target.binding.identity
            owned[key] = (identity.owner_id, identity.profile_id)
    root = request.app.state.services
    _, resources = inventory_decision(
        root,
        getattr(request.app.state, "auth", None),
        owner,
        getattr(request, "cookies", {}).get("schemii_session"),
        owned,
        shared,
        cursor=cursor,
    )
    return {
        key: granted_operations(
            root.connections,
            resources[key]["profile"],
            version.target.binding,
            required.get(key, ()),
        )
        for key, (revision, version) in versions.items()
        if _matches_report(
            root.connections, owner, revision, version, resources.get(key)
        )
    }


def action_guard(bundle, entries, operations=()):
    # Reconstruct only the exact per-entry witnesses verified by the turn.
    # A resumed approval has digests, never cached grants or report payloads.
    owner, request = bundle.owner, bundle.request
    selected = bundle.dashboard.id
    required = requirements(entries)
    required.setdefault(selected, set()).update(
        operation.value for operation in operations
    )
    versions = {selected: (bundle.dashboard.revision, bundle.version)}
    for key, entry in entries.items():
        report = (
            bundle
            if key == selected
            else authorize(bundle.services, owner, key, request)
        )
        if (
            entry.authority != fingerprint(report.version)
            or entry.revision != report.dashboard.revision
        ):
            raise TargetChangedError()
        versions[key] = (entry.revision, report.version)

    def check(*, cursor=None):
        allowed = _current_reports(request, owner, versions, required, cursor=cursor)
        if any(
            key not in allowed or not names.issubset(allowed[key])
            for key, names in required.items()
        ):
            raise TargetChangedError()

    return check


def dashboard_inventory(services, owner, request, keys, *, required=None):
    items, versions = {}, {}
    for key in keys:
        try:
            current = authorize(services, owner, key, request)
        except (ApiProblem, DashboardNotFoundError):
            continue
        # Project the authorized revision, never a title from an earlier library read.
        dashboard = current.dashboard
        items[key] = {
            "id": dashboard.id,
            "name": dashboard.name,
            "revision": dashboard.revision,
        }
        versions[key] = (dashboard.revision, current.version)
    listing = Inventory()
    if items:
        # Later lookups can wait while an earlier grant is revoked. Check the
        # complete disclosed set in one current decision, without rebinding.
        allowed = _current_reports(request, owner, versions, required or {})
        for key, item in items.items():
            if key in allowed:
                listing.add(item, fingerprint(versions[key][1]), allowed[key])
    return listing
