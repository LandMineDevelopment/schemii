"""Private launcher proof protocol. No raw responses, request data or exception text."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep
from uuid import UUID

START = monotonic()
STAGES = ("ready", "churn", "restored")
SECRETS = Path("/run/secrets")
EVIDENCE = Path("/evidence")
CONFIG = Path("/run/schemii/fleet.json")
ADMIN = "fleet-admin"
AUTHOR = "fleet-author"
_step = "inputs"


class Refused(Exception):
    pass


def check(condition, code):
    if not condition:
        raise Refused(code)


def emit(**fields):
    print(
        json.dumps(
            dict(
                stage=_step,
                at=datetime.now(timezone.utc).isoformat(),
                elapsedMs=round(1000 * (monotonic() - START)),
                **fields,
            )
        ),
        flush=True,
    )


def stage(label):
    global _step
    _step = label
    emit(status="started")


def run(main):
    os.umask(0o007)
    try:
        main(*sys.argv[1:])
    except Exception as error:
        # Keep diagnostics useful without exception messages, SQL or credentials.
        frame = error.__traceback__
        locations = []
        while frame:
            file = Path(frame.tb_frame.f_code.co_filename).name
            if file in {
                "verify.py",
                "observe.py",
                "report.py",
                "bootstrap.py",
                "upgrade.py",
                "transition.py",
                "listener.py",
            }:
                locations.append(f"{file}#{frame.tb_lineno}")
            frame = frame.tb_next
        emit(
            status="failed",
            reason=error.args[0]
            if isinstance(error, Refused)
            else type(error).__name__,
            locations=locations,
        )
        raise SystemExit(1) from None
    emit(status="passed")


def fleet(path=CONFIG):
    config = json.loads(path.read_bytes())
    apps = config["apps"]
    operator = "single_route" in config
    check(
        type(config["epoch"]) is int
        and config["epoch"] == (2 if operator else 1)
        and apps
        and config["origins"]
        and config["pi"],
        "missing_cohort",
    )
    routes = [a["route_id"] for a in apps]
    if operator:
        routes.append(config["single_route"])
    check(len(set(routes)) == len(routes), "duplicate_route")
    check(len({a["service_id"] for a in apps}) == len(apps), "duplicate_service")
    check(
        [i for i, a in enumerate(apps) if a["store_authority"]] == [len(apps) - 1],
        "wrong_file_owner",
    )
    for key in [
        config["deployment_id"],
        apps[-1]["store_authority"],
        *config["pi"],
        *routes,
        *(x["service_id"] for x in apps),
    ]:
        check(str(UUID(key)) == key and UUID(key).int, "invalid_identity")
    return config


PACKAGES = tuple(
    f"schemii.{name}.metadata.migrations"
    for name in ("common", "schemii", "schemoo", "schemer")
)


def contract_for(config, epoch):
    from schemii.common.metadata.membership import ClusterContract

    return ClusterContract.for_packages(
        PACKAGES,
        deployment_id=UUID(config["deployment_id"]),
        epoch=epoch,
        key_version=config["key_version"],
        policy_version=config["policy_version"],
    )


def surviving(values, phase):
    return values[1:] if phase == "churn" and len(values) > 1 else values


def fingerprint(value):
    return sha256(value.encode("ascii")).hexdigest()


def save(root, name, record):
    # Exclusive creation and atomic publication across the private bind.
    pending = root / (name + ".new")
    with pending.open("x", encoding="ascii") as target:
        json.dump(record, target)
    pending.rename(root / name)


def await_record(root, name, seconds=8):
    end = monotonic() + seconds
    while not (root / name).exists():
        check(monotonic() < end, "barrier_timeout")
        sleep(0.025)
    return json.loads((root / name).read_bytes())


def metadata(lane):
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.conninfo import conninfo_to_dict

    config = conninfo_to_dict(os.environ["SCHEMII_METADATA_DSN"])
    check(
        config.get("host") == "metadata-postgres"
        and config.get("dbname") == "schemii"
        and config.get("port", "5432") == "5432",
        "unexpected_metadata_endpoint",
    )
    # Ignore all DSN overrides. Only these fixed disposable endpoints are allowed.
    return psycopg.connect(
        host="metadata-postgres",
        port=5432,
        dbname="schemii",
        user="schemii_metadata_" + lane,
        password=(SECRETS / ("metadata_" + lane)).read_text().strip(),
        sslmode="disable",
        connect_timeout=3,
        row_factory=dict_row,
        application_name="fleet-proof-" + lane,
        options="-c statement_timeout=15000 -c lock_timeout=1500",
    )
