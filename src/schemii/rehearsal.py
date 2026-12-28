"""Isolated application entry for the disposable fleet. No public cluster switch."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from schemii.common.admin_config import AdminConfig
from schemii.common.api.runtime import DeploymentMode, RuntimeConfig, TargetEgressMode
from schemii.common.backends.placement import Locality
from schemii.common.backends.registry import Registration
from schemii.common.metadata.capacity import LANES, ClusterMetadata, MetadataBudget
from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.custody import Custody
from schemii.common.metadata.factory import MetadataRepositories
from schemii.common.metadata.member_lease import MemberLease
from schemii.common.metadata.membership import (
    ClusterContract,
    MemberIdentity,
    Membership,
)
from schemii.common.metadata.publications import LIVE
from schemii.common.metadata.routing import Routes
from schemii.common.tasks import join
from schemii.rehearsal_ingress import serve
from schemii.schemii.working_claims import require_clear
from schemii.services import ApplicationServices, build_metadata

_MANIFEST = "/run/schemii/fleet.json"
_POLICIES = frozenset(
    {"target", "monitor", "retained", "report", "report-export", "bulk", "ai-turn"}
)


class Edition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    backend: str = Field(min_length=1, max_length=64)
    profile_version: PositiveInt = Field(alias="profileVersion")
    resource_id: str = Field(alias="resourceId", min_length=1, max_length=128)
    generation: PositiveInt


class Rehearsal(BaseModel):
    """One app's read-only launch document, never a client or deployment-wide list."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    deployment_id: UUID
    epoch: PositiveInt
    policy_version: Literal["fleet-v1"]
    key_version: Literal["fleet-v1"]
    service_id: UUID
    route_id: UUID
    roles: tuple[Literal["api", "bulk", "custody"], ...]
    store_authority: UUID | None
    immutable: tuple[Edition, ...]

    @classmethod
    def load(cls, runtime: RuntimeConfig) -> Rehearsal | None:
        enabled = os.getenv("SCHEMII_PRIVATE_REHEARSAL")
        path = os.getenv("SCHEMII_FLEET_CONFIG")
        if enabled is None and path is None:
            return None
        if (
            enabled != "1"
            or path != _MANIFEST
            or runtime.deployment_mode != DeploymentMode.AUTHENTICATED
            or runtime.target_egress_mode != TargetEgressMode.INTERNAL_ONLY
            or runtime.allowed_target_hosts != ("demo-postgres",)
            or runtime.developer_inspection
            or os.getenv("SCHEMII_AUTH_ENABLED") != "1"
            or os.getenv("SCHEMII_PI_PROTOTYPE_URL")
            or os.getenv("SCHEMII_PI_DIRECTORY") != "/run/schemii/pi"
            or Path("/run/secrets/metadata_migration").exists()
        ):
            raise RuntimeError("Incomplete private fleet configuration")
        try:
            document = cls.model_validate_json(Path(path).read_bytes())
        except (OSError, ValueError):
            raise RuntimeError("Invalid private fleet manifest") from None
        expected = {"api", "bulk"}
        if document.store_authority is not None:
            expected.add("custody")
        if (
            set(document.roles) != expected
            or len(document.roles) != len(expected)
            or len(set(document.immutable)) != len(document.immutable)
        ):
            raise RuntimeError("Inconsistent private fleet roles or editions")
        return document

    @asynccontextmanager
    async def admit(
        self, admin: AdminConfig, packages: tuple[str, ...]
    ) -> AsyncIterator[MetadataRepositories]:
        config = MetadataConfig.from_env()
        if config is None:
            raise RuntimeError("Fleet members require durable metadata")
        contract = ClusterContract.for_packages(
            packages,
            deployment_id=self.deployment_id,
            epoch=self.epoch,
            policy_version=self.policy_version,
            key_version=self.key_version,
        )
        identity = MemberIdentity(self.service_id, self.route_id, self.roles)
        with closing(
            ClusterMetadata.create(
                config,
                mode="direct",
                budget=MetadataBudget(),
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
            holder = Custody(routes, require_clear).attach(authority, provider)
            sources.custodians = (holder,)

        await member.activate()
        try:
            if self.store_authority is not None:
                await join(
                    asyncio.create_task(
                        asyncio.to_thread(attach, stores[0], self.store_authority)
                    )
                )
            async with serve(application, member, concurrency=1):
                await join(
                    asyncio.create_task(asyncio.to_thread(self._published, routes))
                )
                yield
        finally:
            for holder in sources.custodians:
                if member.live:
                    await join(asyncio.create_task(asyncio.to_thread(holder.detach)))

    def _published(self, routes: Routes) -> None:
        """Unavailable or outdated managed editions cannot pass rehearsal readiness."""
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
            (list(_POLICIES),),
        )
        if {row["lane"] for row in cursor.fetchall()} != _POLICIES:
            raise RuntimeError("Missing shared capacity policy")
        cursor.execute("SELECT 1 FROM metadata.auth_accounts LIMIT 1")
        if not cursor.fetchone():
            raise RuntimeError("Bootstrap must create the first administrator")
