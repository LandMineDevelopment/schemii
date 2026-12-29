"""Version-one authored design downloads keep their exact public representation."""

import hashlib
import json
from unittest import TestCase

from schemii.common.backends.design import SchemiiDesignContent, design_fingerprint
from schemii.schemii.designs.models import SchemiiDesign, SchemiiDesignExportRequest
from schemii.schemii.designs.service import export_design


def saved_design(count=1):
    content = SchemiiDesignContent.model_validate(
        dict(
            tables=[
                dict(
                    id=f"table_{i:032x}",
                    name=f"items_{i}",
                    columns=[
                        dict(
                            id=f"column_{2 * i:032x}",
                            name="id",
                            dataType="integer",
                            nullable=False,
                            notNullConstraintName="required_id",
                        ),
                        dict(
                            id=f"column_{2 * i + 1:032x}", name="café", dataType="text"
                        ),
                    ],
                )
                for i in range(count)
            ],
            types=[
                dict(
                    id="type_" + "1" * 32,
                    definition="CREATE TYPE mood AS ENUM ('bien')",
                )
            ],
            functions=[
                dict(
                    id="function_" + "2" * 32,
                    definition="CREATE FUNCTION audit() RETURNS trigger LANGUAGE plpgsql "
                    "AS $$ BEGIN RETURN NEW; END $$",
                )
            ],
            triggers=[
                dict(
                    id="trigger_" + "3" * 32,
                    definition="CREATE TRIGGER log BEFORE INSERT ON items_0 "
                    "FOR EACH ROW EXECUTE FUNCTION audit()",
                )
            ],
        )
    )
    return SchemiiDesign(
        workspace_id="ws_" + "a" * 32,
        revision=7,
        content=content,
        fingerprint=design_fingerprint(content),
    )


class DesignExport(TestCase):
    def test_authored_json_preserves_bytes_and_omits_derived_fields(self):
        design = saved_design()
        result = export_design(
            design,
            SchemiiDesignExportRequest(
                expected_design_revision=7, format="schemii_json"
            ),
        )
        self.assertEqual(result.file_name, f"schemii-{design.workspace_id}-r7.json")
        self.assertEqual(result.media_type, "application/json")
        self.assertEqual(
            result.sha256, hashlib.sha256(result.content.encode()).hexdigest()
        )
        # Digest of the original pretty-printed UTF-8 download, including its final LF.
        self.assertEqual(
            result.sha256,
            "2d2e5c77c155064681542b68dc3719819d3ae9c99701ea44ca158d46fc30f3d5",
        )
        content = json.loads(result.content)["content"]
        for kind in ("types", "functions", "triggers"):
            self.assertEqual(set(content[kind][0]), {"id", "definition"})
        named, unnamed = content["tables"][0]["columns"]
        self.assertEqual(named["notNullConstraintName"], "required_id")
        self.assertNotIn("notNullConstraintName", unnamed)
