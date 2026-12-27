"""Project typed contracts into the portable provider tool-schema subset.

Pydantic discriminated unions are disjoint by operation tag, so anyOf retains
their meaning. Runtime validation still uses the original Pydantic contract.
"""
def provider_schema(value):
    if isinstance(value,list): return [provider_schema(item) for item in value]
    if not isinstance(value,dict): return value
    return {"anyOf" if key == "oneOf" else key:provider_schema(item)
            for key,item in value.items() if key != "discriminator"}


def action_tools(tool, allowed):
    """Remove disabled variants and their unreachable argument definitions."""
    if allowed is None:
        return [tool]
    schema = tool["parameters"]
    definitions = schema["$defs"]
    choices = schema["properties"]["actions"]["items"]["anyOf"]
    choices[:] = [item for item in choices
                  if definitions[item["$ref"].split("/")[-1]]["properties"]["operation"]["const"] in allowed]
    if not choices:
        return []
    required = {}

    def visit(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                if name not in required:
                    required[name] = definitions[name]
                    visit(required[name])
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(choices)
    schema["$defs"] = required
    return [tool]
