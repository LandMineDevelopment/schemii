"""Translate model and source failures for authoring and reporting clients."""

from contextlib import contextmanager

from schemii.common.api.errors import ApiProblem
from schemii.common.api.targets import target_api_problem
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.errors import GatewayError
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.connections.file_http import snapshot_problem, working_problem
from schemii.common.connections.operations import TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.common.query_executions.errors import ConsoleServiceError

from .store import (
    ModelConflictError, ModelDocumentLimitError, ModelInUseError, ModelLimitError,
    ModelNotFoundError, ModelStorageUnavailableError, PreviewNameConflictError,
)


@contextmanager
def api_errors():
    try:
        yield
    except TargetChangedError as error:
        raise ApiProblem(409, "model_source_changed", "The database connection changed. Reload its source.") from error
    except ConnectionTargetForbiddenError as error:
        raise ApiProblem(403, error.code, str(error)) from error
    except BackendUnavailableError as error:
        raise ApiProblem(503, error.code, str(error)) from error
    except (ModelNotFoundError, ConnectionNotFoundError) as error:
        raise ApiProblem(404, "model_source_not_found", str(error)) from error
    except ModelInUseError as error:
        raise ApiProblem(409, "model_in_use", str(error), details={"dashboards": error.dashboards}) from error
    except ModelConflictError as error:
        raise ApiProblem(409, "model_revision_conflict", str(error), details={"currentRevision": error.current_revision}) from error
    except PreviewNameConflictError as error:
        raise ApiProblem(409, "preview_name_conflict", str(error)) from error
    except ModelLimitError as error:
        raise ApiProblem(409, "model_limit_reached", str(error), limit_event=LimitEventNotice(
            resource="semantic_models", limit_name="resources.maximum_models_per_user", configured_limit=error.limit)) from error
    except ModelDocumentLimitError as error:
        raise ApiProblem(413, "model_document_limit_reached", str(error), limit_event=LimitEventNotice(
            resource="semantic_model_document", limit_name="resources.maximum_model_document_bytes", configured_limit=error.limit)) from error
    except ModelStorageUnavailableError as error:
        raise ApiProblem(503, "model_storage_unavailable", str(error), retryable=True) from error
    except (SnapshotError, SnapshotReadError) as error:
        raise snapshot_problem(error) from error
    except WorkingError as error:
        raise working_problem(error) from error
    except GatewayError as error:
        raise target_api_problem(error) from error
    except ConsoleServiceError as error:
        raise error.as_problem() from error
