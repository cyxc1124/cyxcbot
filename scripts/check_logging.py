"""Check direct logging calls without importing bot code or reading configuration."""

import ast
import re
import sys
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRECT_OUTPUT = {
    "print",
    "builtins.print",
    "sys.stdout.write",
    "sys.stderr.write",
    "sys.stdout.writelines",
    "sys.stderr.writelines",
    "traceback.print_exc",
    "traceback.print_exception",
    "traceback.print_stack",
    "traceback.print_tb",
    "traceback.format_exc",
    "traceback.format_exception",
    "traceback.format_exception_only",
    "traceback.format_stack",
    "traceback.format_tb",
}
STDLIB_CALLS = frozenset(
    "getLogger Logger basicConfig disable dictConfig fileConfig "
    "debug info warning warn error exception critical fatal log".split()
)
CONFIG_METHODS = frozenset(
    "configure add remove enable disable setLevel addHandler removeHandler "
    "addFilter removeFilter".split()
)
LOG_SETUP = {
    "shared.logging.install_log_broadcast",
    "shared.logging.broadcast.install_log_broadcast",
    "shared.logging.file_sink.install_file_log_sink",
    "shared.logging.inbound.install_inbound_log_policy",
    "shared.logging.levels.set_file_log_level",
    "shared.logging.sources.configure_logging",
}
ADMIN_HOOKS = {
    "shared.logging.broadcast.bridge_uvicorn_loggers",
    "shared.logging.levels.on_config_reload",
}
EVENT_TEXT = {
    "event.message",
    "event.original_message",
    "event.reply.message",
    "event.get_message",
    "event.get_plaintext",
    "event.get_original_message",
    "shared.adapter.inbound.plaintext_of",
    "message_text.collect_message_text",
}
SENSITIVE = re.compile(
    r"(?:^|_)(?:cookies?|token|bearer|password(?:_hash)?|secret(?:_key)?|api_key|"
    r"authorization|db_url|database_url|raw_message|message_text)$"
)


def sensitive_name(name: str) -> bool:
    name = name.lower().replace("-", "_")
    return not name.startswith(("has_", "is_")) and SENSITIVE.search(name) is not None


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

    def _exposes_value(self, node: ast.AST) -> bool:
        """Inspect emitted values, not conditions, counts or calls to masking helpers."""
        if (
            isinstance(node, (ast.Attribute, ast.Call))
            and self._name(node) in EVENT_TEXT
        ):
            return True
        match node:
            case ast.Name(id=name) | ast.Attribute(attr=name):
                return sensitive_name(name)
            case (
                ast.Subscript(value=source, slice=key)
                | ast.Call(func=ast.Attribute(attr="get", value=source), args=[key, *_])
            ):
                return self._exposes_value(source) or (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and sensitive_name(key.value)
                )
            case ast.Call(func=func, args=[ast.Constant(value=str() as key), *_]) if (
                self._name(func) == "os.getenv"
            ):
                return sensitive_name(key)
            case ast.Call(
                func=ast.Attribute(
                    attr="strip" | "lstrip" | "rstrip" | "extract_plain_text",
                    value=source,
                )
            ):
                return self._exposes_value(source)
            case ast.BoolOp(op=ast.Or(), values=values):
                return any(self._exposes_value(value) for value in values)
            case ast.BoolOp(op=ast.And(), values=values):
                return self._exposes_value(values[-1])
            case ast.IfExp():
                return self._exposes_value(node.body) or self._exposes_value(
                    node.orelse
                )
            case ast.Call(
                func=ast.Name(id="str" | "repr") | ast.Attribute(attr="format")
            ):
                return self._exposes_arguments(node)
            case (
                ast.JoinedStr()
                | ast.FormattedValue()
                | ast.BinOp()
                | ast.Tuple()
                | ast.List()
                | ast.Dict()
            ):
                return any(
                    self._exposes_value(arg) for arg in ast.iter_child_nodes(node)
                )
        return False

    def _exposes_arguments(self, node: ast.Call) -> bool:
        return any(self._exposes_value(arg) for arg in node.args) or any(
            self._exposes_value(kw.value) for kw in node.keywords
        )

    def visit_Call(self, node: ast.Call):
        name = self._name(node.func)
        method = name.rsplit(".", 1)[-1]
        location = f"{self.path}:{node.lineno}"
        if name in DIRECT_OUTPUT:
            self.errors.append(f"{location}: 请使用 NoneBot 日志及异常处理")
        elif not self.infrastructure and (
            name.startswith("loguru.logger.")
            or (name.startswith("logging.") and method in STDLIB_CALLS)
            or (name.startswith("logging.root.") and method in CONFIG_METHODS)
            or name in LOG_SETUP
            or (name in ADMIN_HOOKS and self.path != Path("admin/startup.py"))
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
            if self._exposes_arguments(node):
                self.errors.append(f"{location}: 请勿直接记录凭据或消息原文")
        self.generic_visit(node)


def check(path: Path, source: str) -> list[str]:
    checker = LoggingCheck(path)
    # Python can include the entire source line when showing parser warnings.
    with warnings.catch_warnings(action="ignore", category=SyntaxWarning):
        tree = ast.parse(source, filename=str(path))
    checker.visit(tree)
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
