"""Pluggable tree-sitter symbol extraction layer."""

from dataclasses import dataclass
from typing import Protocol

import tree_sitter_python as tspy
from tree_sitter import Language, Node, Parser


@dataclass(frozen=True)
class ExtractedSymbol:
    """A symbol extracted from source code."""

    name: str  # Bare name e.g. "save"
    qualified_name: str  # Qualified name e.g. "User.save" or "outer.inner"
    start_line: int  # 1-indexed inclusive
    end_line: int  # 1-indexed inclusive


class SymbolExtractor(Protocol):
    """Protocol for language-specific symbol extractors."""

    def extract(self, file_bytes: bytes) -> list[ExtractedSymbol]:
        """Extract symbols from source code bytes."""
        ...


class PythonSymbolExtractor:
    """Python symbol extractor using tree-sitter."""

    def __init__(self) -> None:
        self._language = Language(tspy.language())
        self._parser = Parser()
        self._parser.language = self._language

    def extract(self, file_bytes: bytes) -> list[ExtractedSymbol]:
        """Extract function and class definitions from Python code.

        Handles syntax errors gracefully (tree-sitter returns partial trees).
        Decorated functions/classes start line includes the decorator(s).
        Qualified names include enclosing class/function scope.
        """
        tree = self._parser.parse(file_bytes)
        symbols: list[ExtractedSymbol] = []
        self._walk_node(tree.root_node, scope=[], symbols=symbols)
        return symbols

    def _walk_node(
        self,
        node: Node,
        scope: list[str],
        symbols: list[ExtractedSymbol],
    ) -> None:
        """Recursively walk AST nodes extracting functions and classes."""
        for child in node.children:
            node_type = child.type
            target_node = child
            start_line = child.start_point[0] + 1

            # Handle decorated definitions: span starts at decorator, definition is inside
            if node_type == "decorated_definition":
                def_child = None
                for sub in child.children:
                    if sub.type in ("function_definition", "class_definition"):
                        def_child = sub
                        break
                if def_child is not None:
                    node_type = def_child.type
                    target_node = def_child
                    # start_line stays as child.start_point[0] + 1 (the decorator line)

            if node_type in ("function_definition", "class_definition"):
                name_node = target_node.child_by_field_name("name")
                if name_node is not None and name_node.text is not None:
                    name = name_node.text.decode("utf-8", errors="replace")
                    end_line = target_node.end_point[0] + 1
                    qual_scope = [*scope, name]
                    qualified_name = ".".join(qual_scope)

                    symbols.append(
                        ExtractedSymbol(
                            name=name,
                            qualified_name=qualified_name,
                            start_line=start_line,
                            end_line=end_line,
                        )
                    )

                    # Recurse into block/body with updated scope
                    body_node = target_node.child_by_field_name("body")
                    if body_node is not None:
                        self._walk_node(body_node, scope=qual_scope, symbols=symbols)
            elif node_type not in ("block", "module"):
                # Continue walking child nodes for nested blocks or compound statements
                self._walk_node(child, scope=scope, symbols=symbols)


class SymbolRegistry:
    """Registry mapping file extension -> SymbolExtractor."""

    def __init__(self) -> None:
        self._extractors: dict[str, SymbolExtractor] = {}
        # Register Python by default
        self.register(".py", PythonSymbolExtractor())

    def register(self, extension: str, extractor: SymbolExtractor) -> None:
        """Register an extractor for a file extension (e.g. '.py')."""
        ext = extension.lower()
        if not ext.startswith("."):
            ext = f".{ext}"
        self._extractors[ext] = extractor

    def is_supported(self, path: str) -> bool:
        """Check if file path extension is supported for symbol extraction."""
        ext = self._get_extension(path)
        return ext in self._extractors

    def extract(self, path: str, file_bytes: bytes) -> list[ExtractedSymbol] | None:
        """Extract symbols from file bytes if extension is supported, else None."""
        ext = self._get_extension(path)
        extractor = self._extractors.get(ext)
        if extractor is None:
            return None
        return extractor.extract(file_bytes)

    @staticmethod
    def _get_extension(path: str) -> str:
        """Get file extension lowercased (e.g. '.py')."""
        dot_idx = path.rfind(".")
        if dot_idx == -1:
            return ""
        return path[dot_idx:].lower()
