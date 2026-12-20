"""Token boundaries shared by isolated validation and dependency comparison.

SQLite decides whether the original statement is valid. Never rebuild SQL
from these tokens or interpret quoted contents as keywords.
"""

from dataclasses import dataclass, field
import re

from schemii.common.sqlite.catalog import _fold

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


@dataclass
class _Projection:
    """Wildcard use in one SELECT, independent of subqueries and compound arms."""

    star: bool = False
    qualifiers: set[str] = field(default_factory=set)
    in_from: bool = False


def positional_references(sql: str, ordinal: int) -> tuple[set[str], set[str]]:
    """Return implicit INSERT destinations and whole-row sources in validated SQL."""
    tokens = definition_tokens(sql, ordinal)
    words = [_fold(token) for token in tokens]
    targets: set[str] = set()
    sources: set[str] = set()
    scopes = [_Projection()]

    def name(i: int) -> str:
        return _fold(identifier(tokens[i]))

    def relation(i: int) -> int:
        # Both FROM and IN permit main.name, including quoted identifiers.
        return i + 2 if i + 2 < len(words) and words[i + 1] == "." else i

    def starts_from(i: int) -> bool:
        # IS [NOT] DISTINCT FROM compares expressions, even in a JOIN's ON
        # clause where the surrounding source list is still active.
        return (
            i >= 0
            and words[i] == "FROM"
            and words[max(0, i - 2) : i] != ["IS", "DISTINCT"]
            and words[max(0, i - 3) : i] != ["IS", "NOT", "DISTINCT"]
        )

    for i, word in enumerate(words):
        prior = words[i - 1] if i else ""
        scope = scopes[-1]
        source_slot = scope.in_from and (
            prior in ("JOIN", ",", "(") or starts_from(i - 1)
        )
        if word == "INTO" and i + 1 < len(words):
            # Trigger INSERT, INSERT OR ... and REPLACE use unqualified targets.
            following = i + 2
            if following < len(words) and words[following] == "AS":
                following += 2
            if following >= len(words) or words[following] != "(":
                targets.add(name(i + 1))
        elif word == "IN" and i + 1 < len(words) and words[i + 1] != "(":
            # SQLite expands [NOT] IN table to [NOT] IN (SELECT * FROM table).
            sources.add(name(relation(i + 1)))
        elif word in ("SELECT", ";"):
            scopes[-1] = _Projection()
        elif word == "(":
            # Parenthesized join groups can themselves have aliases. Treat
            # ambiguous groups conservatively until a nested SELECT starts.
            projected = source_slot and (scope.star or bool(scope.qualifiers))
            scopes.append(_Projection(star=projected, in_from=source_slot))
        elif word == ")" and len(scopes) > 1:
            scopes.pop()
        elif word == "*" and prior == "." and i >= 2:
            scope.qualifiers.add(name(i - 2))
        elif word == "*" and prior in ("SELECT", "DISTINCT", "ALL", ","):
            scope.star = True
        elif word in ("WHERE", "GROUP", "ORDER", "LIMIT", "HAVING"):
            scope.in_from = False
        elif word == "JOIN" or starts_from(i):
            scope.in_from = True
        elif source_slot:
            index = relation(i)
            alias = index + 1
            if alias < len(words) and words[alias] == "AS":
                alias += 1
            if (
                scope.star
                or name(index) in scope.qualifiers
                or (alias < len(words) and name(alias) in scope.qualifiers)
            ):
                sources.add(name(index))
    return targets, sources
