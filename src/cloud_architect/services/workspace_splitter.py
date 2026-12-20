from collections.abc import Sequence
from logging import getLogger
from pathlib import Path

from llama_index.core import Document
from llama_index.core.node_parser import CodeSplitter, SentenceSplitter
from llama_index.core.node_parser.node_utils import build_nodes_from_splits
from llama_index.core.schema import BaseNode
from llama_index.core.utils import get_tokenizer

logger = getLogger(__name__)
TEXT_CHUNK_SIZE = 512

CODE_LANGUAGES = {
    ".py": "python",
    ".tf": "hcl",
    ".hcl": "hcl",
    ".sh": "bash",
    ".bash": "bash",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".sql": "sql",
    ".go": "go",
    ".java": "java",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".toml": "toml",
}
CODE_FILENAMES = {
    "Dockerfile": "dockerfile",
    "Containerfile": "dockerfile",
    "Makefile": "make",
}


def split_workspace_documents(documents: Sequence[Document]) -> list[BaseNode]:
    """Split loaded workspace documents and preserve their source metadata."""
    text_splitter = SentenceSplitter(chunk_size=TEXT_CHUNK_SIZE, chunk_overlap=64)
    code_splitters: dict[str, CodeSplitter] = {}
    nodes: list[BaseNode] = []

    for document in documents:
        if not document.text.strip():
            continue

        source = document.metadata.get("source")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("Each workspace document must have source metadata.")

        kind = document.metadata.get("kind")
        if kind == "picture":
            nodes.extend(_build_evidence_nodes([document.text], document))
            continue
        if kind == "table":
            chunks = _split_markdown_table(document.text)
            if chunks:
                nodes.extend(_build_evidence_nodes(chunks, document))
                continue

        path = Path(source)
        language = CODE_FILENAMES.get(path.name) or CODE_LANGUAGES.get(path.suffix.lower())
        if path.name.lower().startswith(("dockerfile.", "containerfile.")):
            language = "dockerfile"

        if language is None:
            nodes.extend(text_splitter.get_nodes_from_documents([document]))
            continue

        if language not in code_splitters:
            code_splitters[language] = CodeSplitter(
                language=language,
                max_chars=2_000,
            )

        try:
            nodes.extend(code_splitters[language].get_nodes_from_documents([document]))
        except ValueError:
            logger.warning("Could not parse %s as %s; using text chunks", source, language)
            nodes.extend(text_splitter.get_nodes_from_documents([document]))

    return nodes


def _build_evidence_nodes(chunks: list[str], document: Document) -> list[BaseNode]:
    nodes: list[BaseNode] = list(build_nodes_from_splits(chunks, document))
    for node in nodes:
        node.metadata = document.metadata.copy()
    return nodes


def _split_markdown_table(text: str) -> list[str]:
    """Group whole table rows into chunks, repeating the column headers."""
    lines = text.strip().splitlines()
    if len(lines) < 3 or not all(line.strip().startswith("|") for line in lines):
        return []
    separator_cells = [cell.strip().strip(":") for cell in lines[1].strip().strip("|").split("|")]
    if any(set(cell) != {"-"} for cell in separator_cells):
        return []

    header = lines[:2]
    tokenize = get_tokenizer()
    chunks = []
    rows = []
    for row in lines[2:]:
        if rows and len(tokenize("\n".join([*header, *rows, row]))) > TEXT_CHUNK_SIZE:
            chunks.append("\n".join([*header, *rows]))
            rows = []
        rows.append(row)
    chunks.append("\n".join([*header, *rows]))
    return chunks
