"""Token boundaries shared by isolated validation and dependency comparison.

SQLite decides whether the original statement is valid. Never rebuild SQL
from these tokens or interpret quoted contents as keywords.
"""

from collections.abc import Iterator
import re

from schemii.common.backends.design import DefinitionError


_TOKEN = re.compile(
    r"""[ \t\n\r\f]+|--[^\n]*|/\*.*?(?:\*/|\Z)|"""
    r""""(?:""|[^"])*"|'(?:''|[^'])*'|`(?:``|[^`])*`|\[[^\]]*\]|"""
    r"""[a-zA-Z_0-9$\x80-\U0010ffff]+|.""",
    re.DOTALL,
)


def identifier(token: str) -> str:
    if token.startswith("["):
        return token[1:-1]
    if token[0] in "\"'`":
        return token[1:-1].replace(token[0] * 2, token[0])
    return token


def definition_spans(sql: str, ordinal: int) -> Iterator[re.Match[str]]:
    """Keep offsets for consumers that need the original spelling and comments."""
    for match in _TOKEN.finditer(sql):
        token = match[0]
        # SQLite accepts an open comment at EOF and can store it in the
        # schema. In a multi-object export it would consume subsequent DDL.
        if token.startswith("/*") and (len(token) < 4 or not token.endswith("*/")):
            raise DefinitionError("invalid_definition", ordinal)
        if token.startswith(("--", "/*")) or token.isspace():
            continue
        if token in ('"', "'", "`", "[") or "\ufeff" in token:
            raise DefinitionError("invalid_definition", ordinal)
        yield match


def definition_tokens(sql: str, ordinal: int) -> list[str]:
    return [match[0] for match in definition_spans(sql, ordinal)]
