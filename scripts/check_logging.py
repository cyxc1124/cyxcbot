"""Check direct logging calls without importing bot code or reading configuration."""

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRECT_OUTPUT = {
    "print",
    "builtins.print",
    "sys.stdout.write",
    "sys.stderr.write",
    "traceback.print_exc",
    "traceback.format_exc",
}
STDLIB_CALLS = frozenset(
    "getLogger Logger basicConfig disable dictConfig fileConfig "
    "debug info warning warn error exception critical log".split()
)
CONFIG_METHODS = frozenset(
    "configure add remove enable disable setLevel addHandler".split()
)
SENSITIVE = re.compile(
    r"(?:^|_)(?:cookies?|token|bearer|password(?:_hash)?|secret(?:_key)?|api_key|"
    r"authorization|db_url|database_url|raw_message|message_text)$",
    re.IGNORECASE,
)


def exposes_value(node: ast.AST) -> bool:
    """Inspect emitted values, not conditions, counts or calls to masking helpers."""
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return SENSITIVE.search(name) is not None
        case ast.Subscript(slice=ast.Constant(value=str() as key)):
            return SENSITIVE.search(key.replace("-", "_")) is not None
        case ast.Call(
            func=ast.Attribute(attr="get" | "getenv"),
            args=[ast.Constant(value=str() as key), *_],
        ):
            return SENSITIVE.search(key.replace("-", "_")) is not None
        case (
            ast.Subscript(slice=ast.Slice(), value=source)
            | ast.Call(
                func=ast.Attribute(attr="strip" | "lstrip" | "rstrip", value=source)
            )
        ):
            return exposes_value(source)
        case ast.BoolOp(op=ast.Or(), values=values):
            return any(exposes_value(value) for value in values)
        case ast.BoolOp(op=ast.And(), values=values):
            return exposes_value(values[-1])
        case ast.IfExp():
            return exposes_value(node.body) or exposes_value(node.orelse)
        case ast.Call(func=ast.Name(id="str" | "repr") | ast.Attribute(attr="format")):
            return exposes_arguments(node)
        case (
            ast.JoinedStr()
            | ast.FormattedValue()
            | ast.BinOp()
            | ast.Tuple()
            | ast.List()
            | ast.Dict()
        ):
            return any(exposes_value(arg) for arg in ast.iter_child_nodes(node))
    return False


def exposes_arguments(node: ast.Call) -> bool:
    return any(exposes_value(arg) for arg in node.args) or any(
        exposes_value(kw.value) for kw in node.keywords
    )


class LoggingCheck(ast.NodeVisitor):
    def __init__(self, path: Path):
        self.path = path
        self.infrastructure = path == Path("bot.py") or path.is_relative_to(
            "shared/logging"
        )
        self.imports: dict[str, str] = {}
        self.errors: list[str] = []

    def visit_If(self, node: ast.If):
        if (
            self.path != Path("bot.py")
            and isinstance(node.test, ast.Compare)
            and ast.unparse(node.test) == "__name__ == '__main__'"
        ):
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            if alias.asname:
                self.imports[alias.asname] = alias.name

    def visit_ImportFrom(self, node: ast.ImportFrom):
        for alias in node.names:
            self.imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def _name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self.imports.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self._name(node.value)}.{node.attr}"
        if isinstance(node, ast.Call):
            return self._name(node.func)
        return ""

    def visit_Call(self, node: ast.Call):
        name = self._name(node.func)
        method = name.rsplit(".", 1)[-1]
        location = f"{self.path}:{node.lineno}"
        if name in DIRECT_OUTPUT:
            self.errors.append(f"{location}: 请使用 NoneBot 日志及异常处理")
        elif not self.infrastructure and (
            name.startswith("loguru.logger.")
            or (name.startswith("logging.") and method in STDLIB_CALLS)
            or name == "shared.logging.levels.set_file_log_level"
        ):
            self.errors.append(f"{location}: 请通过 nonebot.log.logger 记录业务日志")
        elif name.startswith(
            ("logger.", "nonebot.logger.", "nonebot.log.logger.", "loguru.logger.")
        ):
            options = {kw.arg for kw in node.keywords}
            if not self.infrastructure and (
                method in CONFIG_METHODS
                or (method == "level" and (len(node.args) > 1 or options - {"name"}))
                or "nonebot_log_level" in options
            ):
                self.errors.append(f"{location}: 请勿在业务代码中更改日志配置")
            if exposes_arguments(node):
                self.errors.append(f"{location}: 请勿直接记录凭据或消息原文")
        self.generic_visit(node)


def check(path: Path, source: str) -> list[str]:
    checker = LoggingCheck(path)
    checker.visit(ast.parse(source, filename=str(path)))
    return checker.errors


def main(root: Path) -> int:
    files = [root / "bot.py"]
    for directory in ("admin", "plugins", "shared", "utils"):
        files.extend(sorted((root / directory).rglob("*.py")))
    errors = []
    for path in files:
        relative = path.relative_to(root)
        try:
            errors.extend(check(relative, path.read_text(encoding="utf-8")))
        except SyntaxError as exc:
            errors.append(f"{relative}:{exc.lineno}: 无法解析 Python 源文件")
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main(ROOT))
