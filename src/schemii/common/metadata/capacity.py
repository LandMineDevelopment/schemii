"""Metadata connection lanes for trusted, direct PostgreSQL deployments.

Every process uses the same five LOGIN roles on one dedicated server. Its role
limits admit physical sessions, including sessions that are idle or draining.
The local factories impose additional backpressure and never wait for a slot.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, cast

from psycopg.conninfo import conninfo_to_dict

from schemii.common.connections.policy import MetadataControlPlaneTargetPolicy
from schemii.common.errors import MetadataStorageUnavailableError

from .config import MetadataConfig
from .database import MetadataConnectionFactory, open_metadata_role

LANES = ("ordinary", "control", "readiness", "migration", "recovery")


@dataclass(frozen=True)
class MetadataBudget:
    ordinary: int = 64
    control: int = 8
    readiness: int = 4
    migration: int = 1
    recovery: int = 8
    administrative: int = 8

    def __post_init__(self) -> None:
        if any(type(n) is not int or n < 1 for n in vars(self).values()):
            raise ValueError("Metadata budgets must be positive integers")
        if self.recovery < 8 or self.migration != 1:
            raise ValueError("Reserve eight recovery slots and one migration slot")

    @property
    def roles(self) -> dict[str, int]:
        return {f"schemii_metadata_{lane}": getattr(self, lane) for lane in LANES}

    def fits(self, maximum: int, reserved: int, database: int) -> bool:
        required = sum(vars(self).values())
        return required <= maximum - reserved and (
            database == -1 or required <= database
        )


def control_factory(
    config: MetadataConfig,
    lane: str,
    *,
    connect: Callable[..., Any] | None = None,
    maximum_connections: int = 2,
) -> MetadataConnectionFactory:
    """These bounded lanes never borrow ordinary capacity or a serving session."""
    return MetadataConnectionFactory(
        config,
        connect=connect,
        idle_reads=False,
        statement_timeout_ms=2_000,
        lock_timeout_ms=1_000,
        idle_transaction_timeout_ms=2_000,
        maximum_connections=min(2, maximum_connections),
        connect_timeout=min(config.connect_timeout, 2),
        application_name="schemii-metadata-" + lane,
    )


# No activity count or application-side semaphore is the shared admission gate.
# Validate the live server and the exact login before handing a new session out.
_VERIFY = """
    SELECT session_user AS login, pg_backend_pid() AS pid,
           current_setting('max_connections')::int AS maximum,
           current_setting('superuser_reserved_connections')::int
               + current_setting('reserved_connections')::int AS reserved,
           (SELECT datconnlimit FROM pg_database WHERE datname = current_database()) AS db_limit,
           jsonb_object_agg(rolname, rolconnlimit) AS limits
      FROM pg_roles
     WHERE rolname = ANY(%s::name[]) AND rolcanlogin
       AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
       AND NOT pg_has_role(oid, 'pg_use_reserved_connections'::regrole, 'MEMBER')
"""


@dataclass(frozen=True)
class _Direct:
    budget: MetadataBudget
    login: str

    def __call__(self, dsn: str, **options: Any) -> Any:
        autocommit = options.pop("autocommit", False)
        connection = open_metadata_role(dsn, self.login, **options)
        try:
            roles = self.budget.roles
            row = connection.execute(_VERIFY, (list(roles),)).fetchone()
            if (
                not row
                or row["login"] != self.login
                or row["pid"] != connection.info.backend_pid
                or row["limits"] != roles
                or not self.budget.fits(
                    row["maximum"], row["reserved"], row["db_limit"]
                )
            ):
                raise MetadataStorageUnavailableError("Incompatible metadata capacity")
            connection.autocommit = autocommit
            return connection
        except BaseException:
            connection.close()
            raise


@dataclass(frozen=True)
class ClusterMetadata:
    ordinary: MetadataConnectionFactory
    control: MetadataConnectionFactory
    readiness: MetadataConnectionFactory
    migration: MetadataConnectionFactory
    recovery: MetadataConnectionFactory
    target_policy: MetadataControlPlaneTargetPolicy

    @classmethod
    def create(
        cls,
        config: MetadataConfig,
        *,
        mode: str,
        password_files: Mapping[str, str],
        budget: MetadataBudget,
        endpoint_aliases: tuple[tuple[str, int], ...] = (),
    ) -> ClusterMetadata:
        """Construct lazy factories. Scope the connection credentials by lane."""
        values = cast(dict[str, str], conninfo_to_dict(config.dsn))
        if (
            mode != "direct"
            or "service" in values
            or not values.get("host")
            or not values.get("dbname")
            or any("," in values.get(key, "") for key in ("host", "hostaddr", "port"))
        ):
            raise ValueError("Use a single direct PostgreSQL metadata endpoint")
        if set(password_files) != set(LANES):
            raise ValueError("Each metadata lane needs its own configured credential")
        policy = MetadataControlPlaneTargetPolicy.from_dsn(
            config.dsn,
            host_aliases=config.target_host_aliases,
            endpoint_aliases=endpoint_aliases,
        )
        factories = {}
        for lane in LANES:
            login = "schemii_metadata_" + lane
            selected = replace(
                config,
                password_file=password_files[lane],
            )
            direct = _Direct(budget, login)
            limit = getattr(budget, lane)
            if lane in ("readiness", "control"):
                factories[lane] = control_factory(
                    selected, lane, connect=direct, maximum_connections=limit
                )
                continue
            migration = lane == "migration"
            local = config.maximum_connections if lane == "ordinary" else 2
            factories[lane] = MetadataConnectionFactory(
                selected,
                connect=direct,
                idle_reads=False,
                maximum_connections=min(local, limit),
                application_name="schemii-metadata-" + lane,
                statement_timeout_ms=config.migration_statement_timeout_ms
                if migration
                else None,
                lock_timeout_ms=config.migration_lock_timeout_ms if migration else None,
                idle_transaction_timeout_ms=config.migration_statement_timeout_ms
                if migration
                else None,
            )
        return cls(
            ordinary=factories["ordinary"],
            control=factories["control"],
            readiness=factories["readiness"],
            migration=factories["migration"],
            recovery=factories["recovery"],
            target_policy=policy,
        )

    def close(self) -> None:
        with ExitStack() as stack:
            for lane in LANES:
                stack.callback(getattr(self, lane).close)
