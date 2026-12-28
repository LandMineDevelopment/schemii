"""An operator proof must bind every stopped process to the same launch."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from operator_plan import stopped
from plan import fleet as topology
from report import Refused, fingerprint, fleet, save
import transition


class Transitions(unittest.TestCase):
    def setUp(self):
        self.config = topology(
            3,
            2,
            [8101],
            "file:3",
            {"snapshot_id": "frozen", "generation": 1},
            {"writable_id": "working"},
        )
        self.config.update(epoch=2, single_route=str(uuid4()))

    def test_proof_matches_launch_and_source_profile(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "fleet.json"
            source.write_text(json.dumps(self.config))
            self.assertEqual(fleet(source), self.config)
            source.write_text(json.dumps(dict(self.config, epoch=1)))
            with self.assertRaises(Refused):
                fleet(source)
        image = "sha256:" + "f" * 64
        for target, names in (
            ("cluster", ["app-single"]),
            ("single", ["app-0", "app-1", "app-2"]),
        ):
            prior = [str(i + 1) * 64 for i in range(len(names))]
            record = stopped(
                self.config,
                target,
                "launch",
                image,
                prior,
                [
                    f"launch {name} {ident} {image} exited 143 false"
                    for name, ident in zip(names, prior)
                ],
            )
            self.assertEqual(
                str(transition.stop_record(self.config, target, record)[0]),
                record["proof"],
            )
            for bad in (
                dict(deployment_id=str(uuid4())),
                dict(epoch=record["epoch"] + 1),
                dict(stopped=record["stopped"][:-1]),
            ):
                with (
                    self.subTest(target=target, mutation=next(iter(bad))),
                    self.assertRaises(Refused),
                ):
                    transition.stop_record(self.config, target, record | bad)

    def test_old_withdrawal_never_retires_a_replacement(self):
        rows = [
            dict(
                route_id=UUID(app["route_id"]),
                service_id=UUID(app["service_id"]),
                incarnation=uuid4(),
                state="draining",
                live=True,
            )
            for app in self.config["apps"]
        ]
        observed = transition.roster(self.config, rows, retired=False)
        with (
            TemporaryDirectory() as directory,
            patch.object(transition, "EVIDENCE", Path(directory)),
        ):
            for i, row in enumerate(rows):
                row.update(state="retired", observed=True, joined=True)
                save(
                    Path(directory),
                    f"withdraw-{i}.json",
                    {"boot": fingerprint(row["incarnation"].hex)},
                )
            self.assertEqual(
                transition.roster(self.config, rows[::-1], retired=True), observed
            )
            for edit in (
                dict(incarnation=uuid4()),
                dict(observed=False),
                dict(joined=False),
            ):
                with self.subTest(field=next(iter(edit))), self.assertRaises(Refused):
                    transition.roster(
                        self.config, [rows[0] | edit, *rows[1:]], retired=True
                    )


if __name__ == "__main__":
    unittest.main()
