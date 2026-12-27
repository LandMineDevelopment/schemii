"""Model parameter lookups and saved domain resolution."""

from pydantic import Field

from .models import Contract


class ParameterValuesRequest(Contract):
    expected_revision: int = Field(ge=1)
    scope_id: str = Field(min_length=1, max_length=200)
    alternative_id: str = Field(min_length=1, max_length=200)
    parameter_id: str = Field(min_length=1, max_length=200)
    search: str = Field(default="", max_length=500)
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")


def domain_table(domain, nodes):
    node_id = domain.get("nodeId")
    if node_id is None:
        return domain.get("table", "")
    node = next((node for node in nodes if node["id"] == node_id), None)
    if node is None:
        raise ValueError("The domain source alias was removed. Choose a new domain value column.")
    return node["table"]
