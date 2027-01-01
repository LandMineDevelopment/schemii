"""Keep restricted metadata sessions independent of application repositories."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .factory import MetadataRepositories, create_metadata_repositories
    from .models import Principal, get_current_principal

__all__ = [
    "MetadataRepositories",
    "Principal",
    "create_metadata_repositories",
    "get_current_principal",
]


def __getattr__(name: str):
    if name in ("MetadataRepositories", "create_metadata_repositories"):
        from . import factory

        return getattr(factory, name)
    if name in ("Principal", "get_current_principal"):
        from . import models

        return getattr(models, name)
    raise AttributeError(name)
