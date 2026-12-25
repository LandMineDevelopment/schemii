"""Source-derived live relation browsing for an owner-bound workspace."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.analysis import QueryAnalysis
from schemii.common.backends.registry import analysis_dialect, dialect
from schemii.common.backends.results import BrowseRequest
from schemii.common.backends.schema import ReadableSchema, SchemaModel, SchemaObject
from schemii.common.connections.operations import (
    AuthorizedTarget, TargetBinding, TargetChangedError,
)
from schemii.common.connections.service import ProductConnectionAccess
from schemii.schemii.workspaces.store import WorkspaceRepository

from .models import (
    RelationDetailResponse,
    RelationLineageEdge,
    RelationLineageNode,
    RelationLineageResponse,
    RelationListResponse,
    RelationRowPage,
    RelationSummary,
)


def _verify_inspection(target: AuthorizedTarget, catalog: SchemaModel) -> None:
    identity = target.binding.identity
    if catalog.engine != identity.resource.backend or catalog.identity != identity:
        raise TargetChangedError()


def inspect_readable_catalog(target: AuthorizedTarget, namespace: str) -> ReadableSchema:
    """Keep the live privileges and catalog together for layout validation."""
    with target.adapter.session(namespace) as session:
        readable = session.inspect_readable()
    _verify_inspection(target, readable.schema)
    return readable


def inspect_workspace_catalog(target: AuthorizedTarget, namespace: str) -> SchemaModel:
    """Only the scoped inspection may supply live catalog evidence."""
    if target.operation is TargetOperation.INSPECT_READABLE:
        return inspect_readable_catalog(target, namespace).visible()
    with target.adapter.session(namespace) as session:
        catalog = session.inspect_catalog()
    _verify_inspection(target, catalog)
    return catalog


def visible_catalog_document(catalog: SchemaModel) -> dict[str, object]:
    """Render a grant-filtered projection for assistant actions and context."""
    if catalog.identity is not None or catalog.evidence:
        raise TargetChangedError()

    def relation(item: SchemaObject) -> dict[str, object]:
        return item.model_dump(mode="json", by_alias=True, include={
            "namespace": True, "name": True, "kind": True,
            "columns": {"__all__": {"name", "ordinal", "data_type", "nullable"}},
        })

    return {
        **catalog.model_dump(mode="json", by_alias=True, include={
            "database", "namespace", "fingerprint", "captured_at",
        }),
        "tables": [relation(item) for item in catalog.tables],
        "views": [relation(item) for item in catalog.views],
        "materializedViews": [relation(item) for item in catalog.materialized_views],
    }


class RelationBrowserError(ValueError):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class _ResolvedRelation:
    ref: str
    value: SchemaObject

    @property
    def fingerprint(self) -> str:
        # Cursor continuity depends on the original provider serialization.
        if self.value.fingerprint is None:
            raise TargetChangedError()
        return self.value.fingerprint


@dataclass(frozen=True, slots=True)
class _Inspection:
    catalog: SchemaModel
    binding: TargetBinding
    scope: str
    relations: list[_ResolvedRelation]

    def resolve(self, ref: str) -> _ResolvedRelation:
        for item in self.relations:
            if item.ref == ref:
                return item
        raise RelationBrowserError(
            404, "relation_not_found", "The relation was not found in the current PostgreSQL catalog",
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RelationBrowserService:
    """Resolve browser state from a fresh, authorized catalog inspection."""

    workspaces: WorkspaceRepository
    connections: ProductConnectionAccess
    # The assistant supplies its previously authorized selection and an action
    # check. Its query builder receives only the live readable projection.
    expected: TargetBinding | None = None
    check_access: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        if (self.expected is None) != (self.check_access is None):
            raise TargetChangedError()

    @property
    def _inspection_operation(self) -> TargetOperation:
        return TargetOperation.INSPECT_READABLE if self.expected else TargetOperation.INSPECT_CATALOG

    @staticmethod
    def _digest(value: Any) -> str:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def _relations(cls, scope: str, catalog: SchemaModel) -> list[_ResolvedRelation]:
        resolved = []
        for value in (*catalog.tables, *catalog.views, *catalog.materialized_views):
            digest = cls._digest([scope, catalog.fingerprint, value.kind, value.name])
            resolved.append(_ResolvedRelation(f"rel_{scope}_{digest[:32]}", value))
        order = {"table": 0, "partitioned_table": 0, "view": 1, "materialized_view": 2}
        return sorted(resolved, key=lambda item: (order.get(item.value.kind, 9), item.value.name.casefold()))

    def _catalog(
        self, owner_id: str, workspace_id: str, *,
        relation_ref: str | None = None, cursor: str | None = None,
        rows: bool = False,
    ) -> _Inspection:
        workspace = self.workspaces.get(owner_id, workspace_id)
        connection_id = workspace.connection_id
        if connection_id is None or workspace.database is None or workspace.namespace is None:
            raise RelationBrowserError(
                409, "workspace_target_required", "Relation browsing requires a PostgreSQL-backed workspace",
            )
        expected = self.expected
        if rows:
            # Refuse disabled row access before performing even a catalog query.
            expected = self.connections.check_operation(
                owner_id, connection_id, TargetOperation.BROWSE_ROWS, expected=expected,
            )

        def approval() -> None:
            if rows:
                self.connections.check_operation(
                    owner_id, connection_id, TargetOperation.BROWSE_ROWS, expected=expected,
                )
            self._check_approval()

        with self.connections.use_operation(
            owner_id, connection_id, self._inspection_operation,
            expected=expected, check_access=approval,
        ) as target:
            binding = target.binding
            if (
                target.adapter.database != workspace.database
                or binding.actor_id != owner_id
                or binding.identity.profile_id != connection_id
                or binding.identity.owner_id != (workspace.connection_owner_id or owner_id)
                or binding.product != "schemii"
            ):
                raise RelationBrowserError(
                    409, "workspace_target_changed",
                    "The workspace connection no longer targets its saved database",
                )
            # Reject retained references before SQL even when schemas are identical.
            scope = self._digest([workspace_id, workspace.namespace, asdict(binding)])[:32]
            if relation_ref is not None and not relation_ref.startswith(f"rel_{scope}_"):
                raise RelationBrowserError(
                    404, "relation_not_found", "The relation was not found in the current PostgreSQL catalog",
                )
            if cursor is not None and not cursor.startswith(f"{scope}."):
                raise RelationBrowserError(
                    409, "relation_cursor_stale", "The relation page changed; restart browsing from the first page",
                )
            catalog = inspect_workspace_catalog(target, workspace.namespace)
            if catalog.database != workspace.database or catalog.namespace != workspace.namespace:
                raise TargetChangedError()
        return _Inspection(catalog, binding, scope, self._relations(scope, catalog))

    def _check_approval(self) -> None:
        if self.expected is not None:
            for operation in (TargetOperation.AI_READ, TargetOperation.INSPECT_CATALOG):
                self.connections.check_operation(
                    self.expected.actor_id, self.expected.identity.profile_id,
                    operation, expected=self.expected,
                )
        if self.check_access is not None:
            self.check_access()

    def _check(self, binding: TargetBinding) -> None:
        self.connections.check_operation(
            binding.actor_id, binding.identity.profile_id, self._inspection_operation, expected=binding,
        )
        self._check_approval()

    @classmethod
    def _cursor(cls, scope: str, offset: int, fingerprint: str, search: str) -> str:
        digest = cls._digest([scope, fingerprint, search])
        raw = json.dumps({"o": offset, "f": digest}, separators=(",", ":")).encode()
        return scope + "." + base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def _read_cursor(cls, cursor: str | None, fingerprint: str, search: str) -> int:
        if cursor is None:
            return 0
        try:
            scope, _, cursor = cursor.partition(".")
            padded = cursor + "=" * (-len(cursor) % 4)
            value = json.loads(base64.urlsafe_b64decode(padded).decode())
            if not isinstance(value, dict) or value.get("f") != cls._digest([scope, fingerprint, search]):
                raise ValueError
            offset = value["o"]
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > 100_000:
                raise ValueError
            return offset
        except (binascii.Error, KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
            raise RelationBrowserError(
                409, "relation_cursor_stale", "The relation page changed; restart browsing from the first page",
            ) from None

    def list(
        self, owner_id: str, workspace_id: str, *, cursor: str | None, page_size: int, search: str | None,
    ) -> RelationListResponse:
        inspection = self._catalog(owner_id, workspace_id, cursor=cursor)
        catalog = inspection.catalog
        normalized = (search or "").strip().casefold()
        items = inspection.relations
        if normalized:
            items = [
                item for item in items
                if normalized in item.value.name.casefold() or normalized in item.value.kind.replace("_", " ")
            ]
        offset = self._read_cursor(cursor, catalog.fingerprint, normalized)
        page = items[offset:offset + page_size]
        next_offset = offset + len(page)
        result = RelationListResponse(
            workspace_id=workspace_id,
            catalog_fingerprint=catalog.fingerprint,
            relations=[
                RelationSummary(
                    ref=item.ref,
                    name=item.value.name,
                    kind=item.value.kind,
                    column_count=len(item.value.columns),
                    fingerprint=item.fingerprint,
                )
                for item in page
            ],
            next_cursor=(
                self._cursor(inspection.scope, next_offset, catalog.fingerprint, normalized)
                if next_offset < len(items) else None
            ),
        )
        self._check(inspection.binding)
        return result

    def resolve(self, owner_id: str, workspace_id: str, relation_ref: str) -> SchemaObject:
        """Return typed facts for structured queries, independent of HTTP aliases."""
        if self.expected is None:
            raise TargetChangedError()
        inspection = self._catalog(owner_id, workspace_id, relation_ref=relation_ref)
        relation = inspection.resolve(relation_ref)
        self._check(inspection.binding)
        return relation.value

    def detail(self, owner_id: str, workspace_id: str, relation_ref: str) -> RelationDetailResponse:
        if self.expected is not None:
            raise TargetChangedError()
        inspection = self._catalog(owner_id, workspace_id, relation_ref=relation_ref)
        relation = inspection.resolve(relation_ref)
        catalog = inspection.catalog
        codec = dialect(catalog.engine, catalog.version)
        response = RelationDetailResponse(
            workspace_id=workspace_id, catalog_fingerprint=catalog.fingerprint,
            relation_ref=relation.ref, relation=codec.relation_document(catalog, relation.value.name),
        )
        self._check(inspection.binding)
        return response

    @staticmethod
    def _analysis_relations(catalog: SchemaModel) -> list[dict[str, Any]]:
        return [
            {
                "namespace": item.namespace, "name": item.name, "kind": item.kind,
                "columns": [{"name": col.name, "data_type": col.data_type} for col in item.columns],
            }
            for item in (*catalog.tables, *catalog.views, *catalog.materialized_views)
        ]

    def lineage(self, owner_id: str, workspace_id: str, relation_ref: str) -> RelationLineageResponse:
        if self.expected is not None:
            raise TargetChangedError()
        inspection = self._catalog(owner_id, workspace_id, relation_ref=relation_ref)
        catalog = inspection.catalog
        relation = inspection.resolve(relation_ref)
        refs = {(item.value.namespace, item.value.name): item.ref for item in inspection.relations}
        nodes = [RelationLineageNode(
            id="selected", kind="relation", label=relation.value.name, relation_ref=relation.ref,
        )]
        edges: list[RelationLineageEdge] = []
        analysis = None
        warnings: list[str] = []
        if relation.value.kind in ("view", "materialized_view"):
            if relation.value.query_definition is None:
                raise TargetChangedError()
            codec = analysis_dialect({"engine": catalog.engine, "version": catalog.version})
            definition = codec.analyze_definition(
                "query", relation.value.query_definition,
                namespace=catalog.namespace, relations=self._analysis_relations(catalog),
            )
            if not isinstance(definition, QueryAnalysis):
                raise BackendUnavailableError()
            analysis = definition
            warnings.extend(analysis.warnings)
            for index, query_source in enumerate(analysis.sources):
                node_id = f"source-{index}"
                nodes.append(RelationLineageNode(
                    id=node_id, kind="relation", label=query_source.name,
                    relation_ref=refs.get((query_source.namespace, query_source.name)),
                ))
                edges.append(RelationLineageEdge(
                    source_id=node_id, target_id="selected", classification="dependency", verified=query_source.resolved,
                ))
        else:
            selected = (relation.value.namespace, relation.value.name)
            for fk in catalog.relationships:
                source = (fk.source_namespace, fk.source_table)
                target = (fk.target_namespace, fk.target_table)
                if selected not in (source, target):
                    continue
                other = target if source == selected else source
                node_id = f"relation-{len(edges)}"
                nodes.append(RelationLineageNode(
                    id=node_id, kind="relation", label=other[1], relation_ref=refs.get(other),
                ))
                source_id, target_id = ("selected", node_id) if source == selected else (node_id, "selected")
                edges.append(RelationLineageEdge(
                    source_id=source_id, target_id=target_id, classification="dependency", verified=True,
                ))
        response = RelationLineageResponse(
            workspace_id=workspace_id,
            relation_ref=relation.ref,
            relation_fingerprint=relation.fingerprint,
            complete=not warnings,
            warnings=warnings,
            nodes=nodes,
            edges=edges,
            analysis=analysis,
        )
        self._check(inspection.binding)
        return response

    def rows(
        self, owner_id: str, workspace_id: str, relation_ref: str, *, cursor: str | None, page_size: int,
    ) -> RelationRowPage:
        if self.expected is not None:
            raise TargetChangedError()
        inspection = self._catalog(
            owner_id, workspace_id, relation_ref=relation_ref, cursor=cursor, rows=True,
        )
        relation = inspection.resolve(relation_ref)
        offset = self._read_cursor(cursor, relation.fingerprint, relation.ref)
        binding = inspection.binding
        with self.connections.use_operation(
            owner_id, binding.identity.profile_id, TargetOperation.BROWSE_ROWS,
            expected=binding, check_access=lambda: self._check(binding),
        ) as target:
            with target.adapter.session(inspection.catalog.namespace) as session:
                page = session.browse(BrowseRequest(
                    table=relation.value.name, offset=offset, limit=page_size,
                    schema=inspection.catalog,
                ))
            result = page.result
            has_more = page.has_more or result.truncated
            response = RelationRowPage(
                workspace_id=workspace_id,
                relation_ref=relation.ref,
                relation_fingerprint=relation.fingerprint,
                columns=list(result.columns),
                rows=[list(row) for row in result.rows],
                next_cursor=(
                    self._cursor(inspection.scope, offset + len(result.rows), relation.fingerprint, relation.ref)
                    if has_more else None
                ),
                truncated=has_more,
            )
        return response
