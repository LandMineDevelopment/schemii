"""Static checks over the current checkout. Never import files under inspection."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import re

TEST_LIMIT = 5000
FILE_LIMIT = 500
SOURCE = {
    ".py",
    ".pyi",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".sh",
    ".bash",
    ".sql",
    ".html",
    ".css",
}
PRODUCTS = {"schemii", "schemoo", "schemer", "ai"}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "unit"}
TEST_NAME = re.compile(r"(^|[-_.])(tests?|specs?|unit|conftest)([-_.]|$)")
TEST_SCRIPTS = ("test*.py", "dev/*_contract.py", "scripts/smoke-*.py")
INFRASTRUCTURE = {
    "test.sh",
    "testing/test.sh",
    "testing/launcher.sh",
    "testing/setup.sh",
    "testing/provision.py",
    "testing/agents/browser.py",
    "testing/agents/doctor.py",
    "testing/agents/guard.py",
    "scripts/ci/test_selection.py",
}


def is_test(path: Path) -> bool:
    name = path.as_posix()
    if name in INFRASTRUCTURE:
        return False
    return (
        any(path.match(pattern) for pattern in TEST_SCRIPTS)
        or bool(TEST_DIRS.intersection(path.parts[:-1]))
        or bool(TEST_NAME.search(path.stem))
        or (
            name.startswith("testing/")
            and not name.startswith(("testing/harness/", "testing/database/"))
        )
    )


def check_tests(lines: int) -> None:
    if lines >= TEST_LIMIT:
        raise ValueError(f"{lines} automated test lines, must be below {TEST_LIMIT}")
    print(f"{lines} automated test lines (limit <{TEST_LIMIT}), 0 tests executed")


COMMON = Path("src/schemii/common")
REGISTRY = COMMON / "backends/registry.py"
PROVIDERS = {"postgresql": "postgres", "sqlite": "sqlite", "duckdb": "duckdb"}
ENGINES = set(PROVIDERS.values())
DISCOVERY = {"_PROVIDERS", "_provider"}
DRIVERS = {"psycopg": "postgres", "sqlite3": "sqlite", "duckdb": "duckdb"}
METADATA_VALUES = {
    "psycopg.types.json.Jsonb",
    "psycopg.errors.LockNotAvailable",
    "psycopg.conninfo.conninfo_to_dict",
}
MODULE_LOADERS = {
    "import_module",
    "importlib.import_module",
    "__import__",
    "builtins.__import__",
    "__builtins__.__import__",
    "runpy.run_module",
    "importlib.util.find_spec",
    "pkgutil.resolve_name",
    "pydoc.locate",
}
FILE_LOADERS = {"spec_from_file_location", "SourceFileLoader", "run_path"}
PYTHON_HEREDOC = re.compile(
    r"""<<-?[ \t]*['"]?(PY(?:THON)?)['"]?[ \t]*\n(.*?)^\t*\1$""", re.M | re.S
)


def check_target(path: Path, node: ast.stmt | ast.expr, target: str) -> None:
    normalized = target.removeprefix("src.")
    root, _, rest = normalized.partition(".")
    product = rest.partition(".")[0] if root == "schemii" else root
    location = f"{path}:{node.lineno}"
    if path.is_relative_to(COMMON) and (
        product in PRODUCTS or normalized == "schemii.*"
    ):
        raise ValueError(f"{location}: common cannot import {target}")

    module = normalized.removeprefix("schemii.")
    engine = module.removeprefix("common.").partition(".")[0]
    if module == "common.*" or (
        module.startswith("common.")
        and engine in ENGINES
        and not path.is_relative_to(COMMON / engine)
    ):
        raise ValueError(f"{location}: only its provider can import {target}")
    _, registry, member = module.partition("common.backends.registry.")
    if registry and member.partition(".")[0] in DISCOVERY and path != REGISTRY:
        raise ValueError(f"{location}: provider discovery belongs in {REGISTRY}")

    if root not in DRIVERS or not path.is_relative_to("src"):
        return
    if root == "psycopg" and (
        path == COMMON / "metadata/database.py" or target in METADATA_VALUES
    ):
        return
    if not path.is_relative_to(COMMON / DRIVERS[root]):
        raise ValueError(f"{location}: target driver {target} belongs in its provider")


def literal(node: ast.AST | None, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = literal(node.left, constants), literal(node.right, constants)
        if left is not None and right is not None:
            return left + right
    return None


def argument(node: ast.Call, index: int, name: str) -> ast.expr | None:
    if index < len(node.args):
        return node.args[index]
    return next((kw.value for kw in node.keywords if kw.arg == name), None)


def fixed_entries(path: Path, tree: ast.Module) -> set[ast.Call]:
    if path != REGISTRY:
        return set()
    # The sole binding must be a module-level literal, never a later override.
    bindings = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and node.id == "_PROVIDERS"
        and not isinstance(node.ctx, ast.Load)
    ]
    tables = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and node.targets == bindings
    ]
    if len(bindings) != 1 or len(tables) != 1 or not isinstance(tables[0], ast.Tuple):
        raise ValueError(f"{path}: expected one fixed _PROVIDERS tuple")

    entries = set()
    seen = set()
    for entry in tables[0].elts:
        if (
            not isinstance(entry, ast.Call)
            or not isinstance(entry.func, ast.Name)
            or entry.func.id != "EntryPoint"
            or entry.args
            or len(entry.keywords) != 3
            or any(not isinstance(k.value, ast.Constant) for k in entry.keywords)
        ):
            raise ValueError(f"{path}:{entry.lineno}: expected a fixed provider entry")
        values = {k.arg: literal(k.value, {}) for k in entry.keywords}
        engine = PROVIDERS.get(values.get("name") or "")
        if (
            not engine
            or engine in seen
            or values.get("group") != "schemii.backends"
            or values.get("value") != f"schemii.common.{engine}.provider"
        ):
            raise ValueError(f"{path}:{entry.lineno}: unexpected provider entry")
        seen.add(engine)
        entries.add(entry)
    if not {"postgres", "sqlite"} <= seen:
        raise ValueError(f"{path}:{tables[0].lineno}: incomplete provider table")
    return entries


class ImportCheck:
    """Resolve Python imports and common indirect forms without executing source."""

    def __init__(self, path: Path):
        self.path = path
        self.package = ".".join(path.parent.parts)
        self.aliases: dict[str, str] = {}
        self.constants = {"__package__": self.package}

    def symbol(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self.symbol(node.value)}.{node.attr}"
        if isinstance(node, ast.Subscript):
            key = literal(node.slice, self.constants)
            if key:
                container = self.symbol(node.value)
                if container in {"sys.modules", "__builtins__"}:
                    return key
                if container.endswith(".__dict__"):
                    return f"{container.removesuffix('.__dict__')}.{key}"
        if isinstance(node, ast.Call):
            func = self.symbol(node.func)
            if func == "vars" and len(node.args) == 1:
                return f"{self.symbol(node.args[0])}.__dict__"
            if func == "getattr" and len(node.args) >= 2:
                name = literal(node.args[1], self.constants)
                if name:
                    return f"{self.symbol(node.args[0])}.{name}"
            if func in MODULE_LOADERS or func == "sys.modules.get":
                return literal(argument(node, 0, "name"), self.constants) or ""
        return ""

    def imports(self, node: ast.Import | ast.ImportFrom) -> None:
        prefix = ""
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), self.package)
            prefix = module + "."
        for alias in node.names:
            target = prefix + alias.name
            check_target(self.path, node, target)
            if alias.asname or prefix:
                self.aliases[alias.asname or alias.name] = target

    def call(self, node: ast.Call) -> None:
        func = self.symbol(node.func)
        name = func.rpartition(".")[2]
        if name == "getattr":
            self.namespace(node)
        if name in FILE_LOADERS:
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                for part in ast.walk(arg):
                    text = literal(part, self.constants)
                    if text:
                        check_target(self.path, node, text.replace("/", "."))
        if name in {"exec", "eval", "compile"} and func in {name, f"builtins.{name}"}:
            source = literal(argument(node, 0, "source"), self.constants)
            if source:
                self.scan(ast.parse(source))
        if name == "EntryPoint":
            value = literal(argument(node, 1, "value"), self.constants)
            if value is None or self.path == REGISTRY:
                raise ValueError(
                    f"{self.path}:{node.lineno}: expected fixed provider entry"
                )
            check_target(self.path, node, value.partition(":")[0])
        if func == "sys.modules.get":
            module = literal(argument(node, 0, "key"), self.constants)
            if module:
                check_target(self.path, node, module)
        if func not in MODULE_LOADERS:
            return
        module = literal(argument(node, 0, "name"), self.constants)
        if module is None:
            raise ValueError(f"{self.path}:{node.lineno}: non-literal module in {func}")
        if name == "__import__":
            level = argument(node, 4, "level")
            if level is not None:
                module = "." * ast.literal_eval(level) + module
            package: str | None = self.package
        else:
            package = literal(argument(node, 1, "package"), self.constants)
        if module.startswith("."):
            if not package:
                raise ValueError(
                    f"{self.path}:{node.lineno}: unresolved relative import"
                )
            module = resolve_name(module, package)
        check_target(self.path, node, module.partition(":")[0])
        if name == "__import__":
            fromlist = argument(node, 3, "fromlist")
            if fromlist is not None:
                for part in ast.literal_eval(fromlist):
                    check_target(self.path, node, f"{module}.{part}")

    def namespace(self, node: ast.expr) -> None:
        symbol = self.symbol(node)
        if symbol.startswith(("src.", "schemii.", "common.")):
            check_target(self.path, node, symbol)

    def annotation(self, node: ast.expr) -> None:
        # Forward references may contain a qualified type inside a larger expression.
        for part in ast.walk(node):
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                for dotted in re.findall(r"\b\w+(?:\.\w+)+", part.value):
                    root, _, rest = dotted.partition(".")
                    symbol = f"{self.aliases.get(root, root)}.{rest}"
                    if symbol.startswith(("src.", "schemii.", "common.")):
                        check_target(self.path, part, symbol)

    def scan(self, tree: ast.Module) -> None:
        entries = fixed_entries(self.path, tree)
        expressions = []
        assignments = []
        annotations = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.imports(node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                assignments.append(node)
            elif isinstance(node, (ast.Call, ast.Attribute, ast.Subscript)):
                expressions.append(node)
            if isinstance(node, (ast.arg, ast.AnnAssign)) and node.annotation:
                annotations.append(node.annotation)
            elif (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.returns
            ):
                annotations.append(node.returns)
        for node in sorted(assignments, key=lambda item: item.lineno):
            if node.value is None:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    text = literal(node.value, self.constants)
                    if text is not None:
                        self.constants[target.id] = text
                    symbol = self.symbol(node.value)
                    if symbol:
                        self.aliases[target.id] = symbol
        for annotation in annotations:
            self.annotation(annotation)
        for node in expressions:
            if isinstance(node, ast.Call):
                if node not in entries:
                    self.call(node)
            elif isinstance(node, ast.Subscript) or node.attr in ENGINES | DISCOVERY:
                self.namespace(node)


def check_imports(files: list[Path]) -> None:
    for path in files:
        if path.suffix in {".py", ".pyi"}:
            ImportCheck(path).scan(ast.parse(path.read_bytes(), filename=str(path)))
        elif path.suffix in {".sh", ".bash"}:
            source = path.read_text()
            for block in PYTHON_HEREDOC.finditer(source):
                code = (
                    re.sub(r"(?m)^\t+", "", block[2])
                    if block[0].startswith("<<-")
                    else block[2]
                )
                tree = ast.parse(code, filename=str(path))
                ast.increment_lineno(tree, source.count("\n", 0, block.start(2)))
                ImportCheck(path).scan(tree)
