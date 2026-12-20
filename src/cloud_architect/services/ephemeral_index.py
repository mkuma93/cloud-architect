"""Public entry points for workspace-scoped in-memory indexes."""

from collections.abc import Sequence
from typing import Literal

from llama_index.core import Document, VectorStoreIndex
from llama_index.core.embeddings import BaseEmbedding

from .hybrid_index import HybridWorkspaceIndex
from .hybrid_index import build_hybrid_workspace_index as _build_hybrid_workspace_index
from .workspace import WorkspaceSession
from .workspace_loader import load_workspace
from .workspace_splitter import split_workspace_documents


def build_workspace_index(
    workspace: WorkspaceSession,
    embed_model: BaseEmbedding,
    *,
    mode: Literal["vector", "hybrid"] = "hybrid",
) -> VectorStoreIndex | HybridWorkspaceIndex:
    """Build the selected in-memory retrieval index for one workspace."""
    if mode == "hybrid":
        return build_hybrid_workspace_index(workspace, embed_model)
    if mode == "vector":
        return build_ephemeral_index(load_workspace(workspace), embed_model)
    raise ValueError(f"Unsupported workspace index mode: {mode}")


def build_hybrid_workspace_index(
    workspace: WorkspaceSession, embed_model: BaseEmbedding,
) -> HybridWorkspaceIndex:
    """Build the hybrid index used by application assessments."""
    return _build_hybrid_workspace_index(workspace, embed_model)


def build_ephemeral_index(
    documents: Sequence[Document],
    embed_model: BaseEmbedding,
) -> VectorStoreIndex:
    """Build the vector-only baseline for a workspace."""
    nodes = split_workspace_documents(documents)
    if not nodes:
        raise ValueError("The workspace has no indexable content.")

    return VectorStoreIndex(nodes=nodes, embed_model=embed_model)
