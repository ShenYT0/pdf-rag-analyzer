"""
Graph RAG Orchestration Service - Core business logic
Powered by LangChain LCEL (LangChain Expression Language)
Integrates the complete pipeline: OCR → Chunking → Vectorization → Graph Construction → Retrieval → Generation
"""

import uuid
import asyncio
import hashlib
from datetime import datetime
from typing import AsyncGenerator, Optional
from langchain_core.prompts import ChatPromptTemplate

from app.core.config import get_settings
from app.core.logger import logger
from app.models.schemas import (
    PDFUploadResponse,
    ChatResponse,
    ChatMessage,
    StreamChunk,
    CitationsResponse,
    CitationItem,
    SystemStats,
    GraphContext,
    PDFListItem,
    PDFListResponse,
    DeleteAllResponse,
)

from app.models.database import neo4j_conn
from app.services.ocr_service import get_ocr_service
from app.services.embedding_service import get_embedding_service
from app.services.llm_service import get_llm_service
from app.services.milvus_service import get_milvus_service
from app.services.neo4j_service import get_neo4j_service
from app.services.chunking_service import get_chunking_service


class GraphRAGService:
    """Graph RAG core orchestration service powered by LangChain"""

    # In-memory store for chat citation records (chat_id -> citations)
    _chat_citations: dict[str, list[dict]] = {}

    # In-memory cache for compacted conversation summaries.
    # chat_id -> {"summary": str, "summarized_count": int, "digest": str}
    _chat_summaries: dict[str, dict] = {}

    # LangChain ChatPromptTemplate for RAG (used for reference/extension)
    _rag_prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "You are a professional knowledge Q&A assistant. Please answer the user's question based on the retrieved context information below.\n"
            "Requirements:\n"
            "1. Prioritize using information from the context to answer\n"
            "2. If context information is insufficient, you may supplement with your knowledge, but clarify this\n"
            "3. Answers should be accurate, clear, and well-structured\n"
            "4. If you cannot answer, please honestly state so\n\n"
            "Context information:\n{context}"
        ),
        ("human", "{query}"),
    ])

    # ────────────────── PDF Processing Pipeline ──────────────────

    async def process_pdf(self, file_bytes: bytes, filename: str) -> PDFUploadResponse:
        """
        Complete PDF processing pipeline:
        1. OCR text extraction
        2. Text chunking (LangChain RecursiveCharacterTextSplitter)
        3. Vectorization (LangChain OpenAIEmbeddings) + Milvus storage (langchain-milvus)
        4. Triple extraction (LangChain ChatOpenAI) + Neo4j storage

        Args:
            file_bytes: PDF file binary content
            filename: File name

        Returns:
            PDFUploadResponse
        """
        file_id = str(uuid.uuid4())
        logger.info("Starting PDF processing: %s (file_id=%s)", filename, file_id)

        # Step 1: OCR text extraction
        ocr_service = get_ocr_service()
        full_text = await ocr_service.extract_text_from_pdf(file_bytes)

        if not full_text or not full_text.strip():
            raise ValueError("PDF text extraction failed, file may be empty or unparseable")

        # Step 2: Text chunking (powered by LangChain RecursiveCharacterTextSplitter)
        chunking_service = get_chunking_service()
        chunks = chunking_service.split_text(full_text, file_id)

        if not chunks:
            raise ValueError("Text chunking failed, no valid text blocks generated")

        logger.info("PDF chunking complete: %d text blocks", len(chunks))

        # Step 3: Batch vectorization (powered by LangChain OpenAIEmbeddings)
        embedding_service = get_embedding_service()
        contents = [c.content for c in chunks]
        embeddings = await embedding_service.embed_texts(contents)

        # Step 4: Store into Milvus (powered by langchain-milvus)
        milvus_service = get_milvus_service()
        chunk_ids = [c.chunk_id for c in chunks]
        milvus_service.insert_chunks(
            chunk_ids=chunk_ids,
            embeddings=embeddings,
            contents=contents,
            file_id=file_id,
        )

        upload_time_str = datetime.now().isoformat()

        # Step 5: Triple extraction (powered by LangChain ChatOpenAI) + Neo4j storage
        llm_service = get_llm_service()
        neo4j_service = get_neo4j_service()

        total_entities = 0
        total_relations = 0

        # Use a semaphore to limit concurrency and avoid API overload
        semaphore = asyncio.Semaphore(5)

        async def process_chunk(idx: int):
            nonlocal total_entities, total_relations
            chunk = chunks[idx]
            async with semaphore:
                try:
                    # Extract triples (powered by LangChain ChatPromptTemplate + ChatOpenAI)
                    triples = await llm_service.extract_triples(chunk.content)

                    # Store into Neo4j
                    e_count, r_count = await neo4j_service.store_triples(
                        triples=triples,
                        chunk_id=chunk.chunk_id,
                        file_id=file_id,
                        filename=filename,
                        upload_time=upload_time_str,
                    )
                    return e_count, r_count
                except Exception as e:
                    logger.warning("Failed to process chunk %d: %s", idx, str(e))
                    return 0, 0

        # Process all chunks concurrently
        results = await asyncio.gather(
            *[process_chunk(i) for i in range(len(chunks))],
            return_exceptions=True,
        )

        for r in results:
            if isinstance(r, tuple):
                total_entities += r[0]
                total_relations += r[1]

        logger.info(
            "PDF processing complete: file_id=%s, chunks=%d, entities=%d, relations=%d",
            file_id, len(chunks), total_entities, total_relations,
        )

        return PDFUploadResponse(
            file_id=file_id,
            filename=filename,
            total_chunks=len(chunks),
            total_entities=total_entities,
            total_relations=total_relations,
        )

    # ────────────────── Graph RAG Retrieval & Generation ──────────────────

    def _build_rag_context(self, graph_context: GraphContext) -> str:
        """
        Build context string for LangChain prompt from graph context

        Args:
            graph_context: Graph retrieval context

        Returns:
            Formatted context string
        """
        context_parts = []

        # Text block contents
        if graph_context.chunk_contents:
            context_parts.append("[Relevant Text Segments]")
            for i, content in enumerate(graph_context.chunk_contents, 1):
                context_parts.append(f"Segment {i}:\n{content}")

        # Graph entities
        if graph_context.entities:
            context_parts.append("\n[Knowledge Graph Entities]")
            context_parts.append(", ".join(graph_context.entities))

        # Graph relations
        if graph_context.relations:
            context_parts.append("\n[Knowledge Graph Relations]")
            for rel in graph_context.relations:
                context_parts.append(f"- {rel}")

        return "\n".join(context_parts) if context_parts else "No relevant context found"

    # ────────────────── Conversation History & Compaction ──────────────────

    @staticmethod
    def _normalize_history(history: list[ChatMessage]) -> list[dict]:
        """Keep only well-formed user/assistant turns with non-empty content."""
        normalized: list[dict] = []
        for message in history:
            content = (message.content or "").strip()
            if message.role not in ("user", "assistant") or not content:
                continue
            normalized.append({"role": message.role, "content": content})
        return normalized

    @staticmethod
    def _history_digest(messages: list[dict]) -> str:
        """Stable fingerprint used to validate the in-memory summary cache."""
        hasher = hashlib.sha256()
        for message in messages:
            hasher.update(message["role"].encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(message["content"].encode("utf-8"))
            hasher.update(b"\x00")
        return hasher.hexdigest()

    def _select_recent_history(self, history: list[dict]) -> tuple[int, list[dict]]:
        """
        Decide how much history to keep verbatim.

        Returns:
            (split index, recent messages). A split index of 0 means the whole
            history fits within CHAT_CONTEXT_MAX_CHARS and needs no summary.
        """
        settings = get_settings()
        total_chars = sum(len(message["content"]) for message in history)
        if total_chars <= settings.CHAT_CONTEXT_MAX_CHARS:
            return 0, history

        cutoff = len(history)
        recent_chars = 0
        recent_count = 0

        # Walk backwards until the recent-window budgets are reached. At least
        # the latest message is always kept, even if it alone is very long.
        while cutoff > 0 and recent_count < settings.CHAT_CONTEXT_RECENT_MAX_MESSAGES:
            message_chars = len(history[cutoff - 1]["content"])
            if (
                recent_count > 0
                and recent_chars + message_chars > settings.CHAT_CONTEXT_RECENT_MAX_CHARS
            ):
                break
            cutoff -= 1
            recent_chars += message_chars
            recent_count += 1

        # If every message landed in the recent window, still leave one turn
        # outside it so the older context can be compressed.
        if cutoff == 0 and len(history) > 1:
            cutoff = 1

        return cutoff, history[cutoff:]

    @staticmethod
    def _fallback_summary(
        previous_summary: str,
        messages: list[dict],
        max_chars: int,
    ) -> str:
        """Deterministic fallback used when the summarization LLM is unavailable."""
        parts: list[str] = []
        if previous_summary.strip():
            parts.append(previous_summary.strip())
        for message in messages:
            label = "User" if message["role"] == "user" else "Assistant"
            parts.append(f"{label}: {message['content']}")

        text = "\n".join(parts).strip()
        if not text:
            return ""
        if max_chars <= 1:
            return text[:max_chars]
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 1].rstrip() + "…"

    async def _prepare_history(
        self,
        chat_id: str,
        history: list[dict],
    ) -> tuple[list[dict], Optional[str]]:
        """
        Compress older turns into a summary and return (recent history, summary).

        Summaries are cached per chat and updated incrementally, so a long
        conversation is only summarized again after the recent window grows
        past the configured budget.
        """
        settings = get_settings()
        cutoff, recent = self._select_recent_history(history)
        if cutoff <= 0:
            return recent, None

        cached = self._chat_summaries.get(chat_id)
        cached_count = 0
        previous_summary = ""

        if cached and cached["summarized_count"] <= cutoff:
            candidate_count = int(cached["summarized_count"])
            if self._history_digest(history[:candidate_count]) == cached["digest"]:
                cached_count = candidate_count
                previous_summary = str(cached["summary"])

        if cached_count == cutoff:
            return recent, previous_summary

        segment = history[cached_count:cutoff]
        try:
            summary = await get_llm_service().summarize_conversation(
                messages=segment,
                previous_summary=previous_summary,
                max_chars=settings.CHAT_SUMMARY_MAX_CHARS,
            )
        except Exception as e:
            logger.warning(
                "History compaction failed for chat_id=%s, using fallback: %s",
                chat_id, str(e),
            )
            summary = ""

        if not summary:
            summary = self._fallback_summary(
                previous_summary, segment, settings.CHAT_SUMMARY_MAX_CHARS
            )

        self._chat_summaries[chat_id] = {
            "summary": summary,
            "summarized_count": cutoff,
            "digest": self._history_digest(history[:cutoff]),
        }
        logger.info(
            "Compacted conversation: chat_id=%s summarized=%d recent=%d recent_chars=%d",
            chat_id,
            cutoff,
            len(history) - cutoff,
            sum(len(message["content"]) for message in recent),
        )
        return recent, summary or None

    @staticmethod
    def _build_retrieval_query(query: str, history: list[dict]) -> str:
        """
        Include the most recent user turn in the vector-search query so
        elliptical follow-ups ("what about its limitations?") still retrieve
        relevant chunks. The final answer prompt keeps the full history.
        """
        recent_user_messages = [
            message["content"] for message in history if message["role"] == "user"
        ][-1:]
        if not recent_user_messages:
            return query

        combined = "\n".join(recent_user_messages + [query])
        return combined[-1200:]

    @staticmethod
    def _build_llm_messages(
        query: str,
        context_str: str,
        history: list[dict],
        summary: Optional[str],
    ) -> list[dict]:
        """Assemble system prompt + compressed memory + history + current query."""
        system_content = (
            "You are a professional knowledge Q&A assistant. Please answer the user's question based on the retrieved context information below.\n"
            "Requirements:\n"
            "1. Prioritize using information from the context to answer\n"
            "2. Use the conversation history to understand follow-up questions, pronouns, and references\n"
            "3. If context information is insufficient, you may supplement with your knowledge, but clarify this\n"
            "4. Answers should be accurate, clear, and well-structured\n"
            "5. If you cannot answer, please honestly state so\n\n"
            f"Context information:\n{context_str}"
        )

        messages: list[dict] = [{"role": "system", "content": system_content}]
        if summary:
            messages.append({
                "role": "system",
                "content": (
                    "Summary of the earlier conversation (use it to maintain continuity):\n"
                    f"{summary}"
                ),
            })
        messages.extend(history)
        messages.append({"role": "user", "content": query})
        return messages

    async def _prepare_chat_context(
        self,
        query: str,
        top_k: Optional[int],
        chat_id: str,
        history: list[ChatMessage],
    ) -> tuple[list[dict], GraphContext, list[dict], Optional[str]]:
        """Normalize history, retrieve context, and compact old turns in parallel."""
        normalized = self._normalize_history(history)
        current_query = query.strip()

        # Defensive: never duplicate the current question if a client includes
        # it in history as well.
        if (
            normalized
            and normalized[-1]["role"] == "user"
            and normalized[-1]["content"] == current_query
        ):
            normalized = normalized[:-1]

        retrieval_query = self._build_retrieval_query(current_query, normalized)
        (search_results, graph_context), (recent_history, summary) = await asyncio.gather(
            self._retrieve_context(retrieval_query, top_k=top_k or get_settings().TOP_K),
            self._prepare_history(chat_id, normalized),
        )
        return search_results, graph_context, recent_history, summary

    async def _retrieve_context(
        self,
        query: str,
        top_k: int = 5,
    ) -> tuple[list[dict], GraphContext]:
        """
        Graph RAG retrieval logic:
        1. Vectorize the query and retrieve Top-K similar chunks from Milvus
        2. Query related entities and subgraph relations from Neo4j using chunk_ids
        3. Fuse the context

        Args:
            query: User query
            top_k: Number of results to retrieve

        Returns:
            (Search result list, Graph context)
        """
        settings = get_settings()
        if top_k is None:
            top_k = settings.TOP_K

        # 1. Vectorize query (powered by LangChain OpenAIEmbeddings)
        embedding_service = get_embedding_service()
        query_embedding = await embedding_service.embed_single(query)

        # 2. Milvus vector search (powered by langchain-milvus)
        milvus_service = get_milvus_service()
        search_results = milvus_service.search_similar(query_embedding, top_k=top_k)

        if not search_results:
            return search_results, GraphContext()

        # 3. Neo4j subgraph retrieval
        chunk_ids = [r["chunk_id"] for r in search_results]
        neo4j_service = get_neo4j_service()
        subgraph = await neo4j_service.get_subgraph_by_chunk_ids(chunk_ids, max_depth=2)

        # 4. Build graph context
        graph_context = GraphContext(
            chunk_contents=[r["content"] for r in search_results],
            entities=[e["name"] for e in subgraph.get("entities", [])],
            relations=[
                f"{r['head']} -[{r['relation']}]-> {r['tail']}"
                for r in subgraph.get("relations", [])
            ],
        )

        return search_results, graph_context

    async def chat(
        self,
        query: str,
        top_k: Optional[int] = None,
        chat_id: Optional[str] = None,
        history: Optional[list[ChatMessage]] = None,
    ) -> ChatResponse:
        """
        Standard (non-streaming) Graph RAG chat
        Uses LangChain LCEL chain for generation

        Args:
            query: User query
            top_k: Number of results to retrieve
            chat_id: Session ID
            history: Prior conversation turns, oldest first

        Returns:
            ChatResponse
        """
        if not chat_id:
            chat_id = str(uuid.uuid4())

        logger.info("Received chat request: chat_id=%s, query=%s", chat_id, query[:50])

        # Retrieve context and compact long history in parallel
        search_results, graph_context, recent_history, summary = await self._prepare_chat_context(
            query, top_k, chat_id, history or []
        )

        # Build context string
        context_str = self._build_rag_context(graph_context)

        # LLM generation via LangChain LCEL chain
        llm_service = get_llm_service()
        messages = self._build_llm_messages(query, context_str, recent_history, summary)
        answer = await llm_service.chat(messages)

        # Save citation info
        citations = [
            {
                "chunk_id": r["chunk_id"],
                "score": r["score"],
                "content": r["content"],
                "source_file": r.get("file_id", ""),
            }
            for r in search_results
        ]
        self._chat_citations[chat_id] = citations

        return ChatResponse(
            chat_id=chat_id,
            query=query,
            answer=answer,
            citations=citations,
        )

    async def chat_stream(
        self,
        query: str,
        top_k: Optional[int] = None,
        chat_id: Optional[str] = None,
        history: Optional[list[ChatMessage]] = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Streaming (SSE) Graph RAG chat
        Uses LangChain streaming LLM for generation

        Args:
            query: User query
            top_k: Number of results to retrieve
            chat_id: Session ID
            history: Prior conversation turns, oldest first

        Yields:
            StreamChunk
        """
        if not chat_id:
            chat_id = str(uuid.uuid4())

        logger.info("Received streaming chat request: chat_id=%s, query=%s", chat_id, query[:50])

        # Retrieve context and compact long history in parallel
        search_results, graph_context, recent_history, summary = await self._prepare_chat_context(
            query, top_k, chat_id, history or []
        )

        # Save citation info
        citations = [
            {
                "chunk_id": r["chunk_id"],
                "score": r["score"],
                "content": r["content"],
                "source_file": r.get("file_id", ""),
            }
            for r in search_results
        ]
        self._chat_citations[chat_id] = citations

        # Build context string
        context_str = self._build_rag_context(graph_context)

        # Streaming generation via LangChain
        llm_service = get_llm_service()
        messages = self._build_llm_messages(query, context_str, recent_history, summary)
        async for delta in llm_service.chat_stream(messages):
            yield StreamChunk(chat_id=chat_id, delta=delta, finished=False)

        # Send end marker
        yield StreamChunk(chat_id=chat_id, delta="", finished=True)

    # ────────────────── Citation Query ──────────────────

    def get_citations(self, chat_id: str) -> Optional[CitationsResponse]:
        """
        Get citation info for a specific chat

        Args:
            chat_id: Session ID

        Returns:
            CitationsResponse or None
        """
        citations_data = self._chat_citations.get(chat_id)
        if citations_data is None:
            return None

        return CitationsResponse(
            chat_id=chat_id,
            citations=[
                CitationItem(
                    chunk_id=c["chunk_id"],
                    score=c["score"],
                    content=c["content"],
                    source_file=c.get("source_file"),
                )
                for c in citations_data
            ],
        )

    # ────────────────── PDF List ──────────────────

    async def list_pdfs(self) -> PDFListResponse:
        """
        Get info list of all uploaded PDFs

        Retrieves file metadata from Neo4j, and statistical counts from Milvus and Neo4j
        """
        neo4j_service = get_neo4j_service()
        pdf_records = await neo4j_service.list_pdfs()

        pdf_items = []
        for record in pdf_records:
            # For each file, count entity and relation counts in the graph
            file_id = record["file_id"]
            entities_count = 0
            relations_count = 0
            try:
                async with neo4j_conn.get_session() as session:
                    # Count entities associated with this file_id
                    result = await session.run(
                        """
                        MATCH (c:Chunk {file_id: $file_id})-[:CONTAINS]->(e:Entity)
                        RETURN count(DISTINCT e) AS entities
                        """,
                        file_id=file_id,
                    )
                    data = await result.data()
                    if data:
                        entities_count = data[0].get("entities", 0)

                    # Count relations associated with this file_id
                    result = await session.run(
                        """
                        MATCH (c:Chunk {file_id: $file_id})-[:CONTAINS]->(h:Entity)-[r:RELATES_TO]->(t:Entity)
                        RETURN count(DISTINCT r) AS relations
                        """,
                        file_id=file_id,
                    )
                    data = await result.data()
                    if data:
                        relations_count = data[0].get("relations", 0)
            except Exception as e:
                logger.warning("Failed to count graph data for file_id %s: %s", file_id, str(e))

            pdf_items.append(PDFListItem(
                file_id=file_id,
                filename=record.get("filename") or "",
                upload_time=record.get("upload_time") or "",
                total_chunks=record.get("total_chunks", 0),
                total_entities=entities_count,
                total_relations=relations_count,
            ))

        return PDFListResponse(pdfs=pdf_items, total=len(pdf_items))

    # ────────────────── Clear All Data ──────────────────

    async def clear_all(self) -> DeleteAllResponse:
        """
        Clear all data:
        1. Clear Milvus vector database
        2. Clear Neo4j knowledge graph
        """
        logger.info("Starting to clear all data...")

        # 1. Clear Milvus
        milvus_service = get_milvus_service()
        milvus_service.clear_all()

        # 2. Clear Neo4j
        neo4j_service = get_neo4j_service()
        await neo4j_service.clear_all()

        # 3. Clear in-memory chat citation and summary caches
        self._chat_citations.clear()
        self._chat_summaries.clear()

        logger.info("All data has been cleared")
        return DeleteAllResponse(message="All data cleared successfully")

    # ────────────────── System Statistics ──────────────────

    async def get_system_stats(self) -> SystemStats:
        """
        Get system statistics

        Returns:
            SystemStats
        """
        milvus_service = get_milvus_service()
        neo4j_service = get_neo4j_service()

        # Concurrently query each database's stats
        chunks_count, nodes_count, edges_count, pdfs_count = await asyncio.gather(
            asyncio.to_thread(milvus_service.get_total_count),
            neo4j_service.get_total_nodes(),
            neo4j_service.get_total_edges(),
            neo4j_service.get_total_pdfs(),
        )

        return SystemStats(
            total_chunks=chunks_count,
            total_nodes=nodes_count,
            total_edges=edges_count,
            total_pdfs=pdfs_count,
        )

# Global singleton
_graph_rag_service: Optional[GraphRAGService] = None


def get_graph_rag_service() -> GraphRAGService:
    """Get Graph RAG service singleton"""
    global _graph_rag_service
    if _graph_rag_service is None:
        _graph_rag_service = GraphRAGService()
    return _graph_rag_service