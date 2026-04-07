import ast
from typing import Optional


def build_ast(code: str) -> ast.AST:
    """
    Minimal replacement for r2e.pat.ast.explorer.build_ast.
    Parses Python source into an AST and annotates each node
    with a `parent` attribute for upward traversal.
    """
    tree = ast.parse(code)

    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            setattr(child, "parent", parent)

    return tree


def find_def_in_ast(tree: ast.AST, name: str) -> Optional[ast.AST]:
    """
    Find the first function or async function definition with the given name.
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None

