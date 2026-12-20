"""Retrieve Python HTTP handler and local callee evidence without executing workspace code."""

import ast
from pathlib import PurePosixPath

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "route", "api_route", "websocket"}
PROBE_ROUTES = {"/health", "/healthz", "/ready", "/readyz", "/livez"}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _excerpt(source: str, text: str, node: ast.AST, *, start: int | None = None) -> dict:
    first = start or node.lineno
    last = node.end_lineno
    lines = text.splitlines()
    selected = {first, node.lineno}
    for child in ast.walk(node):
        if isinstance(child, (ast.Call, ast.Import, ast.ImportFrom, ast.If, ast.Match)):
            selected.add(child.lineno)
        if isinstance(child, ast.Call):
            selected.update(argument.lineno for argument in child.args)
    # Show original lines rather than inventing a summary of the handler.
    snippet = "\n".join(f"{number}: {lines[number - 1].strip()}" for number in sorted(selected))
    return {
        "text": snippet[:1600],
        "citation": {"source": source, "line_start": first, "line_end": last, "status": "code"},
    }


def python_route_evidence(files: dict[str, str], limit: int = 8) -> list[dict]:
    trees = {}
    for source, text in files.items():
        if PurePosixPath(source).suffix != ".py":
            continue
        try:
            trees[source] = ast.parse(text)
        except SyntaxError:
            continue

    excerpts = []
    seen = set()

    def include_function(source: str, function: ast.AST, depth: int, *, start: int | None = None) -> None:
        key = (source, function.lineno)
        if key in seen or len(excerpts) >= limit:
            return
        seen.add(key)
        excerpts.append(_excerpt(source, files[source], function, start=start))
        if depth == 0:
            return
        tree = trees[source]
        referenced = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        for imports in [*tree.body, *ast.walk(function)]:
            if len(excerpts) >= limit - 1:
                break
            if not isinstance(imports, ast.ImportFrom) or not imports.module or imports.level:
                continue
            names = {name.name for name in imports.names if (name.asname or name.name) in referenced}
            if not names:
                continue
            module_path = imports.module.replace(".", "/") + ".py"
            matches = [path for path in trees if path == module_path or path.endswith("/" + module_path)]
            if len(matches) != 1:
                continue
            callee_source = matches[0]
            for callee in trees[callee_source].body:
                if len(excerpts) >= limit - 1:
                    break
                if isinstance(callee, FUNCTIONS) and callee.name in names and (callee_source, callee.lineno) not in seen:
                    excerpts.append(_excerpt(source, files[source], imports))
                    include_function(callee_source, callee, depth - 1)
        for callee in tree.body:
            if isinstance(callee, FUNCTIONS) and callee.name in referenced:
                include_function(source, callee, depth - 1)

    for source, tree in trees.items():
        if not any(
            isinstance(node, ast.ImportFrom) and node.module in {"fastapi", "flask"}
            or isinstance(node, ast.Import) and any(name.name in {"fastapi", "flask"} for name in node.names)
            for node in tree.body
        ):
            continue
        for handler in tree.body:
            if not isinstance(handler, FUNCTIONS):
                continue
            routes = [
                decorator for decorator in handler.decorator_list
                if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr in HTTP_METHODS and decorator.args
                and isinstance(decorator.args[0], ast.Constant) and isinstance(decorator.args[0].value, str)
                and decorator.args[0].value not in PROBE_ROUTES
            ]
            if not routes:
                continue
            include_function(source, handler, 2, start=routes[0].lineno)
            if len(excerpts) >= limit:
                return excerpts
    return excerpts
