"""Measure the signed owner's cold imports on a build host. See docs/android-sqlite-owner.md."""

from hashlib import sha256
from importlib import import_module
from importlib.machinery import ExtensionFileLoader
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[5]
LOCK = ROOT / "dev/android-owner.lock.json"
SCRATCH = ROOT / "dev/android-scratch.lock.json"
NATIVE = Path(__file__).resolve().parent / "native"


def digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def check_inputs(host: Path, site: Path, lock: dict) -> None:
    for name, expected in lock["host"]["sha256"].items():
        if digest(host / name) != expected:
            raise ValueError(f"Unpaired owner input: {name}")
    versions = {
        dist.name.lower().replace("_", "-"): dist.version
        for dist in distributions(path=[str(site)])
    }
    expected = {name: item["version"] for name, item in lock["packages"].items()}
    if versions != expected:
        raise ValueError("Expected an isolated target with exactly the locked packages")


def graph(host: Path, site: Path) -> dict:
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise ValueError("Run with python -ISB")
    lock = json.loads(LOCK.read_bytes())
    scratch = json.loads(SCRATCH.read_bytes())
    lock["host"]["sha256"].update(scratch["host"]["sha256"])
    check_inputs(host, site, lock)
    os.environ["PSYCOPG_IMPL"] = "c"
    sys.path.extend(map(str, (ROOT / "src", host, site)))
    modules: dict[str, list[str]] = {}
    sources: dict[str, str] = {}
    native = set()
    seen: set[str] = set()
    packages = {name.replace("-", "_") for name in lock["packages"]}

    def record(stage: str) -> None:
        added = modules[stage] = sorted(sys.modules.keys() - seen - {"__main__"})
        seen.update(added)
        for name in added:
            module = sys.modules[name]
            top = name.partition(".")[0]
            if top == "schemii" or top in ("sqlite_ipc", "sqlite_owner"):
                root = ROOT if top == "schemii" else host
                if not module.__file__:
                    raise ValueError(f"Missing build source: {name}")
                path = Path(module.__file__).resolve()
                key = path.relative_to(root).as_posix()
                if top != "schemii" and key not in lock["host"]["sha256"]:
                    raise ValueError(f"Unpinned phone module: {name}")
                if (
                    top == "schemii"
                    and not key.startswith("src/schemii/common/")
                    and name != top
                ):
                    raise ValueError(f"Product import: {name}")
                sources[key] = digest(path)
            elif (
                name.startswith("_sysconfigdata_")
                and module.__file__
                and Path(module.__file__).parent == Path(os.__file__).parent
            ):
                continue  # Generated per CPython build, outside stdlib_module_names.
            elif (
                top.startswith("_cython_") or top == "cython_runtime"
            ) and not getattr(module, "__file__", None):
                continue  # In-memory Cython runtime from psycopg-c's generated C.
            elif top not in sys.stdlib_module_names | packages:
                raise ValueError(f"Unpackaged module: {name}")
            if isinstance(getattr(module, "__loader__", None), ExtensionFileLoader):
                native.add(name)

    record("buildToolAndInterpreter")
    executor = import_module("schemii.common.sqlite.android.executor")
    if executor.CONTRACT != lock["protocol"]:
        raise ValueError("Unpaired Schemii protocol")
    # Isolated CPython may request ASCII before it has any import paths.
    import_module("encodings.ascii")
    import_module("encodings.utf_8")
    record("bootstrap")
    control = import_module("sqlite_ipc.control")
    if control.V1 != executor.CONTRACT:
        raise ValueError("Unpaired host protocol")
    # Both manifest decoders lazy-load the timestamp parser at first acquisition.
    from datetime import datetime

    stamp = "2026-12-31T03:04:05Z"
    formats = (
        import_module("sqlite_owner.evidence").STAMP,
        import_module("schemii.common.sqlite.android.inventory").STAMP,
    )
    for fmt in formats:
        if datetime.strptime(stamp, fmt).strftime(fmt) != stamp:
            raise ValueError("Incompatible owner inventory timestamp")
    record("hostControl")
    executor._read_probe()
    import_module("schemii.common.sqlite.adapter")
    import_module("schemii.common.sqlite.android.vfs")
    import_module("sqlite_owner.arena")
    record("read")
    if any(name.startswith("psycopg") for name in sys.modules):
        raise ValueError("Read path loaded the metadata driver")
    executor._metadata_probe()
    import_module("schemii.common.connections.owner_handoff")
    record("metadata")
    extensions = {name for name in native if name.partition(".")[0] in packages}
    if extensions != set(lock["initializers"]):
        raise ValueError(f"Unpaired native modules: {sorted(extensions)}")
    return {
        "scope": "build-host cold imports only",
        "python": sys.version.split()[0],
        "lockSha256": digest(LOCK),
        "scratchLockSha256": digest(SCRATCH),
        "bindingSha256": {
            str(NATIVE.relative_to(ROOT) / name): digest(NATIVE / name)
            for name in ("binding.c", "binding.h", "module.c")
        },
        "firstLoaded": modules,
        "sourceSha256": sources,
        "hostExtensions": sorted(native),
    }


if __name__ == "__main__":
    host_dir, site_dir = sys.argv[1:]
    result = graph(Path(host_dir).resolve(), Path(site_dir).resolve())
    print(json.dumps(result, sort_keys=True, indent=2))
