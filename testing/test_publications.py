"""Offline registration proofs. No native storage or network access."""

from dataclasses import replace
import unittest

from schemii.common.admin_config import AdminConfig
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.files import FileRegistration
from schemii.common.backends.registry import BackendRegistry
from schemii.common.connections.models import (
    ManagedFileMetadata,
    ManagedSnapshotMetadata,
)
from schemii.common.connections.store import new_file
from schemii.common.metadata.publications import Edition


class PublicationTests(unittest.TestCase):
    def test_evidence_is_immutable_and_independent_of_saved_aliases(self):
        registry = BackendRegistry.from_config(AdminConfig())
        self.addCleanup(registry.close)
        for record in (
            FileRegistration(
                ManagedSnapshotMetadata(
                    backend="sqlite",
                    profile_version=1,
                    name="Notes",
                    snapshot_id="snapshot_" + "a" * 32,
                    generation=1,
                ),
                "c" * 64,
            ),
            FileRegistration(
                ManagedFileMetadata(
                    backend="duckdb",
                    profile_version=1,
                    name="Notes",
                    resource_id="resource_" + "b" * 32,
                    generation=1,
                )
            ),
        ):
            with self.subTest(record.metadata.backend):
                alias = new_file(record.metadata, sha256=record.sha256)
                provider = registry.saved_registration(alias.public_profile())
                edition = Edition.from_registration(provider, record)
                self.assertEqual(edition, Edition.from_target(provider, alias))
                self.assertNotIn(edition.proof.hex(), repr(edition))
                self.assertNotEqual(
                    edition,
                    Edition.from_registration(
                        provider,
                        replace(
                            record,
                            metadata=record.metadata.model_copy(
                                update={"generation": 2}
                            ),
                        ),
                    ),
                )
                if record.sha256:
                    self.assertNotEqual(
                        edition,
                        Edition.from_registration(
                            provider, replace(record, sha256="d" * 64)
                        ),
                    )
                with self.assertRaises(BackendUnavailableError):
                    replace(provider, immutable_proof=None)
