"""轻量本地知识库 RAG 引擎（中英文 2-gram BM25 + 阿里云百炼语义向量混合检索，自动无感降级）。"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any, Callable

from .storage import BotStorage

EmbedderFunc = Callable[[list[str]], list[list[float]]]

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+", flags=re.IGNORECASE)
_STOP_WORDS = {"的", "了", "是", "在", "和", "与", "我", "你", "他", "这", "那", "吗", "呢", "啊", "吧", "把", "被", "也", "都", "就"}


def tokenize_mixed(text: str) -> list[str]:
    """中英文混合分词：英文/数字保留完整词，中文拆分为 2-gram（兼顾单字）提升语义召回率。"""
    tokens: list[str] = []
    for seg in _TOKEN_RE.findall((text or "").lower()):
        if seg.isascii():
            if len(seg) >= 2:
                tokens.append(seg)
        else:
            chars = [ch for ch in seg if ch not in _STOP_WORDS]
            if len(chars) == 1:
                tokens.append(chars[0])
            else:
                for i in range(len(chars) - 1):
                    tokens.append(chars[i] + chars[i + 1])
                for ch in chars:
                    tokens.append(ch)
    return tokens


def chunk_text(text: str, *, chunk_size: int = 420, overlap: int = 60) -> list[str]:
    """按自然段落与滑动窗口切分文档，兼顾语义完整与召回粒度。"""
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paragraphs:
        if len(para) > chunk_size:
            if buf:
                chunks.append(buf.strip())
                buf = ""
            start = 0
            step = max(100, chunk_size - overlap)
            while start < len(para):
                piece = para[start : start + chunk_size].strip()
                if piece:
                    chunks.append(piece)
                start += step
            continue

        if not buf:
            buf = para
        elif len(buf) + 2 + len(para) <= chunk_size:
            buf = buf + "\n\n" + para
        else:
            chunks.append(buf.strip())
            tail = buf[-overlap:].strip() if overlap > 0 and len(buf) > overlap else ""
            buf = (tail + "\n" + para).strip() if tail else para

    if buf:
        chunks.append(buf.strip())
    return chunks


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    return (dot / denom) if denom > 1e-12 else 0.0


def _parse_embedding(raw: str) -> list[float] | None:
    if not raw:
        return None
    try:
        arr = json.loads(raw)
        if isinstance(arr, list) and arr:
            return [float(v) for v in arr]
    except Exception:
        return None
    return None


class KnowledgeRAG:
    """基于 SQLite 持久化分块 + BM25 + 语义向量混合打分的轻量知识库检索器。"""

    def __init__(self, storage: BotStorage, embedder: EmbedderFunc | None = None) -> None:
        self.storage = storage
        self._embedder = embedder

    def set_embedder(self, embedder: EmbedderFunc | None) -> None:
        self._embedder = embedder

    def _safe_embed(self, texts: list[str]) -> list[list[float]]:
        if self._embedder is None or not texts:
            return []
        try:
            vecs = self._embedder(texts)
            if isinstance(vecs, list) and len(vecs) == len(texts):
                return vecs
        except Exception:
            pass
        return []

    def index_bookmark(self, bookmark_id: int, tag: str, content: str) -> int:
        title = f"收藏 #{bookmark_id} [{tag}]"
        chunks = chunk_text(content)
        vecs = self._safe_embed([f"{title}\n{c}" for c in chunks])
        return self.storage.upsert_knowledge_chunks(
            "bookmark", str(bookmark_id), title, chunks, embeddings=vecs or None
        )

    def remove_bookmark(self, bookmark_id: int) -> int:
        return self.storage.delete_knowledge_source("bookmark", str(bookmark_id))

    def index_document(self, file_name: str, content: str) -> int:
        title = f"文档 {file_name}"
        chunks = chunk_text(content)
        # 长文档前 30 个分块自动向量化（兼顾速度与覆盖），其余保留 BM25 索引
        vecs = self._safe_embed([f"{title}\n{c}" for c in chunks[:30]])
        padded: list[list[float]] | None = None
        if vecs:
            padded = list(vecs) + [[] for _ in range(max(0, len(chunks) - len(vecs)))]
        return self.storage.upsert_knowledge_chunks(
            "document", file_name, title, chunks, embeddings=padded
        )

    def sync_unindexed_bookmarks(self) -> int:
        """兼容历史数据：把尚未进入分块表的收藏记录补建索引。"""
        existing = {
            row["source_id"]
            for row in self.storage.list_knowledge_chunks(limit=1500)
            if row["source_type"] == "bookmark"
        }
        added = 0
        for bm in self.storage.search_bookmarks(limit=200):
            sid = str(bm["id"])
            if sid not in existing:
                added += self.index_bookmark(int(bm["id"]), str(bm["tag"]), str(bm["content"]))
        return added

    def search(self, query: str, *, top_k: int = 5) -> list[dict[str, Any]]:
        """混合检索（有向量时 0.65 语义余弦 + 0.35 BM25，无向量时无感回退纯 BM25）。"""
        q_tokens = tokenize_mixed(query)
        if not q_tokens:
            return []

        self.sync_unindexed_bookmarks()
        docs = self.storage.list_knowledge_chunks(limit=1200)
        if not docs:
            return []

        doc_tokens_list: list[list[str]] = []
        df: Counter[str] = Counter()
        parsed_vecs: list[list[float] | None] = []
        has_any_vec = False

        for d in docs:
            toks = tokenize_mixed(f"{d['title']} {d['content']}")
            doc_tokens_list.append(toks)
            for unique_t in set(toks):
                df[unique_t] += 1
            vec = _parse_embedding(str(d.get("embedding") or ""))
            parsed_vecs.append(vec)
            if vec is not None:
                has_any_vec = True

        query_vec: list[float] | None = None
        if has_any_vec and self._embedder is not None:
            q_vecs = self._safe_embed([query])
            if q_vecs:
                query_vec = q_vecs[0]

        n_docs = len(docs)
        avgdl = sum(len(t) for t in doc_tokens_list) / max(1, n_docs)
        k1, b = 1.5, 0.75
        q_unique = list(dict.fromkeys(q_tokens))

        bm25_scores: list[float] = []
        for toks in doc_tokens_list:
            if not toks:
                bm25_scores.append(0.0)
                continue
            tf = Counter(toks)
            dl = len(toks)
            score = 0.0
            for qt in q_unique:
                freq = tf.get(qt, 0)
                if freq <= 0:
                    continue
                idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
                denom = freq + k1 * (1.0 - b + b * dl / max(1.0, avgdl))
                score += idf * (freq * (k1 + 1.0)) / denom
            bm25_scores.append(score)

        max_bm25 = max(bm25_scores) if bm25_scores else 0.0
        scored: list[tuple[float, dict[str, Any]]] = []
        for doc, b_score, d_vec in zip(docs, bm25_scores, parsed_vecs):
            cos_sim = _cosine_similarity(query_vec, d_vec) if (query_vec and d_vec) else 0.0
            if query_vec is not None and d_vec is not None:
                norm_bm25 = (b_score / max_bm25) if max_bm25 > 1e-9 else 0.0
                final_score = 0.65 * max(0.0, cos_sim) + 0.35 * norm_bm25
                mode = "hybrid"
            else:
                final_score = b_score
                mode = "bm25"

            if final_score > 0:
                citation = f"[{doc['title']} · 片段{doc['chunk_index']}]"
                scored.append(
                    (
                        final_score,
                        {
                            "citation": citation,
                            "score": round(final_score, 3),
                            "mode": mode,
                            "bm25_score": round(b_score, 3),
                            "vector_score": round(cos_sim, 3),
                            "source_type": doc["source_type"],
                            "source_id": doc["source_id"],
                            "title": doc["title"],
                            "content": doc["content"],
                            "created_at": doc["created_at"],
                        },
                    )
                )

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[: max(1, top_k)]]

    def auto_retrieve(self, query: str, *, top_k: int = 3) -> list[dict[str, Any]]:
        """供日常对话 Auto-RAG 静默预检索使用：带严格置信度阈值，过滤无关噪音。"""
        clean = (query or "").strip()
        if len(clean) < 6:
            return []
        stats = self.storage.get_knowledge_stats()
        if stats.get("chunks", 0) == 0:
            return []
        candidates = self.search(clean, top_k=top_k)
        filtered: list[dict[str, Any]] = []
        for hit in candidates:
            mode = hit.get("mode", "bm25")
            if mode == "hybrid":
                if float(hit.get("vector_score", 0.0)) >= 0.48 or float(hit.get("score", 0.0)) >= 0.55:
                    filtered.append(hit)
            else:
                if float(hit.get("bm25_score", 0.0)) >= 2.2:
                    filtered.append(hit)
        return filtered
