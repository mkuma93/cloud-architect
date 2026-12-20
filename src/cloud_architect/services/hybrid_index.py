"""Workspace-local vector, Terraform dependency, and document retrieval."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from pathlib import PurePosixPath
from re import findall

from llama_index.core import Document, VectorStoreIndex
from llama_index.core.embeddings import BaseEmbedding
from llama_index.core.schema import BaseNode, TextNode

from .workspace import WorkspaceSession
from .workspace_loader import load_workspace
from .workspace_splitter import split_workspace_documents


def build_hybrid_workspace_index(
    workspace: WorkspaceSession, embed_model: BaseEmbedding,
) -> HybridWorkspaceIndex:
    """Load and index one workspace with the caller's embedding model."""
    return HybridWorkspaceIndex(load_workspace(workspace), embed_model)


class HybridWorkspaceIndex:
    """Combine evidence channels without treating document proximity as a dependency."""

    def __init__(self, documents: Sequence[Document], embed_model: BaseEmbedding) -> None:
        nodes = split_workspace_documents(documents)
        if not nodes:
            raise ValueError("The workspace has no indexable content.")
        self.vector_index = VectorStoreIndex(nodes=nodes, embed_model=embed_model)
        self._pages = defaultdict(list)
        self._document_mentions = defaultdict(list)
        for node in nodes:
            if node.metadata.get("category") != "docs":
                continue
            self._pages[_page_key(node)].append(node)
            for symbol in _symbols_in(node.get_content()):
                self._document_mentions[symbol].append(node)

        self._declarations, references = _terraform_declarations(documents)
        self._symbols = defaultdict(list)
        self._dependencies = defaultdict(list)
        self._dependents = defaultdict(list)
        for key, targets in references.items():
            directory, symbol = key
            self._symbols[symbol].append(key)
            for target in sorted(targets):
                target_key = (directory, target)
                if target_key in self._declarations and target_key != key:
                    self._dependencies[key].append(target_key)
                    self._dependents[target_key].append(key)

    def retrieve(self, query: str, *, vector_limit: int = 5, graph_limit: int = 12) -> list[dict]:
        """Return cited evidence with its retrieval channel and relationship."""
        if not query.strip() or vector_limit < 1 or graph_limit < 1:
            raise ValueError("Provide a query and positive retrieval limits.")

        vector_hits = self.vector_index.as_retriever(similarity_top_k=vector_limit).retrieve(query)
        evidence = []
        seen = {}

        def add(node: BaseNode, channel: str, relationship: str, related_to: str | None = None) -> bool:
            route = {"channel": channel, "relationship": relationship, "related_to": related_to}
            if node.node_id in seen:
                if route not in seen[node.node_id]["routes"]:
                    seen[node.node_id]["routes"].append(route)
                return False
            record = {
                "text": node.get_content(),
                "citation": dict(node.metadata),
                "routes": [route],
            }
            if node.metadata.get("category") == "docs":
                record["citation"]["status"] = "documented"
            seen[node.node_id] = record
            evidence.append(record)
            return True

        remaining = graph_limit
        symbols = dict.fromkeys([
            *_symbols_in(query),
            *(symbol for hit in vector_hits for symbol in _symbols_in(hit.node.get_content())),
        ])
        for symbol in symbols:
            for key in self._symbols.get(symbol, []):
                if remaining and add(self._declarations[key], "terraform", "declaration"):
                    remaining -= 1
                for relationship, neighbors in (
                    ("depends_on", self._dependencies[key]), ("depended_on_by", self._dependents[key]),
                ):
                    for neighbor in neighbors:
                        if remaining and add(self._declarations[neighbor], "terraform", relationship, symbol):
                            remaining -= 1

        for hit in vector_hits:
            add(hit.node, "vector", "semantic_match")

        # Document edges express location or an exact mention, never a cloud dependency.
        remaining = graph_limit
        document_seeds = [hit.node for hit in vector_hits]
        for symbol in symbols:
            for node in self._document_mentions.get(symbol, [])[:2]:
                if remaining:
                    document_seeds.append(node)
                    if add(node, "document_graph", "mentions_symbol", symbol):
                        remaining -= 1
        for seed in document_seeds:
            page_key = _page_key(seed)
            if page_key[1] is None:
                continue
            related = sorted(
                self._pages.get(page_key, []),
                key=lambda node: node.metadata.get("kind") not in {"picture", "table", "section_header"},
            )
            for node in [node for node in related if node.node_id != seed.node_id][:2]:
                if remaining and add(node, "document_graph", "same_source_page"):
                    remaining -= 1
        return evidence


def _page_key(node: BaseNode) -> tuple:
    return node.metadata.get("source"), node.metadata.get("page")


def _symbols_in(text: str) -> list[str]:
    return findall(r"\b(?:data\.[\w-]+\.[\w-]+|[\w-]+\.[\w-]+)\b", text)


def _terraform_declarations(documents: Sequence[Document]) -> tuple[dict, dict]:
    from tree_sitter_language_pack import get_parser

    parser = get_parser("hcl")
    declarations = {}
    references = {}
    duplicates = set()
    for document in documents:
        source = document.metadata.get("source", "")
        if PurePosixPath(source).suffix != ".tf":
            continue
        directory = str(PurePosixPath(source).parent)
        root = parser.parse(document.text.encode()).root_node
        if root.has_error:
            continue
        for body in root.named_children:
            if body.type != "body":
                continue
            for block in body.named_children:
                if block.type != "block":
                    continue
                symbol = _block_symbol(block)
                if symbol is None:
                    continue
                key = (directory, symbol)
                if key in declarations:
                    duplicates.add(key)
                    continue
                declarations[key] = TextNode(text=block.text.decode(), metadata={
                    **document.metadata,
                    "status": "declared",
                    "symbol": symbol,
                    "module_directory": directory,
                    "line_start": block.start_point.row + 1,
                    "line_end": block.end_point.row + 1,
                })
                references[key] = _block_references(block)
    for key in duplicates:
        declarations.pop(key)
        references.pop(key)
    return declarations, references


def _block_symbol(block) -> str | None:
    children = block.named_children
    kind = children[0].text.decode() if children else ""
    labels = [child.text.decode().strip('"') for child in children if child.type == "string_lit"]
    if kind in {"resource", "data"} and len(labels) == 2:
        return ".".join(labels if kind == "resource" else [kind, *labels])
    if kind == "module" and len(labels) == 1:
        return f"module.{labels[0]}"
    return None


def _block_references(block) -> set[str]:
    references = set()
    pending = [block]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        children = node.named_children
        for index, child in enumerate(children):
            if child.type != "variable_expr":
                continue
            parts = [child.text.decode()]
            for following in children[index + 1:]:
                if following.type != "get_attr":
                    break
                parts.append(following.text.decode().lstrip("."))
            length = 3 if parts[0] == "data" else 2
            if len(parts) >= length:
                references.add(".".join(parts[:length]))
    return references
