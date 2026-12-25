"""Bounded source-derived call topology for the unified developer system map."""

from __future__ import annotations

import ast
import hashlib
import inspect
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeAlias, get_args, get_type_hints
from starlette.background import BackgroundTasks

from fastapi import FastAPI
from pydantic import BaseModel

from schemii.common.backends.registry import BackendRegistry
from schemii.common.route_contexts import public_route_contexts
from schemii.common.source_inspection import (
    SourceAnalysis,
    SourceInspectionLimits,
    SourceControlContext,
    SourceRegistry,
    attribute_parts,
    call_argument_bindings,
    callable_signature,
    direct_call_sites,
    is_first_party,
    pydantic_model_tree,
)


DEVELOPER_SYSTEM_PATH = "/_developer/system"
_MAX_ROUTES = 256
# With SQLite design editing, the configured PostgreSQL + Pi graph uses
# 1,459 callables, 2,038 objects and 2,778,354 source characters.
_MAX_CALLABLES = 1504
# The packaged application adds runtime objects beyond the configured fixture.
MAX_OBJECTS = 2048
_MAX_CALL_DEPTH = 10
_MAX_CALLS_PER_CALLABLE = 128
# The authenticated PostgreSQL + Pi composition currently has 99 runtime field
# bindings. Keep room for that installed graph and modest growth beyond it.
_MAX_BINDINGS = 128
_MAX_BINDING_DEPTH = 5
_MAX_MODELS_PER_ROUTE_ROLE = 32
_MAX_JOURNEY_NODES = 768
_JOURNEY_STAGES = ("api", "internals", "database", "response")
_IterationContainer: TypeAlias = (
    ast.For | ast.AsyncFor | ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
)


def _annotation_types(annotation: object) -> list[type[object]]:
    if inspect.isclass(annotation):
        return [annotation]
    discovered: list[type[object]] = []
    for argument in get_args(annotation):
        discovered.extend(_annotation_types(argument))
    return list(dict.fromkeys(discovered))


def _type_hints(subject: object) -> dict[str, object]:
    try:
        return get_type_hints(subject)
    except (NameError, TypeError):
        return {}


def _implementation_kind(subject_type: type[object]) -> str:
    name = subject_type.__name__
    if "Repository" in name:
        return "repository-implementation"
    if issubclass(subject_type, BackendRegistry) or "Gateway" in name:
        return "gateway-implementation"
    if "Service" in name:
        return "service-implementation"
    return "runtime-component"


def _contract_kind(subject_type: type[object]) -> str:
    name = subject_type.__name__
    if "Repository" in name:
        return "repository-contract"
    if "Gateway" in name:
        return "gateway-contract"
    return "interface-contract"


def _contained_first_party_instances(value: object) -> list[object]:
    if is_first_party(type(value)):
        return [value]
    if isinstance(value, (tuple, list)):
        return [item for item in value if is_first_party(type(item))]
    return []


@dataclass(frozen=True)
class ResolvedCall:
    subject: object | None
    resolution: str


class RuntimeBindingIndex:
    """Index installed component types without serializing their runtime values."""

    def __init__(
        self, services: object, registry: SourceRegistry,
        *, application_state: Mapping[str, object] | None = None,
    ) -> None:
        self.registry = registry
        self.services = services
        self.top_level = dict(vars(services))
        self.application_state = {"services": services, **(application_state or {})}
        self.field_types: dict[tuple[type[object], str], tuple[type[object], ...]] = {}
        self.runtime_fields: dict[tuple[int, str], tuple[object, ...]] = {}
        self.null_fields: set[tuple[type[object], str]] = set()
        self.contracts_by_type: dict[type[object], set[type[object]]] = {}
        self.instances_by_type: dict[type[object], object] = {}
        self.bindings: list[dict[str, Any]] = []
        self.truncated = False
        self._seen: set[int] = set()
        self._binding_keys: set[tuple[str, str, tuple[str, ...]]] = set()
        self._iteration_containers: dict[object, tuple[_IterationContainer, ...]] = {}
        self._visit(services, path="services", depth=0)
        for name, instance in self.application_state.items():
            self._visit(instance, path=f"state.{name}", depth=0)

    def _source_tree(self, subject: object) -> ast.Module | None:
        return self.registry.source_tree(subject)

    def _source_iterations(self, subject: object) -> tuple[_IterationContainer, ...]:
        if subject not in self._iteration_containers:
            tree = self._source_tree(subject)
            self._iteration_containers[subject] = tuple(
                node for node in ast.walk(tree)
                if isinstance(node, (
                    ast.For, ast.AsyncFor, ast.ListComp, ast.SetComp,
                    ast.DictComp, ast.GeneratorExp,
                ))
            ) if tree is not None else ()
        return self._iteration_containers[subject]

    def _annotations(self, owner_type: type[object]) -> dict[str, object]:
        annotations = _type_hints(owner_type)
        constructor_annotations = _type_hints(owner_type.__init__)
        for name, annotation in constructor_annotations.items():
            if name not in {"return", "self", "cls"}:
                annotations.setdefault(name, annotation)
                annotations.setdefault(f"_{name}", annotation)
        return annotations

    def _visit(self, instance: object, *, path: str, depth: int) -> None:
        if depth > _MAX_BINDING_DEPTH or id(instance) in self._seen:
            return
        instance_type = type(instance)
        if not is_first_party(instance_type):
            return
        self._seen.add(id(instance))
        self.instances_by_type.setdefault(instance_type, instance)
        owner_id = self.registry.register(
            instance_type,
            kind=_implementation_kind(instance_type),
        )
        if owner_id is None:
            self.truncated = True
            return
        try:
            attributes = vars(instance)
        except TypeError:
            return
        annotations = self._annotations(instance_type)
        for attribute, value in attributes.items():
            if value is None:
                self.null_fields.add((instance_type, attribute))
            children = _contained_first_party_instances(value)
            if not children:
                continue
            child_types = tuple(dict.fromkeys(type(child) for child in children))
            self.field_types[(instance_type, attribute)] = child_types
            self.runtime_fields[(id(instance), attribute)] = tuple(children)
            contracts = tuple(
                contract for contract in _annotation_types(annotations.get(attribute))
                if is_first_party(contract) and getattr(contract, "_is_protocol", False)
            )
            for child_type in child_types:
                self.contracts_by_type.setdefault(child_type, set()).update(contracts)
            implementation_ids = tuple(
                item
                for item in (
                    self.registry.register(
                        child_type,
                        kind=_implementation_kind(child_type),
                    )
                    for child_type in child_types
                )
                if item is not None
            )
            contract_ids = tuple(
                item
                for item in (
                    self.registry.register(contract, kind=_contract_kind(contract))
                    for contract in _annotation_types(annotations.get(attribute))
                    if is_first_party(contract)
                    and getattr(contract, "_is_protocol", False)
                )
                if item is not None
            )
            key = (owner_id, attribute, implementation_ids)
            if key not in self._binding_keys:
                if len(self.bindings) >= _MAX_BINDINGS:
                    self.truncated = True
                else:
                    self._binding_keys.add(key)
                    self.bindings.append(
                        {
                            "ownerObjectId": owner_id,
                            "attribute": attribute,
                            "path": f"{path}.{attribute}",
                            "contractObjectIds": list(contract_ids),
                            "implementationObjectIds": list(implementation_ids),
                        }
                    )
            for child in children:
                self._visit(
                    child,
                    path=f"{path}.{attribute}",
                    depth=depth + 1,
                )

    def matching_types(self, annotation: object) -> list[type[object]]:
        matches: list[type[object]] = []
        for candidate_type, candidate in self.instances_by_type.items():
            for expected in _annotation_types(annotation):
                try:
                    if isinstance(candidate, expected):
                        matches.append(candidate_type)
                        break
                except TypeError:
                    if candidate_type is expected:
                        matches.append(candidate_type)
                        break
        return list(dict.fromkeys(matches))

    def call_boundary(self, subject: object) -> dict[str, str] | None:
        """Classify installed callable ownership from runtime object bindings."""

        owner_type = self._owner_type(inspect.unwrap(subject))
        if owner_type is None or owner_type not in self.instances_by_type:
            return None
        if issubclass(owner_type, BackendRegistry):
            return {
                "stage": "database",
                "role": "database-call",
                "evidence": "installed-backend-registry",
            }
        return {
            "stage": "internals",
            "role": "application-call",
            "evidence": "installed-runtime-component",
        }

    def is_material_unresolved_call(
        self,
        node: ast.AST,
        *,
        callable_subject: object,
        contexts: tuple[SourceControlContext, ...] = (),
    ) -> bool:
        """Identify unresolved expressions that cross a first-party boundary."""

        # Only suppress a proven-null field call when its own truthiness guard
        # encloses it. An unguarded call on None remains a material failure.
        if (self.resolve(node, callable_subject=callable_subject).resolution == "inactive-runtime-field"
                and any(context.kind == "if" and context.label == ast.unparse(node)
                        for context in contexts)):
            return False

        parts = attribute_parts(node)
        if parts and "services" in parts:
            return True
        owner_type = self._owner_type(inspect.unwrap(callable_subject))
        if (
            parts
            and len(parts) >= 3
            and parts[0] in {"self", "cls"}
            and owner_type is not None
            and (owner_type, parts[1]) in self.field_types
        ):
            return True
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Call):
            provider = self.resolve(
                node.value.func,
                callable_subject=callable_subject,
            )
            return provider.subject is not None and is_first_party(provider.subject)
        return False

    def _runtime_types(
        self, node: ast.AST, *, callable_subject: object, depth: int = 0,
    ) -> tuple[type[object], ...]:
        """Follow installed receivers and simple helper returns without running code."""
        if depth > _MAX_BINDING_DEPTH or not callable(callable_subject):
            return ()
        subject = inspect.unwrap(callable_subject)
        parts = attribute_parts(node)
        if parts and len(parts) >= 4 and parts[1:3] == ["app", "state"]:
            instance = self.application_state.get(parts[3])
            if instance is not None and is_first_party(type(instance)):
                instances = (instance,)
                for field in parts[4:]:
                    next_instances = []
                    seen_instance_ids = set()
                    for candidate in instances:
                        for child in self.runtime_fields.get((id(candidate), field), ()):
                            if id(child) not in seen_instance_ids:
                                seen_instance_ids.add(id(child))
                                next_instances.append(child)
                    instances = tuple(next_instances)
                    if not instances:
                        return ()
                return tuple(dict.fromkeys(type(candidate) for candidate in instances))
        if isinstance(node, ast.Name) and node.id in {"self", "cls"}:
            owner = self._owner_type(subject)
            return (owner,) if owner is not None else ()
        if isinstance(node, ast.Name) and node.id in self.top_level:
            # Type-only imports can leave an installed service's annotation unresolved.
            service = type(self.top_level[node.id])
            declared = inspect.get_annotations(subject).get(node.id)
            if declared == service.__name__:
                declared = getattr(subject, "__globals__", {}).get(declared, service)
            if declared is service:
                return (service,)
        if isinstance(node, ast.Attribute):
            return tuple(dict.fromkeys(
                child
                for candidate in self._runtime_types(
                    node.value, callable_subject=callable_subject, depth=depth + 1,
                )
                for child in self.field_types.get((candidate, node.attr), ())
            ))
        # Follow a module helper's return without executing it.
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            return ()
        provider = getattr(subject, "__globals__", {}).get(node.func.id)
        if provider is None or not inspect.isfunction(provider):
            return ()
        value = self._returned_expression(provider)
        if value is None:
            return ()
        return self._runtime_types(value, callable_subject=provider, depth=depth + 1)

    def _returned_expression(self, subject: object) -> ast.AST | None:
        """Read a single return, optionally through one local assignment."""
        tree = self._source_tree(subject)
        if tree is None or not tree.body:
            return None
        root = tree.body[0]
        if not isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        nodes = []
        pending = list(root.body)
        while pending:
            item = pending.pop()
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            nodes.append(item)
            pending.extend(ast.iter_child_nodes(item))
        returned = [item.value for item in nodes if isinstance(item, ast.Return)]
        if len(returned) != 1 or returned[0] is None:
            return None
        value = returned[0]
        if isinstance(value, ast.Name):
            assignments = [
                item.value for item in nodes
                if (isinstance(item, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == value.id
                    for target in item.targets
                )) or (isinstance(item, ast.AnnAssign)
                       and isinstance(item.target, ast.Name) and item.target.id == value.id)
            ]
            value = assignments[0] if len(assignments) == 1 else None
        return value

    def resolve(
        self,
        node: ast.AST,
        *,
        callable_subject: object,
    ) -> ResolvedCall:
        subject = inspect.unwrap(callable_subject)
        globals_by_name = getattr(subject, "__globals__", {})
        owner_type = self._owner_type(subject)
        if isinstance(node, ast.Name):
            return ResolvedCall(globals_by_name.get(node.id), "module")
        if not isinstance(node, ast.Attribute):
            return ResolvedCall(None, "unresolved")

        parts = attribute_parts(node)
        if parts and "services" in parts:
            service_index = parts.index("services")
            remaining = parts[service_index + 1 :]
            if len(remaining) >= 2 and remaining[0] in self.top_level:
                implementations = (type(self.top_level[remaining[0]]),)
                for field in remaining[1:-1]:
                    implementations = tuple(dict.fromkeys(
                        child
                        for implementation in implementations
                        for child in self.field_types.get((implementation, field), ())
                    ))
                methods = list(dict.fromkeys(
                    method for implementation in implementations
                    if (method := getattr(implementation, remaining[-1], None)) is not None
                ))
                if len(methods) == 1:
                    return ResolvedCall(methods[0], "runtime-service")

        if parts and owner_type is not None and parts[0] in {"self", "cls"}:
            if len(parts) == 2:
                return ResolvedCall(
                    getattr(owner_type, parts[1], None),
                    "runtime-owner",
                )
            if len(parts) == 3:
                candidates = [
                    getattr(candidate_type, parts[2], None)
                    for candidate_type in self.field_types.get(
                        (owner_type, parts[1]),
                        (),
                    )
                ]
                candidates = [item for item in candidates if item is not None]
                if len(candidates) == 1:
                    return ResolvedCall(candidates[0], "runtime-field")
                # Per-request objects aren't installed, but a declared field
                # can refer back to an exact installed service type.
                if owner_type not in self.instances_by_type:
                    field = _type_hints(owner_type).get(parts[1])
                    if inspect.isclass(field) and field in self.instances_by_type:
                        method = inspect.getattr_static(field, parts[2], None)
                        if inspect.isfunction(method):
                            return ResolvedCall(method, "field-contract")

        candidates = self._runtime_types(node.value, callable_subject=callable_subject)
        methods = list(dict.fromkeys(
            method for candidate in candidates
            if (method := getattr(candidate, node.attr, None)) is not None
        ))
        if len(methods) == 1:
            return ResolvedCall(methods[0], "runtime-receiver")

        # A field may itself be an installed callable object rather than a
        # method on its owner (for example AuthStore.factory in PostgreSQL).
        field_types = tuple(dict.fromkeys(
            field_type for candidate in candidates
            for field_type in self.field_types.get((candidate, node.attr), ())
        ))
        callables = [
            getattr(field_type, "__call__", None) for field_type in field_types
            if callable(self.instances_by_type.get(field_type))
        ]
        callables = [method for method in callables if method is not None]
        if len(callables) == 1:
            return ResolvedCall(callables[0], "runtime-callable-field")
        if candidates and not field_types and all(
            (candidate, node.attr) in self.null_fields for candidate in candidates
        ):
            return ResolvedCall(None, "inactive-runtime-field")

        if isinstance(node.value, ast.Call):
            provider = self.resolve(
                node.value.func,
                callable_subject=callable_subject,
            ).subject
            if provider is not None:
                if inspect.isclass(provider):
                    method = getattr(provider, node.attr, None)
                    if method is not None:
                        return ResolvedCall(method, "constructed-instance")
                # An unannotated helper can still prove a built-in receiver
                # by returning a literal. Resolve its terminal method without
                # invoking the helper or inventing an application boundary.
                returned = self._returned_expression(provider)
                literal_type = {
                    ast.Dict: dict, ast.List: list, ast.Tuple: tuple, ast.Set: set,
                    ast.DictComp: dict, ast.ListComp: list, ast.SetComp: set,
                }.get(type(returned))
                if isinstance(returned, ast.Constant):
                    literal_type = type(returned.value)
                if literal_type is not None:
                    method = getattr(literal_type, node.attr, None)
                    if method is not None:
                        return ResolvedCall(method, "literal-return")
                return_annotation = _type_hints(provider).get("return")
                if (return_annotation is None and isinstance(returned, ast.Call)
                        and isinstance(returned.func, ast.Attribute)):
                    # A helper may forward the result of one installed service
                    # method. Follow only an unambiguous, concrete return type.
                    receivers = self._runtime_types(returned.func.value, callable_subject=provider)
                    if len(receivers) == 1 and receivers[0] in self.instances_by_type:
                        target = inspect.getattr_static(receivers[0], returned.func.attr, None)
                        if inspect.isfunction(target):
                            result = _type_hints(target).get("return")
                            if inspect.isclass(result) and is_first_party(result):
                                return_annotation = result
                if return_annotation is None:
                    # A proven installed implementation can inherit its return
                    # shape from the protocol on that exact runtime binding.
                    # Never infer contracts from a coincidentally named method.
                    owner = self._owner_type(inspect.unwrap(provider))
                    annotations = {
                        annotation
                        for contract in self.contracts_by_type.get(owner, ())
                        if (method := getattr(contract, getattr(provider, "__name__", ""), None)) is not None
                        if (annotation := _type_hints(method).get("return")) is not None
                    }
                    if len(annotations) == 1:
                        return_annotation = annotations.pop()
                candidate_types = self.matching_types(return_annotation)
                methods = [
                    getattr(candidate_type, node.attr, None)
                    for candidate_type in candidate_types
                ]
                methods = [item for item in methods if item is not None]
                if len(methods) == 1:
                    return ResolvedCall(methods[0], "runtime-provider")
                for contract in _annotation_types(return_annotation):
                    method = getattr(contract, node.attr, None)
                    if method is not None:
                        return ResolvedCall(method, "return-contract")

        if isinstance(node.value, ast.Name):
            global_owner = globals_by_name.get(node.value.id)
            if global_owner is not None:
                method = getattr(global_owner, node.attr, None)
                if method is not None:
                    return ResolvedCall(method, "module")
            local_annotation = _type_hints(subject).get(node.value.id)
            if local_annotation is not None and not self.matching_types(local_annotation):
                # A typed scalar/container receiver is not an installed runtime
                # component merely because one component exposes a method with
                # the same common name (for example ``str.replace``).
                return ResolvedCall(None, "typed-local")
            # A method name alone is not receiver evidence: e.g. a database
            # cursor's execute must never resolve to an installed AI service.

        return ResolvedCall(None, "unresolved")

    def resolve_all(self, node: ast.AST, *, callable_subject: object) -> tuple[ResolvedCall, ...]:
        """Expand a loop over installed components into its actual implementations.

        Method names alone are ambiguous once multiple products implement a
        shared protocol. Match the receiver's enclosing loop/comprehension and
        its bound runtime collection instead of selecting an arbitrary method.
        """
        subject = inspect.unwrap(callable_subject)
        owner_type = self._owner_type(subject)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and owner_type is not None:
            methods = []
            for container in self._source_iterations(subject):
                if not (container.lineno <= getattr(node, "lineno", 0) <= container.end_lineno):
                    continue
                loops = [container] if isinstance(container, (ast.For, ast.AsyncFor)) else container.generators
                for loop in loops:
                    if not isinstance(loop.target, ast.Name) or loop.target.id != node.value.id:
                        continue
                    parts = attribute_parts(loop.iter)
                    if not parts or len(parts) != 2 or parts[0] not in {"self", "cls"}:
                        continue
                    for candidate in self.field_types.get((owner_type, parts[1]), ()):
                        method = getattr(candidate, node.attr, None)
                        if method is not None and method not in methods:
                            methods.append(method)
            if methods:
                return tuple(ResolvedCall(method, "runtime-iteration") for method in methods)
        return (self.resolve(node, callable_subject=subject),)

    @staticmethod
    def _owner_type(subject: object) -> type[object] | None:
        qualname = getattr(subject, "__qualname__", "")
        if "." not in qualname:
            return None
        owner_name = qualname.split(".", 1)[0]
        module = inspect.getmodule(subject)
        candidate = getattr(module, owner_name, None) if module is not None else None
        return candidate if inspect.isclass(candidate) else None


def _control_contexts(
    contexts: tuple[Any, ...],
    *,
    source_start_line: int | None,
) -> list[dict[str, Any]]:
    return [
        {
            "kind": context.kind,
            "label": context.label,
            "line": source_start_line + context.line - 1
            if source_start_line is not None
            else None,
        }
        for context in contexts
    ]


def _call_details(node: ast.Call, called: object) -> dict[str, Any]:
    if not inspect.isclass(called) or not issubclass(called, Exception):
        return {}
    details: dict[str, Any] = {"outcome": True}
    if called.__name__ == "ApiProblem":
        if node.args and isinstance(node.args[0], ast.Constant):
            status_code = node.args[0].value
            if type(status_code) is int:
                details["statusCode"] = status_code
        if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
            code = node.args[1].value
            if isinstance(code, str):
                details["code"] = code
    return details


def _public_methods(subject_type: type[object]) -> list[object]:
    return [
        method
        for name, method in vars(subject_type).items()
        if not name.startswith("_") and inspect.isfunction(method)
    ]


def _annotation_object_ids(
    annotation: object,
    registry: SourceRegistry,
) -> list[str]:
    object_ids: list[str] = []
    for subject_type in _annotation_types(annotation):
        if not is_first_party(subject_type):
            continue
        kind = "model" if issubclass(subject_type, BaseModel) else "class"
        object_id = registry.register(subject_type, kind=kind)
        if object_id is not None:
            object_ids.append(object_id)
    return list(dict.fromkeys(object_ids))


def _signature_contract(
    subject: object,
    registry: SourceRegistry,
) -> dict[str, Any]:
    signature = callable_signature(subject)
    hint_subject = subject.__init__ if inspect.isclass(subject) else subject
    hints = _type_hints(hint_subject)
    parameters = [
        {
            **parameter,
            "objectIds": _annotation_object_ids(
                hints.get(parameter["name"]),
                registry,
            ),
        }
        for parameter in signature["parameters"]
    ]
    return_ids = (
        [object_id]
        if inspect.isclass(subject)
        and (object_id := registry.register(subject)) is not None
        else _annotation_object_ids(hints.get("return"), registry)
    )
    return {
        **signature,
        "parameters": parameters,
        "returnObjectIds": return_ids,
    }


def _route_model_ids(
    roots: Iterable[object],
    registry: SourceRegistry,
) -> tuple[list[str], bool]:
    models, truncated = pydantic_model_tree(
        roots,
        limit=_MAX_MODELS_PER_ROUTE_ROLE,
    )
    return (
        [
            object_id
            for model in models
            if (object_id := registry.register(model, kind="model")) is not None
        ],
        truncated,
    )


def _request_parameters(route: Any) -> list[dict[str, Any]]:
    parameters: list[dict[str, Any]] = []
    for location, attribute in (
        ("path", "path_params"),
        ("query", "query_params"),
        ("header", "header_params"),
        ("cookie", "cookie_params"),
    ):
        for parameter in getattr(route.dependant, attribute, ()):  # pragma: no branch
            parameters.append(
                {
                    "name": parameter.name,
                    "location": location,
                    "required": bool(getattr(parameter, "required", False)),
                }
            )
    return parameters


def _grouped_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mirror the visual graph's source-call collapsing without UI inference."""

    grouped: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
    for call in calls:
        context_key = tuple(
            (context["kind"], context["label"])
            for context in call.get("contexts", [])
        )
        key = (call["objectId"], context_key)
        if key in seen:
            continue
        seen.add(key)
        grouped.append(call)
    return grouped


def _journey_call_classification(
    call: dict[str, Any],
    *,
    parent_stage: str,
    target: dict[str, Any],
) -> tuple[str, str, str]:
    contexts = {context["kind"] for context in call.get("contexts", [])}
    if call.get("outcome") or target["kind"] == "outcome" or "raise" in contexts:
        return "response", "error-outcome", "raised-source-outcome"
    boundary = call.get("boundary")
    if isinstance(boundary, dict) and boundary.get("stage") in _JOURNEY_STAGES:
        return (
            boundary["stage"],
            boundary.get("role", "source-call"),
            boundary.get("evidence", "installed-runtime-binding"),
        )
    return parent_stage, "source-call", "source-call-inherits-caller-boundary"


def _build_route_journey(
    route: dict[str, Any],
    *,
    callables_by_id: dict[str, dict[str, Any]],
    registry: SourceRegistry,
) -> dict[str, Any]:
    dependency_ids = {
        dependency["objectId"] for dependency in route["dependencies"]
    }
    queued: deque[dict[str, Any]] = deque(
        {
            "objectId": object_id,
            "depth": 0,
            "parentKey": None,
            "parentStage": None,
            "stage": "api",
            "role": "request-dependency"
            if object_id in dependency_ids
            else "route-handler",
            "evidence": "fastapi-dependency"
            if object_id in dependency_ids
            else "registered-fastapi-handler",
            "call": None,
            "order": str(index),
        }
        for index, object_id in enumerate(route["rootObjectIds"])
    )
    nodes: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    expanded: set[str] = set()
    node_limit_reached = False
    while queued:
        item = queued.popleft()
        if len(nodes) >= _MAX_JOURNEY_NODES:
            node_limit_reached = True
            break
        object_id = item["objectId"]
        target = registry.get(object_id)
        if target is None:
            issues.append(
                {
                    "kind": "missing-source-object",
                    "objectId": object_id,
                    "parentKey": item["parentKey"],
                }
            )
            continue
        key = (
            f"{item['parentKey']}>{item['order']}:{object_id}"
            if item["parentKey"]
            else f"root:{item['order']}:{object_id}"
        )
        call = item["call"]
        node = {
            "key": key,
            "objectId": object_id,
            "parentKey": item["parentKey"],
            "depth": item["depth"],
            "stage": item["stage"],
            "role": item["role"],
            "provenance": "derived",
            "evidence": {
                "kind": item["evidence"],
                "resolution": call.get("resolution") if call else "fastapi-registry",
                "line": call.get("line") if call else target["location"]["definitionLine"],
            },
        }
        nodes.append(node)
        if item["parentStage"] and item["parentStage"] != item["stage"]:
            transitions.append(
                {
                    "fromKey": item["parentKey"],
                    "toKey": key,
                    "fromStage": item["parentStage"],
                    "toStage": item["stage"],
                    "provenance": "derived",
                    "evidence": node["evidence"],
                }
            )
        if object_id in expanded:
            continue
        expanded.add(object_id)
        callable_record = callables_by_id.get(object_id)
        if callable_record is None:
            if item["role"] in {"request-dependency", "route-handler"} or (
                call is not None and call.get("targetCallable") is True
            ):
                issues.append(
                    {
                        "kind": "call-graph-unavailable",
                        "objectId": object_id,
                        "nodeKey": key,
                    }
                )
            continue
        if callable_record["truncated"]["calls"]:
            issues.append(
                {
                    "kind": "truncated-source-calls",
                    "objectId": object_id,
                    "nodeKey": key,
                }
            )
        for unresolved in callable_record.get("unresolvedCalls", []):
            issues.append(
                {
                    "kind": "unresolved-first-party-call",
                    "objectId": object_id,
                    "nodeKey": key,
                    **unresolved,
                }
            )
        for child_call in _grouped_calls(callable_record["calls"]):
            child = registry.get(child_call["objectId"])
            if child is None:
                continue
            stage, role, evidence = _journey_call_classification(
                child_call,
                parent_stage=item["stage"],
                target=child,
            )
            queued.append(
                {
                    "objectId": child_call["objectId"],
                    "depth": item["depth"] + 1,
                    "parentKey": key,
                    "parentStage": item["stage"],
                    "stage": stage,
                    "role": role,
                    "evidence": evidence,
                    "call": child_call,
                    "order": f"{item['order']}.{child_call['sequence']:03d}",
                }
            )
    if node_limit_reached:
        issues.append(
            {
                "kind": "journey-node-limit",
                "limit": _MAX_JOURNEY_NODES,
            }
        )
    return {
        "status": "complete" if not issues else "unresolved",
        "nodes": nodes,
        "transitions": transitions,
        "issues": issues,
    }


def build_developer_system_document(
    application: FastAPI, *, analysis: SourceAnalysis | None = None,
) -> dict[str, Any]:
    """Describe route-rooted and internal calls without executing application work."""

    registry = SourceRegistry(
        SourceInspectionLimits(
            object_limit=MAX_OBJECTS,
            source_limit=128_000,
            total_source_limit=2_860_000,
        ),
        analysis=analysis,
    )
    runtime = RuntimeBindingIndex(
        application.state.services, registry, application_state=application.state._state,
    )
    services: list[dict[str, Any]] = []
    queued: deque[tuple[object, int]] = deque()

    service_annotations = _type_hints(type(application.state.services))
    for name, instance in runtime.top_level.items():
        instance_type = type(instance)
        if not is_first_party(instance_type):
            continue
        implementation_id = registry.register(
            instance_type,
            kind=_implementation_kind(instance_type),
        )
        if implementation_id is None:
            continue
        contract_ids = [
            item
            for item in (
                registry.register(contract, kind=_contract_kind(contract))
                for contract in _annotation_types(service_annotations.get(name))
                if is_first_party(contract) and getattr(contract, "_is_protocol", False)
            )
            if item is not None
        ]
        method_ids: list[str] = []
        for method in _public_methods(instance_type):
            method_id = registry.register(method)
            if method_id is None:
                continue
            method_ids.append(method_id)
            queued.append((method, 0))
        services.append(
            {
                "name": name,
                "implementationObjectId": implementation_id,
                "contractObjectIds": contract_ids,
                "methodObjectIds": method_ids,
            }
        )

    routes: list[dict[str, Any]] = []
    routes_truncated = False
    for route in public_route_contexts(application):
        if len(routes) >= _MAX_ROUTES:
            routes_truncated = True
            break
        endpoint = inspect.unwrap(route.endpoint)
        if not is_first_party(endpoint):
            continue
        endpoint_id = registry.register(endpoint, kind="handler")
        if endpoint_id is None:
            continue
        dependencies: list[dict[str, Any]] = []
        dependency_queue = list(route.dependant.dependencies)
        seen_dependencies: set[int] = set()
        while dependency_queue:
            dependency = dependency_queue.pop(0)
            if id(dependency) in seen_dependencies:
                continue
            seen_dependencies.add(id(dependency))
            dependency_queue.extend(dependency.dependencies)
            if dependency.call is None or not is_first_party(dependency.call):
                continue
            dependency_id = registry.register(dependency.call, kind="dependency")
            if dependency_id is None:
                continue
            dependencies.append(
                {
                    "parameterName": dependency.name,
                    "objectId": dependency_id,
                    "useCache": dependency.use_cache,
                    "resultObjectIds": _annotation_object_ids(
                        _type_hints(dependency.call).get("return"),
                        registry,
                    ),
                }
            )
            queued.append((dependency.call, 0))
        queued.append((endpoint, 0))
        request_object_ids, request_models_truncated = _route_model_ids(
            (
                parameter.field_info.annotation
                for parameter in route.dependant.body_params
            ),
            registry,
        )
        response_object_ids, response_models_truncated = _route_model_ids(
            (route.response_model,),
            registry,
        )
        methods = sorted(method.lower() for method in route.methods)
        for method in methods:
            routes.append(
                {
                    "id": f"{method}:{route.path}",
                    "method": method,
                    "path": route.path,
                    "operationId": route.unique_id,
                    "endpointObjectId": endpoint_id,
                    "dependencies": dependencies,
                    "rootObjectIds": [
                        *(item["objectId"] for item in dependencies),
                        endpoint_id,
                    ],
                    "request": {
                        "bodyObjectIds": request_object_ids,
                        "parameters": _request_parameters(route),
                    },
                    "response": {
                        "statusCode": route.status_code or 200,
                        "objectIds": response_object_ids,
                    },
                    "truncated": {
                        "requestObjects": request_models_truncated,
                        "responseObjects": response_models_truncated,
                    },
                }
            )

    callables: list[dict[str, Any]] = []
    visited: set[str] = set()
    callables_truncated = False
    while queued:
        subject, depth = queued.popleft()
        if depth > _MAX_CALL_DEPTH or not callable(subject):
            continue
        subject_id = registry.register(subject)
        if subject_id is None or subject_id in visited:
            continue
        if len(callables) >= _MAX_CALLABLES:
            callables_truncated = True
            break
        visited.add(subject_id)
        metadata = registry.get(subject_id)
        source_start_line = (
            metadata["location"]["sourceStartLine"] if metadata is not None else None
        )
        calls: list[dict[str, Any]] = []
        unresolved_calls: list[dict[str, Any]] = []
        calls_truncated = False
        resolved_sites = []
        for site in direct_call_sites(subject, registry=registry):
            expressions = [(site.node.func, False)]
            target = site.node.func
            if (isinstance(target, ast.Attribute) and target.attr == "add_task"
                    and isinstance(target.value, ast.Name) and site.node.args):
                receiver_type = _type_hints(subject).get(target.value.id)
                if inspect.isclass(receiver_type) and issubclass(receiver_type, BackgroundTasks):
                    # This framework contract executes its first argument after
                    # returning the response. Follow the proven callback rather
                    # than stopping the execution journey at reservation.
                    expressions.append((site.node.args[0], True))
            for expression, deferred in expressions:
                for resolved in runtime.resolve_all(expression, callable_subject=subject):
                    if deferred and resolved.subject is not None:
                        resolved = ResolvedCall(resolved.subject, "background-task")
                    resolved_sites.append((site, expression, resolved))
        for site, expression, resolved in resolved_sites:
            called = resolved.subject
            if called is None:
                if runtime.is_material_unresolved_call(
                    expression,
                    callable_subject=subject,
                    contexts=site.contexts,
                ):
                    unresolved_calls.append(
                        {
                            "expression": ast.unparse(expression),
                            "line": source_start_line + site.node.lineno - 1
                            if source_start_line is not None
                            else None,
                            "contexts": _control_contexts(
                                site.contexts,
                                source_start_line=source_start_line,
                            ),
                        }
                    )
                continue
            if not is_first_party(called):
                continue
            if len(calls) >= _MAX_CALLS_PER_CALLABLE:
                calls_truncated = True
                continue
            called_id = registry.register(called)
            if called_id is None:
                continue
            call_node = site.node
            if resolved.resolution == "background-task":
                call_node = ast.copy_location(ast.Call(
                    func=expression, args=site.node.args[1:], keywords=site.node.keywords,
                ), site.node)
            record = {
                "sequence": len(calls) + 1,
                "expression": ast.unparse(expression),
                "objectId": called_id,
                "resolution": resolved.resolution,
                "line": source_start_line + site.node.lineno - 1
                if source_start_line is not None
                else None,
                "endLine": source_start_line + site.node.end_lineno - 1
                if source_start_line is not None
                and site.node.end_lineno is not None
                else None,
                "contexts": _control_contexts(
                    site.contexts,
                    source_start_line=source_start_line,
                ),
                "targetCallable": callable(called) and not inspect.isclass(called),
                "arguments": call_argument_bindings(call_node, called),
                "targetSignature": _signature_contract(called, registry),
                **_call_details(call_node, called),
            }
            boundary = runtime.call_boundary(called)
            if boundary is not None:
                record["boundary"] = boundary
            calls.append(record)
            if callable(called) and not inspect.isclass(called):
                queued.append((called, depth + 1))
        callables.append(
            {
                "objectId": subject_id,
                "signature": _signature_contract(subject, registry),
                "calls": calls,
                "unresolvedCalls": unresolved_calls,
                "truncated": {"calls": calls_truncated},
            }
        )

    callables_by_id = {item["objectId"]: item for item in callables}

    def route_digest(route: dict[str, Any]) -> str:
        materials: list[str] = []
        pending = list(route["rootObjectIds"])
        digested: set[str] = set()
        while pending:
            object_id = pending.pop(0)
            if object_id in digested:
                continue
            digested.add(object_id)
            metadata = registry.get(object_id)
            if metadata is not None:
                materials.append(metadata["source"]["sha256"])
            pending.extend(
                call["objectId"]
                for call in callables_by_id.get(object_id, {}).get("calls", [])
            )
        return hashlib.sha256("|".join(materials).encode("utf-8")).hexdigest()

    for route in routes:
        route["implementationDigest"] = route_digest(route)
        route["journey"] = _build_route_journey(
            route,
            callables_by_id=callables_by_id,
            registry=registry,
        )

    services.sort(key=lambda item: item["name"])
    return {
        "schemaVersion": 1,
        "analysis": {
            "kind": "bounded-python-source",
            "generation": "application-startup",
            "callGraph": "recursive-route-and-runtime-calls",
            "controlFlow": "static-source-regions",
            "runtimeValues": "types-only",
            "routeLimit": _MAX_ROUTES,
            "callableLimit": _MAX_CALLABLES,
            "callDepthLimit": _MAX_CALL_DEPTH,
            "callLimitPerCallable": _MAX_CALLS_PER_CALLABLE,
            "bindingLimit": _MAX_BINDINGS,
            "journeyNodeLimit": _MAX_JOURNEY_NODES,
            "journeyClassification": "runtime-bindings-and-source-control-flow",
            **registry.analysis_limits(),
            "truncated": {
                "routes": routes_truncated,
                "callables": callables_truncated,
                "bindings": runtime.truncated,
                "objects": registry.objects_truncated,
                "source": any(
                    item["source"]["truncated"] for item in registry.objects
                ),
            },
        },
        "services": services,
        "bindings": runtime.bindings,
        "routes": routes,
        "callables": callables,
        "objects": registry.objects,
    }


def install_developer_system_inspection(application: FastAPI) -> None:
    """Derive and install one hidden topology document for this app run."""

    document = build_developer_system_document(application)

    @application.get(DEVELOPER_SYSTEM_PATH, include_in_schema=False)
    def developer_system() -> dict[str, Any]:
        return document
