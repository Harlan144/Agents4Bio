"""Stage-1 strict Python AST hygiene linter for contributor adapters.
NOTE: Static AST linting is defense-in-depth hygiene only; untrusted contributor adapters
MUST always be executed inside an isolated container (--sandbox apptainer/docker), never bare on a host/login node.
"""

from __future__ import annotations

import ast
from pathlib import Path

ALLOWED_TOP_IMPORTS = {
    "math",
    "json",
    "re",
    "numpy",
    "scipy",
    "pandas",
    "a4b",
}

ALLOWED_SDK_EXPORTS = {
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
    "estimate_10x_memory_mb",
    "coerce_numeric",
    "map_features",
    "pseudobulk",
    "expand_survival_event_table",
    "survival_matrix",
}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
    "hasattr",
    "type",
    "super",
    "memoryview",
}

FORBIDDEN_IO_ATTR_PREFIXES = ("read_", "to_", "from_", "load", "save")
FORBIDDEN_IO_ATTR_EXACT = {
    "open", "memmap", "genfromtxt", "fromfile", "frombuffer", "DataFrame.from_AlwaysBlock",
    "system", "popen", "spawn", "fork", " Path", " eval", "query",
}
ALLOWED_SDK_READERS = {
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
}


def lint_adapter_ast(code_or_path: str | Path) -> list[str]:
    """Return a list of AST hygiene violations in an adapter Python file."""
    if isinstance(code_or_path, Path):
        source = code_or_path.read_text(encoding="utf-8")
    else:
        source = code_or_path

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    errors: list[str] = []
    has_load_dataset = False
    sdk_aliases: set[str] = set()
    direct_sdk_readers: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in ALLOWED_TOP_IMPORTS:
                    errors.append(f"Line {node.lineno}: Disallowed import '{alias.name}'")
                elif top == "a4b":
                    if alias.name != "a4b.sdk":
                        errors.append(f"Line {node.lineno}: Only 'import a4b.sdk as sdk' is allowed from a4b")
                    else:
                        sdk_aliases.add(alias.asname or "a4b.sdk")

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0]
            if node.level > 0 or top not in ALLOWED_TOP_IMPORTS:
                errors.append(f"Line {node.lineno}: Disallowed import from '{mod}'")
            elif top == "a4b":
                imported_names = {a.name for a in node.names}
                if any(a.name == "*" for a in node.names):
                    errors.append(f"Line {node.lineno}: Wildcard imports are forbidden")
                elif mod == "a4b" and imported_names == {"sdk"}:
                    for a in node.names:
                        sdk_aliases.add(a.asname or "sdk")
                elif mod == "a4b.sdk":
                    bad = imported_names - ALLOWED_SDK_EXPORTS
                    if bad:
                        errors.append(
                            f"Line {node.lineno}: Disallowed import {sorted(bad)} from a4b.sdk; "
                            f"allowed: {sorted(ALLOWED_SDK_EXPORTS)}"
                        )
                    for a in node.names:
                        if a.name in ALLOWED_SDK_READERS:
                            direct_sdk_readers.add(a.asname or a.name)
                else:
                    errors.append(f"Line {node.lineno}: Only 'a4b.sdk' exports may be imported from a4b")
            else:
                for a in node.names:
                    if a.name == "*" or a.name.startswith(FORBIDDEN_IO_ATTR_PREFIXES) or a.name in FORBIDDEN_IO_ATTR_EXACT:
                        errors.append(f"Line {node.lineno}: Disallowed direct I/O or wildcard import '{a.name}' from '{mod}'")

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "load_dataset":
            has_load_dataset = True

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname in FORBIDDEN_CALLS:
                    errors.append(f"Line {node.lineno}: Disallowed builtin call '{fname}()'")
                elif fname.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and fname not in direct_sdk_readers:
                    errors.append(f"Line {node.lineno}: Disallowed I/O call '{fname}()'; use a4b.sdk.read_tsv / read_csv")

            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                is_sdk_reader = (
                    attr in ALLOWED_SDK_READERS
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in sdk_aliases
                )
                if not is_sdk_reader:
                    if attr.startswith(FORBIDDEN_IO_ATTR_PREFIXES) or attr in FORBIDDEN_IO_ATTR_EXACT:
                        # Allow benign pandas DataFrame.to_numpy / to_dict? Keep only to_numpy safe
                        if attr not in {"to_numpy", "to_list"}:
                            errors.append(
                                f"Line {node.lineno}: Disallowed I/O or dynamic method '.{attr}()'; "
                                "all file reads must go through a4b.sdk.read_tsv / read_csv"
                            )

        elif isinstance(node, ast.Attribute):
            attr = node.attr
            if attr == "_asdict":
                continue
            if attr.startswith("__"):
                errors.append(f"Line {node.lineno}: Disallowed dunder attribute access '.{attr}'")
            elif attr.startswith("_"):
                errors.append(f"Line {node.lineno}: Disallowed private attribute access '.{attr}'")
            elif attr in FORBIDDEN_IO_ATTR_EXACT:
                errors.append(f"Line {node.lineno}: Disallowed attribute '.{attr}'")
            elif attr.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and attr not in {"to_numpy", "to_list"}:
                is_sdk_attr = (
                    attr in ALLOWED_SDK_READERS
                    and isinstance(node.value, ast.Name)
                    and node.value.id in sdk_aliases
                )
                if not is_sdk_attr:
                    errors.append(
                        f"Line {node.lineno}: Disallowed I/O attribute reference '.{attr}'; "
                        "all file reads must use a4b.sdk.read_tsv / read_csv"
                    )

    if not has_load_dataset:
        errors.append("Adapter must define 'def load_dataset(input_dir):'")

    return errors
