"""Schemoo semantic modeling frontend on the shared application server."""

from pathlib import Path

from fastapi import FastAPI, Request, Response

from schemii.common.frontend import PackagedAssets


def install_schemoo_frontend(application: FastAPI) -> None:
    web = Path(__file__).resolve().parent / "web"
    packaged = PackagedAssets(web)
    application.mount("/schemoo-assets", packaged, name="schemoo-assets")

    @application.api_route("/schemoo", methods=["GET", "HEAD"], include_in_schema=False)
    async def model_page(request: Request) -> Response:
        return await packaged.get_response("index.html", request.scope)
