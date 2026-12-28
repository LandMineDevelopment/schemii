"""One deployment contract and member admission path for trusted launches."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PositiveInt

from schemii.common.admin_config import AdminConfig
from schemii.common.api.runtime import DeploymentMode, RuntimeConfig, TargetEgressMode
from schemii.common.backends.placement import Locality
from schemii.common.backends.registry import Registration
from schemii.common.metadata.capacity import LANES, ClusterMetadata, MetadataBudget
from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.custody import Assignment, Custody
from schemii.common.metadata.factory import MetadataRepositories
from schemii.common.metadata.member_lease import MemberLease
from schemii.common.metadata.membership import (
    ClusterContract,
    MemberIdentity,
    MemberRef,
    Membership,
)
from schemii.common.metadata.publications import LIVE
from schemii.common.metadata.routing import Routes
from schemii.common.tasks import join
from schemii.fleet_ingress import Discovery, serve
from schemii.schemii.working_claims import require_clear
from schemii.services import ApplicationServices, build_metadata
from schemii.upgrades import REQUIRED_LANES, VERSION_PATTERN


def _non_null(value: UUID) -> UUID:
    if not value.int:
        raise ValueError("Expected a provisioned identity")
    return value


Identity = Annotated[UUID, AfterValidator(_non_null)]
Version = Annotated[str, Field(pattern=VERSION_PATTERN)]


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Deployment(Document):
    """The same installed contract is required on a governed singleton."""

    deployment_id: Identity
    epoch: PositiveInt
    policy_version: Version
    key_version: Version

    def contract(self, packages: tuple[str, ...]) -> ClusterContract:
        return ClusterContract.for_packages(
            packages,
            deployment_id=self.deployment_id,
            epoch=self.epoch,
            policy_version=self.policy_version,
            key_version=self.key_version,
        )


class ReleasedStore(Document):
    """The exact prior boot and generation, never inferred from a shared path."""

    epoch: PositiveInt
    route_id: Identity
    incarnation: Identity
    generation: PositiveInt


class Edition(Document):
    backend: str = Field(min_length=1, max_length=64)
    profile_version: PositiveInt = Field(alias="profileVersion")
    resource_id: str = Field(alias="resourceId", min_length=1, max_length=128)
    generation: PositiveInt


class Fleet(Deployment):
    """One member and its physical resources. Never a list of peers."""

    service_id: Identity
    route_id: Identity
    roles: tuple[Literal["api", "bulk", "capacity", "custody"], ...]
    store_authority: Identity | None
    immutable: tuple[Edition, ...]
    discovery: Discovery | None = None
    previous: ReleasedStore | None = None
    metadata_budget: MetadataBudget = MetadataBudget()
    endpoint_aliases: tuple[tuple[str, PositiveInt], ...] = ()

    def validate_offer(self, *, private: bool) -> None:
        expected = {"api", "bulk"}
        if self.store_authority is not None:
            expected.add("custody")
        if not private and "capacity" in self.roles:
            expected.add("capacity")
        if (
            set(self.roles) != expected
            or len(self.roles) != len(expected)
            or len(set(self.immutable)) != len(self.immutable)
            or (
                self.previous is not None
                and (self.store_authority is None or self.previous.epoch > self.epoch)
            )
            or self.route_id == self.service_id
        ):
            raise ValueError("Inconsistent member roles or files")
        if private:
            if (
                self.discovery is not None
                or self.policy_version != "fleet-v1"
                or self.key_version != "fleet-v1"
                or self.previous is not None
                or self.metadata_budget != MetadataBudget()
                or self.endpoint_aliases
            ):
                raise ValueError("Invalid private document")
        elif self.discovery is None or not self.discovery.matches(self.route_id):
            raise ValueError("Expected a dedicated DNS route for the member")

    @asynccontextmanager
    async def admit(
        self, admin: AdminConfig, packages: tuple[str, ...]
    ) -> AsyncIterator[MetadataRepositories]:
        config = MetadataConfig.from_env()
        if config is None:
            raise RuntimeError("Fleet members require durable metadata")
        contract = self.contract(packages)
        identity = MemberIdentity(self.service_id, self.route_id, self.roles)
        with closing(
            ClusterMetadata.create(
                config,
                mode="direct",
                budget=self.metadata_budget,
                endpoint_aliases=self.endpoint_aliases,
                password_files={
                    lane: f"/run/secrets/metadata_{lane}" for lane in LANES
                },
            )
        ) as lanes:
            registry = Membership(
                lanes.control, contract, lifecycle=lanes.recovery, ordinary=lanes.ordinary
            )
            async with MemberLease(registry, identity).admit() as member:
                metadata = build_metadata(admin, member=member, lanes=lanes)
                await join(asyncio.create_task(asyncio.to_thread(_preflight, metadata)))
                yield metadata

    @asynccontextmanager
    async def publish(self, application: FastAPI) -> AsyncIterator[None]:
        """The lease outlives routing, workers, every native borrower and teardown."""
        services: ApplicationServices = application.state.services
        member = services.metadata.member
        stores = [
            entry
            for entry in services.backends.for_locality(Locality.EXCLUSIVE)
            if entry.open is not None
        ]
        if (
            member is None
            or len(stores) != int(self.store_authority is not None)
            or not services.backends.bulk_providers()
            or not application.state.auth.enabled
            or services.pi_pool is None
        ):
            raise RuntimeError("Members must substantiate every declared role")
        routes = Routes(member.membership, member)
        sources = services.connections

        def attach(provider: Registration, authority: UUID) -> None:
            # Never infer a reattachment from a path, alias or missed heartbeat.
            previous = None
            if self.previous is not None:
                old = self.previous
                previous = Assignment(
                    authority,
                    old.generation,
                    MemberRef(
                        self.deployment_id, old.epoch, old.route_id, old.incarnation
                    ),
                )
            holder = Custody(routes, require_clear).attach(
                authority, provider, previous=previous
            )
            sources.custodians = (holder,)

        await member.activate()
        try:
            if self.store_authority is not None:
                await join(
                    asyncio.create_task(
                        asyncio.to_thread(attach, stores[0], self.store_authority)
                    )
                )
            async with serve(
                application, member, discovery=self.discovery, concurrency=1
            ):
                await join(
                    asyncio.create_task(asyncio.to_thread(self._published, routes))
                )
                yield
        finally:
            for holder in sources.custodians:
                if member.live:
                    await join(asyncio.create_task(asyncio.to_thread(holder.detach)))

    def _published(self, routes: Routes) -> None:
        """Unavailable or outdated managed editions cannot pass readiness."""
        ref = routes.local.ref
        if ref is None:
            raise RuntimeError("Missing application membership")
        with routes.transaction() as cursor:
            routes.local.guard(cursor, role="api")
            cursor.execute(
                """SELECT f.backend, f.profile_version, f.resource_id, f.generation """
                + LIVE
                + """ WHERE f.deployment_id=%s AND p.epoch=%s
                        AND p.route_id=%s AND p.incarnation=%s""",
                (ref.deployment_id, ref.epoch, ref.route_id, ref.incarnation),
            )
            observed = {
                Edition(
                    backend=row["backend"],
                    profileVersion=row["profile_version"],
                    resourceId=row["resource_id"],
                    generation=row["generation"],
                )
                for row in cursor.fetchall()
            }
            if observed != set(self.immutable):
                raise RuntimeError("Managed editions differ from the launch manifest")
            routes.local.guard(cursor, role="api")


def _preflight(metadata: MetadataRepositories) -> None:
    """Verify provisioned capacity and authentication without doing global recovery."""
    metadata.check_readiness()
    if metadata.lanes is None:
        raise RuntimeError("Missing cluster metadata")
    with metadata.lanes.ordinary() as db, db.cursor() as cursor:
        cursor.execute(
            "SELECT lane FROM metadata.permit_policy WHERE lane=ANY(%s)",
            (list(REQUIRED_LANES),),
        )
        if {row["lane"] for row in cursor.fetchall()} != REQUIRED_LANES:
            raise RuntimeError("Missing shared capacity policy")
        cursor.execute("SELECT 1 FROM metadata.auth_accounts LIMIT 1")
        if not cursor.fetchone():
            raise RuntimeError("Bootstrap must create the first administrator")


def load_profile(runtime: RuntimeConfig) -> Deployment | None:
    """Unconfigured launches stay local. Partial profiles cannot fall back."""
    mode = os.getenv("SCHEMII_SERVING_PROFILE")
    enabled = os.getenv("SCHEMII_PRIVATE_REHEARSAL")
    path = os.getenv("SCHEMII_FLEET_CONFIG")
    directory = os.getenv("SCHEMII_PI_DIRECTORY")
    if mode is None and enabled is None and path is None and directory is None:
        return None
    private = enabled == "1" and mode is None
    if (
        (not private and (enabled is not None or mode not in ("cluster", "single")))
        or not path
        or not Path(path).is_absolute()
        or runtime.deployment_mode != DeploymentMode.AUTHENTICATED
        or runtime.developer_inspection
        or os.getenv("SCHEMII_AUTH_ENABLED") != "1"
        or (not private and not os.getenv("SCHEMII_TRUSTED_ORIGINS"))
        or Path("/run/secrets/metadata_migration").exists()
    ):
        raise RuntimeError("Incomplete deployment configuration")
    if private and (
        path != "/run/schemii/fleet.json"
        or directory != "/run/schemii/pi"
        or runtime.target_egress_mode != TargetEgressMode.INTERNAL_ONLY
        or runtime.allowed_target_hosts != ("demo-postgres",)
    ):
        raise RuntimeError("Incomplete isolated fleet configuration")
    try:
        data = Path(path).read_bytes()
        if mode == "single":
            if directory is not None:
                raise ValueError()
            return Deployment.model_validate_json(data)
        if (
            not directory
            or not Path(directory).is_absolute()
            or os.getenv("SCHEMII_PI_PROTOTYPE_URL") is not None
        ):
            raise ValueError()
        fleet = Fleet.model_validate_json(data)
        fleet.validate_offer(private=private)
        return fleet
    except (OSError, ValueError):
        raise RuntimeError("Invalid deployment manifest or runtime selection") from None
