"""轻量本地知识库 RAG 引擎（中英文混合 2-gram + BM25 相关性检索，零重型依赖，支持引用溯源）。"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from .storage import BotStorage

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


class KnowledgeRAG:
    """基于 SQLite 持久化分块与 BM25 的轻量知识库检索器。"""

    def __init__(self, storage: BotStorage) -> None:
        self.storage = storage

    def index_bookmark(self, bookmark_id: int, tag: str, content: str) -> int:
        title = f"收藏 #{bookmark_id} [{tag}]"
        chunks = chunk_text(content)
        return self.storage.upsert_knowledge_chunks("bookmark", str(bookmark_id), title, chunks)

    def remove_bookmark(self, bookmark_id: int) -> int:
        return self.storage.delete_knowledge_source("bookmark", str(bookmark_id))

    def index_document(self, file_name: str, content: str) -> int:
        title = f"文档 {file_name}"
        chunks = chunk_text(content)
        return self.storage.upsert_knowledge_chunks("document", file_name, title, chunks)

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
        """使用 BM25 对知识库分块打分，返回带引用来源的 Top-K 片段。"""
        q_tokens = tokenize_mixed(query)
        if not q_tokens:
            return []

        self.sync_unindexed_bookmarks()
        docs = self.storage.list_knowledge_chunks(limit=1200)
        if not docs:
            return []

        doc_tokens_list: list[list[str]] = []
        df: Counter[str] = Counter()
        for d in docs:
            toks = tokenize_mixed(f"{d['title']} {d['content']}")
            doc_tokens_list.append(toks)
            for unique_t in set(toks):
                df[unique_t] += 1

        n_docs = len(docs)
        avgdl = sum(len(t) for t in doc_tokens_list) / max(1, n_docs)
        k1, b = 1.5, 0.75
        q_unique = list(dict.fromkeys(q_tokens))

        scored: list[tuple[float, dict[str, Any]]] = []
        for doc, toks in zip(docs, doc_tokens_list):
            if not toks:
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
            if score > 0:
                citation = f"[{doc['title']} · 片段{doc['chunk_index']}]"
                scored.append(
                    (
                        score,
                        {
                            "citation": citation,
                            "score": round(score, 3),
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
