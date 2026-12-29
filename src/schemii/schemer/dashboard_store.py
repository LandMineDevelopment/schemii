"""Owner-scoped dashboard repositories with optimistic concurrency."""
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import islice
from threading import RLock
import json
import secrets
from psycopg.types.json import Jsonb
from schemii.common.connections.operations import TargetChangedError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.schemoo.store import ModelConflictError, ModelNotFoundError
from .dashboard_models import (
    Dashboard, DashboardCreate, DashboardSummary, DashboardUpdate, SharedDashboardSummary,
)


class DashboardNotFoundError(RuntimeError):
    pass


class DashboardConflictError(RuntimeError):
    def __init__(self, revision, message="This dashboard changed. Reload before saving or deleting it."):
        self.current_revision = revision
        super().__init__(message)


class DashboardLimitError(RuntimeError):
    pass


class DashboardStorageUnavailableError(MetadataStorageUnavailableError):
    pass


def _check(request):
    if len(json.dumps(request.model_dump(mode="json")).encode()) > 1_048_576:
        raise DashboardLimitError("Dashboard configuration exceeds 1 MiB")


def _writes_measure(request):
    return (isinstance(request, DashboardUpdate) and bool(request.removed_measure_tile_ids)
            or any("measure" in tile.model_fields_set for tile in request.tiles))


def _check_pins(request, revision):
    if request.model_revision != revision or any(
        tile.measure and tile.measure.modelRevision != revision for tile in request.tiles
    ):
        raise ModelConflictError(revision)


def _update(current, request):
    if current.revision != request.expected_revision:
        raise DashboardConflictError(current.revision)
    if current.model_id != request.model_id:
        raise ValueError("A dashboard cannot switch models. Create a new dashboard instead.")
    pinned = {tile.id for tile in current.tiles if tile.measure}
    removed = pinned.difference(tile.id for tile in request.tiles)
    if sorted(removed) != sorted(request.removed_measure_tile_ids):
        raise DashboardConflictError(current.revision, "Reload the dashboard and explicitly confirm removed measure tiles.")
    if any(tile.id in pinned and "measure" not in tile.model_fields_set for tile in request.tiles):
        raise DashboardConflictError(current.revision, "Reload the dashboard and explicitly select or clear each saved measure.")
    return Dashboard.model_validate({**current.model_dump(),
        **request.model_dump(exclude={"expected_revision", "removed_measure_tile_ids"}),
        "revision": current.revision + 1, "updated_at": datetime.now(timezone.utc)})


class InMemoryDashboardRepository:
    def __init__(self, models=None):
        self._records = {}
        self._models = models
        # A composed memory store serializes parent deletion and dashboard insertion.
        self._lock = models._lock if models is not None else RLock()
        if models is not None:
            models._dashboards = self

    @staticmethod
    def _summary(item):
        return DashboardSummary(id=item.id, name=item.name, tile_count=len(item.tiles))

    def list(self, owner, *, summary=False):
        with self._lock:
            return [self._summary(v) if summary else v.model_copy(deep=True)
                    for (o, _), v in self._records.items() if o == owner]

    def for_model(self, owner, model_id, limit):
        with self._lock:
            owned = (item for (o, _), item in self._records.items() if o == owner and item.model_id == model_id)
            return [item.model_copy(deep=True) for item in islice(owned, limit)]

    def shared(self, keys, *, summary=False):
        with self._lock:
            items = (self._records[key] for key in keys if key in self._records)
            if summary:
                return [self._summary(item) for item in items]
            return [SharedDashboardSummary.model_validate(item, from_attributes=True) for item in items]

    def _record(self, owner, dashboard_id) -> Dashboard:
        try:
            return self._records[owner, dashboard_id]
        except KeyError:
            raise DashboardNotFoundError("Dashboard was not found") from None

    def revision(self, owner, dashboard_id):
        with self._lock:
            return self._record(owner, dashboard_id).revision

    def get(self, owner, dashboard_id):
        with self._lock:
            return self._record(owner, dashboard_id).model_copy(deep=True)

    def _check_model(self, owner, request):
        if self._models is None:
            raise ModelNotFoundError("Semantic model was not found")
        _check_pins(request, self._models.get(owner, request.model_id).revision)

    def create(self, owner, request):
        request = DashboardCreate.model_validate(request)
        _check(request)
        with self._lock:
            if _writes_measure(request):
                self._check_model(owner, request)
            elif self._models is not None:
                self._models.get(owner, request.model_id)
            if len(self.list(owner)) >= 100:
                raise DashboardLimitError("Dashboard limit of 100 reached")
            now = datetime.now(timezone.utc)
            dashboard = Dashboard(**request.model_dump(), id=f"dashboard_{secrets.token_hex(16)}",
                                  owner_id=owner, revision=1, created_at=now, updated_at=now)
            self._records[owner, dashboard.id] = dashboard.model_copy(deep=True)
            return dashboard

    def update(self, owner, dashboard_id, request, *, check_sources=None):
        request = DashboardUpdate.model_validate(request)
        _check(request)
        with self._lock:
            current = self.get(owner, dashboard_id)
            updated = _update(current, request)
            if _writes_measure(request):
                self._check_model(owner, request)
            if check_sources is not None:
                check_sources()
            self._records[owner, dashboard_id] = updated.model_copy(deep=True)
            return updated

    def delete(self, owner, dashboard_id, expected_revision):
        with self._lock:
            current = self.get(owner, dashboard_id)
            if current.revision != expected_revision:
                raise DashboardConflictError(current.revision)
            del self._records[owner, dashboard_id]


class PostgresDashboardRepository:
    _SUMMARY = "d.id, d.name, jsonb_array_length(d.tiles) AS tile_count"
    _SHARED = """
        d.id, d.name, d.revision,
        ARRAY(SELECT jsonb_build_object('id', tile->>'id', 'title', tile->>'title', 'kind', tile->>'kind')
              FROM jsonb_array_elements(d.tiles) WITH ORDINALITY AS t(tile, ordinal)
              ORDER BY ordinal) AS tiles
    """

    def __init__(self, connection_factory):
        self._factory = connection_factory

    @contextmanager
    def _transaction(self):
        try:
            with self._factory() as connection:
                with connection.cursor() as cursor:
                    yield cursor
        except (DashboardNotFoundError, DashboardConflictError, DashboardLimitError, ModelNotFoundError,
                ModelConflictError, TargetChangedError, ValueError):
            raise
        except Exception as error:
            raise DashboardStorageUnavailableError("Dashboard storage is temporarily unavailable") from error

    @staticmethod
    def _row(cursor, owner, dashboard_id, lock=False):
        cursor.execute("SELECT * FROM schemer.dashboards WHERE owner_id=%s AND id=%s" +
                       (" FOR UPDATE" if lock else ""), (owner, dashboard_id))
        row = cursor.fetchone()
        if row is None:
            raise DashboardNotFoundError("Dashboard was not found")
        return Dashboard.model_validate(row)

    def list(self, owner, *, summary=False):
        columns, model = (self._SUMMARY, DashboardSummary) if summary else ("d.*", Dashboard)
        with self._transaction() as cursor:
            cursor.execute(f"SELECT {columns} FROM schemer.dashboards d WHERE owner_id=%s ORDER BY created_at,id",
                           (owner,))
            return [model.model_validate(row) for row in cursor.fetchall()]

    def for_model(self, owner, model_id, limit):
        with self._transaction() as cursor:
            cursor.execute("""SELECT * FROM schemer.dashboards WHERE owner_id=%s AND model_id=%s
                              ORDER BY created_at,id LIMIT %s""", (owner, model_id, limit))
            return [Dashboard.model_validate(row) for row in cursor.fetchall()]

    def shared(self, keys, *, summary=False):
        """Match exact granted pairs in grant order, skipping deleted dashboards."""
        if not keys:
            return []
        columns, model = (self._SUMMARY, DashboardSummary) if summary else (self._SHARED, SharedDashboardSummary)
        owners, ids = zip(*keys)
        with self._transaction() as cursor:
            cursor.execute(f"""
                SELECT {columns}
                FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS g(owner_id, dashboard_id, ordinal)
                JOIN schemer.dashboards d ON d.owner_id = g.owner_id AND d.id = g.dashboard_id
                ORDER BY g.ordinal
            """, (list(owners), list(ids)))
            return [model.model_validate(row) for row in cursor.fetchall()]

    def get(self, owner, dashboard_id):
        with self._transaction() as cursor:
            return self._row(cursor, owner, dashboard_id)

    @staticmethod
    def _lock_model(cursor, owner, request):
        # KEY SHARE prevents deletion but permits a concurrent revision change.
        lock = "FOR SHARE" if _writes_measure(request) else "FOR KEY SHARE"
        cursor.execute(f"SELECT revision FROM schemoo.models WHERE owner_id=%s AND id=%s {lock}",
                       (owner, request.model_id))
        row = cursor.fetchone()
        if row is None:
            raise ModelNotFoundError("Semantic model was not found")
        if _writes_measure(request):
            _check_pins(request, row["revision"])

    def create(self, owner, request):
        request = DashboardCreate.model_validate(request)
        _check(request)
        with self._transaction() as cursor:
            cursor.execute("SELECT id FROM metadata.users WHERE id=%s FOR UPDATE", (owner,))
            self._lock_model(cursor, owner, request)
            cursor.execute("SELECT count(*) AS count FROM schemer.dashboards WHERE owner_id=%s", (owner,))
            if cursor.fetchone()["count"] >= 100:
                raise DashboardLimitError("Dashboard limit of 100 reached")
            cursor.execute("""INSERT INTO schemer.dashboards
                (id,owner_id,name,model_id,model_revision,optional_filters,selections,tiles)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                (f"dashboard_{secrets.token_hex(16)}", owner, request.name, request.model_id,
                 request.model_revision, Jsonb(request.optional_filters),
                 Jsonb({k:v.model_dump(mode="json") for k,v in request.selections.items()}),
                 Jsonb([t.model_dump(mode="json") for t in request.tiles])))
            return Dashboard.model_validate(cursor.fetchone())

    def update(self, owner, dashboard_id, request, *, check_sources=None):
        request = DashboardUpdate.model_validate(request)
        _check(request)
        with self._transaction() as cursor:
            if _writes_measure(request):
                self._lock_model(cursor, owner, request)
            updated = _update(self._row(cursor, owner, dashboard_id, True), request)
            if check_sources is not None:
                check_sources(cursor=cursor)
            cursor.execute("""UPDATE schemer.dashboards SET name=%s,model_revision=%s,optional_filters=%s,
                selections=%s,tiles=%s,revision=%s,updated_at=%s WHERE owner_id=%s AND id=%s RETURNING *""",
                (updated.name, updated.model_revision, Jsonb(updated.optional_filters),
                 Jsonb({k:v.model_dump(mode="json") for k,v in updated.selections.items()}),
                 Jsonb([t.model_dump(mode="json") for t in updated.tiles]), updated.revision,
                 updated.updated_at, owner, dashboard_id))
            return Dashboard.model_validate(cursor.fetchone())

    def delete(self, owner, dashboard_id, expected_revision):
        with self._transaction() as cursor:
            current = self._row(cursor, owner, dashboard_id, True)
            if current.revision != expected_revision:
                raise DashboardConflictError(current.revision)
            cursor.execute("DELETE FROM schemer.dashboards WHERE owner_id=%s AND id=%s", (owner, dashboard_id))
