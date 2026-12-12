"""Serve the packaged Schemii frontend from the unified application."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from schemii.common.frontend import PackagedAssets


def install_schemii_frontend(application: FastAPI) -> None:
    """Mount Schemii's buildless web assets and root document."""
    web_directory = Path(__file__).resolve().parent / "web"
    index_file = web_directory / "index.html"
    system_map_file = web_directory / "system-map.html"
    assets_directory = web_directory / "assets"
    if (
        not index_file.is_file()
        or not system_map_file.is_file()
        or not assets_directory.is_dir()
    ):
        raise RuntimeError("Packaged Schemii frontend assets are unavailable")

    application.mount(
        "/assets",
        PackagedAssets(assets_directory),
        name="schemii-assets",
    )

    @application.api_route("/", methods=("GET", "HEAD"), include_in_schema=False)
    async def schemii_frontend() -> FileResponse:
        return FileResponse(index_file, media_type="text/html")

    async def schemii_system_map() -> FileResponse:
        """One document selects its initial lens from the requested path."""
        return FileResponse(system_map_file, media_type="text/html")

    for path, name in (
        ("/api-map", "schemii_api_map"),
        ("/db-map", "schemii_db_map"),
        ("/system-map", "schemii_system_map"),
    ):
        application.add_api_route(
            path, schemii_system_map, methods=("GET", "HEAD"), name=name, include_in_schema=False
        )
