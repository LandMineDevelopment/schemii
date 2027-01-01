"""Keep shared data models usable without loading the HTTP server."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .errors import ApiProblem, install_api_error_handlers
    from .middleware import install_api_middleware
    from .routes import router

__all__ = [
    "ApiProblem",
    "install_api_error_handlers",
    "install_api_middleware",
    "router",
]


def __getattr__(name: str):
    if name in ("ApiProblem", "install_api_error_handlers"):
        from . import errors

        return getattr(errors, name)
    if name == "install_api_middleware":
        from .middleware import install_api_middleware

        return install_api_middleware
    if name == "router":
        from .routes import router

        return router
    raise AttributeError(name)
