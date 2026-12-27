"""Read-only managed DuckDB databases."""

from pathlib import Path


DATABASE = Path("/run/schemii/managed/duckdb")
SETTINGS = {
    "threads": 1,
    "memory_limit": "64MiB",
    # Setting temp_directory and disabling external access together depends
    # on native option ordering. Give the spill manager zero bytes instead.
    "max_temp_directory_size": "0B",
    "enable_external_access": False,
    "allow_community_extensions": False,
    "autoload_known_extensions": False,
    "autoinstall_known_extensions": False,
    "python_enable_replacements": False,
}
