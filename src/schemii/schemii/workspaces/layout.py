"""Read an optional workspace layout under its own product grant."""

from schemii.common.connections.models import is_file_id
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemii.designs.store import DesignWorkspaceNotFoundError

from .store import WorkspaceNotFoundError


def workspace_positions(workspaces, designs, access, binding: TargetBinding, database, namespace):
    """Return exact relation names within one owner, profile, database and namespace."""
    actor, identity = binding.actor_id, binding.identity
    key = identity.profile_id
    expected = TargetBinding(actor, "schemii", identity)

    def authorize(saved):
        expected.require_current(saved)
        if is_file_id(key):
            _, _, source_namespace = access.workspace_profile(actor, key, expected=expected)
            if source_namespace != namespace or identity.resource.parts != (database,):
                raise TargetChangedError()
        else:
            profile = access.get(actor, key)
            expected.require_current(access.saved_binding(actor, profile))
            if profile.database != database:
                raise TargetChangedError()

    try:
        authorize(expected)
        if is_file_id(key):
            matches = (w for w in workspaces.list_snapshots(actor) if w.binding == expected)
            summary = min(matches, key=lambda w: (w.created_at, w.id), default=None)
            if summary is None:
                return None
            saved = workspaces.get_snapshot(actor, summary.id, authorize=authorize)
            authorize(saved.binding)
            return saved.id, {position.name: position for position in saved.tables}

        workspace = workspaces.find_by_target(actor, key, database, namespace)
        if workspace is None or (workspace.connection_owner_id or actor) != identity.owner_id:
            return None
        positions = {position.name: position for position in workspace.tables}
        # Older structured workspaces can have placement only on their design
        # canvas. Never resolve object IDs across different design revisions.
        design = designs.get(actor, workspace.id)
        layout = designs.get_layout(actor, workspace.id)
        if layout.design_revision == design.revision:
            names = {("tables", table.id): table.name for table in design.content.tables}
            names.update({("views", view.id): view.name for view in design.content.views})
            for position in layout.content.objects:
                name = names.get((position.layer, position.object_id))
                if name is not None:
                    positions.setdefault(name, position)
        authorize(expected)
        return workspace.id, positions
    except (ConnectionNotFoundError, WorkspaceNotFoundError, DesignWorkspaceNotFoundError):
        # A workspace can be absent, deleted or no longer granted independently
        # of the live analytical source. Never return its ID on denial.
        return None
