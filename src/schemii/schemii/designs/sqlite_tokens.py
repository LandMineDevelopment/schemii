"""Token boundaries shared by isolated validation and dependency comparison.

SQLite decides whether the original statement is valid. Never rebuild SQL
from these tokens or interpret quoted contents as keywords.
"""

import re

from .sqlite_definitions import SQLiteDesignError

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


def definition_tokens(sql: str, ordinal: int) -> list[str]:
    tokens = []
    for match in _TOKEN.finditer(sql):
        token = match[0]
        # SQLite accepts an open comment at EOF and can store it in the
        # schema. In a multi-object export it would consume subsequent DDL.
        if token.startswith("/*") and (len(token) < 4 or not token.endswith("*/")):
            raise SQLiteDesignError("invalid_definition", ordinal)
        if token.startswith(("--", "/*")) or token.isspace():
            continue
        if token in ('"', "'", "`", "[") or "\ufeff" in token:
            raise SQLiteDesignError("invalid_definition", ordinal)
        tokens.append(token)
    return tokens
