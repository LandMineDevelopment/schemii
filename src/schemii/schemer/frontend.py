"""Schemer report studio on the unified application origin."""
from pathlib import Path

from fastapi import FastAPI, Request, Response

from schemii.common.frontend import PackagedAssets

SCHEMER_IMPORT_MAP = '{"imports":{"#common/":"/assets/common/","#model/":"/schemoo-assets/"}}'


def install_schemer_frontend(application: FastAPI) -> None:
    web = Path(__file__).resolve().parent / "web"
    packaged = PackagedAssets(web)
    application.mount("/schemer-assets", packaged, name="schemer-assets")

    @application.api_route("/schemer", methods=["GET", "HEAD"], include_in_schema=False)
    async def report_page(request: Request) -> Response:
        return await packaged.get_response("index.html", request.scope)
