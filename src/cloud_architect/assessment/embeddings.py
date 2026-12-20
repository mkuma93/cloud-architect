"""Local term embeddings for the assessment CLI."""

import re
from hashlib import blake2b

from llama_index.core.embeddings import BaseEmbedding


class LocalTermEmbedding(BaseEmbedding):
    """Hash terms locally for the CLI's lightweight lexical retrieval baseline."""

    def _get_text_embedding(self, text: str) -> list[float]:
        vector = [0.0] * 2048
        for term in re.findall(r"[a-z0-9]+", text.lower()):
            bucket = int.from_bytes(blake2b(term.encode(), digest_size=2).digest()) % len(vector)
            vector[bucket] += 1
        return vector

    def _get_query_embedding(self, query: str) -> list[float]:
        return self._get_text_embedding(query)

    async def _aget_query_embedding(self, query: str) -> list[float]:
        return self._get_query_embedding(query)
