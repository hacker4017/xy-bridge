# -*- coding: utf-8 -*-
"""kb_mcp.retrieval —— 检索层。

职责：把「查询词」变成「排好序的命中列表」。可插拔打分器：keyword（BM25 倒排）、
vector（稠密向量余弦）、exact（精确子串），多打分器用加权 RRF 融合。

**为什么必须自己实现 BM25 而不直接用 SQLite FTS5**（实战教训）：
SQLite FTS5 的 trigram 分词器要求词长 ≥3 字符，中文「触媒」「模头」这类两字词
直接查会返回 0 命中——而内容表里明明有几百上千条。这是生产上真实踩过的坑。
本模块用**中文二元切分（bigram）**生成关键词，天然支持两字词，且无需第三方分词器。

**零第三方依赖**：向量打分器在 numpy 存在时启用，不存在则明确报「未启用」，
而不是让整个服务起不来。
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable, Iterable, Protocol


# ---------------------------------------------------------------- 分词
_CJK = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_WORD = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff\u3400-\u4dbf]+")
_STOP = {
    "的", "了", "和", "是", "在", "有", "与", "及", "对", "为", "以", "于", "中",
    "上", "下", "个", "这", "那", "并", "或", "等", "被", "把", "从", "到", "就",
    "the", "a", "an", "of", "and", "or", "to", "in", "is", "for", "on", "at",
}
# 中文走 bigram，单字停用词只在「两个字都是虚词」时才滤掉，避免误伤「触媒」等专业词
_STOP_ZH_CHARS = set("的了和是在有与及对为以于中上下个这那并或等被把从到就")
_STOP_EN = {w for w in _STOP if w.isascii()}


def tokenize(text: str) -> list[str]:
    """把文本切成检索词。

    - 英文/数字：按词切分并转小写
    - 中文：滑窗取二元（bigram）。「触媒」→ 触媒；「触媒分布」→ 触媒/触分/分布。
      bigram 让两字词可被直接命中，同时长词仍保留其特征二元组。
    - 英文数字与中文混排：分别处理，不互相切碎。
    """
    if not text:
        return []
    tokens: list[str] = []
    for m in _WORD.finditer(text):
        w = m.group(0)
        if _CJK.search(w):
            # 纯中文串：滑窗 bigram
            if len(w) == 1:
                if w not in _STOP_ZH_CHARS:
                    tokens.append(w)
            else:
                for i in range(len(w) - 1):
                    bg = w[i:i + 2]
                    if not (bg[0] in _STOP_ZH_CHARS and bg[1] in _STOP_ZH_CHARS):
                        tokens.append(bg)
        else:
            lw = w.lower()
            if len(lw) > 1 and lw not in _STOP_EN:
                tokens.append(lw)
    return tokens


# ---------------------------------------------------------------- 命中结构
@dataclass
class Hit:
    """一条命中。字段命名刻意通用，不绑定任何具体数据源。"""

    doc_id: str
    path: str
    title: str
    snippet: str = ""
    score: float = 0.0
    source_id: str = ""
    matched_by: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "doc_id": self.doc_id,
            "path": self.path,
            "title": self.title,
            "snippet": self.snippet,
            "score": round(self.score, 6),
            "source_id": self.source_id,
            "matched_by": self.matched_by,
            "meta": self.meta,
        }


class Scorer(Protocol):
    """打分器协议：实现 score() 即可被检索层调度。"""

    name: str

    def score(self, query: str, docs: Iterable[dict]) -> list[Hit]:
        ...


# ---------------------------------------------------------------- BM25 倒排
class KeywordScorer:
    """BM25 关键词打分器。

    对每篇文档建 TF-IDF 倒排。中文用 bigram 切分（见 tokenize），因此两字词可命中。
    IDF 用平滑版本：log(1 + (N - df + 0.5) / (df + 0.5))。
    """

    name = "keyword"

    def __init__(self, k1: float = 1.5, b: float = 0.75, snippet_len: int = 220) -> None:
        self.k1 = k1
        self.b = b
        self.snippet_len = snippet_len

    def score(self, query: str, docs: Iterable[dict]) -> list[Hit]:
        docs = list(docs)
        if not docs:
            return []
        q_tokens = tokenize(query)
        if not q_tokens:
            return []
        q_counts = Counter(q_tokens)
        # 文档长度用于 BM25 的长度归一
        doc_tokens: list[list[str]] = []
        df: Counter = Counter()
        for d in docs:
            toks = tokenize(d.get("text", ""))
            doc_tokens.append(toks)
            for t in set(toks):
                df[t] += 1
        N = len(docs)
        avgdl = (sum(len(t) for t in doc_tokens) / N) or 1.0

        hits: list[Hit] = []
        for i, d in enumerate(docs):
            toks = doc_tokens[i]
            if not toks:
                continue
            tf = Counter(toks)
            dl = len(toks)
            s = 0.0
            matched: list[str] = []
            for q, qf in q_counts.items():
                f = tf.get(q)
                if not f:
                    continue
                idf = math.log(1 + (N - df[q] + 0.5) / (df[q] + 0.5))
                denom = f + self.k1 * (1 - self.b + self.b * dl / avgdl)
                s += idf * (f * (self.k1 + 1) / denom) * (1.0 + math.log(qf))
                matched.append(q)
            if s > 0:
                h = Hit(
                    doc_id=d.get("doc_id", str(i)),
                    path=d.get("path", ""),
                    title=d.get("title", ""),
                    snippet=_snippet(d.get("text", ""), q_tokens, self.snippet_len),
                    score=s,
                    source_id=d.get("source_id", ""),
                    matched_by=[f"keyword:{m}" for m in matched[:8]],
                    meta={"matched_terms": sorted(set(matched))[:12]},
                )
                hits.append(h)
        hits.sort(key=lambda x: (-x.score, x.path))
        return hits


class ExactScorer:
    """精确子串打分器：查询词原样出现在文本中即命中。

    与 BM25 互补——BM25 认词，Exact 认整串。查文件名、编号、型号这类「一整串
    必须原样对上」的东西（"EQ-2024001"、"M-104-25"）时它更可靠。
    """

    name = "exact"

    def __init__(self, snippet_len: int = 220) -> None:
        self.snippet_len = snippet_len

    def score(self, query: str, docs: Iterable[dict]) -> list[Hit]:
        q = (query or "").strip()
        if not q:
            return []
        q_low = q.lower()
        hits: list[Hit] = []
        for i, d in enumerate(docs):
            text = d.get("text", "")
            if q_low in text.lower():
                hits.append(Hit(
                    doc_id=d.get("doc_id", str(i)),
                    path=d.get("path", ""),
                    title=d.get("title", ""),
                    snippet=_snippet(text, [q], self.snippet_len),
                    score=1.0 + text.lower().count(q_low) * 0.1,
                    source_id=d.get("source_id", ""),
                    matched_by=["exact"],
                    meta={"occurrences": text.lower().count(q_low)},
                ))
        hits.sort(key=lambda x: (-x.score, x.path))
        return hits


class VectorScorer:
    """稠密向量打分器（余弦相似度）。

    需要 numpy；且需要外部提供 embedding 函数（注入而非硬依赖，避免把模型
    下载绑死在 MCP 服务里）。**没有向量时必须明确报「未启用」**，不能静默降级
    ——否则调用方会以为跑的是向量检索，实际是关键词。
    """

    name = "vector"

    def __init__(self, embed: Callable[[str], list[float]] | None = None,
                 docs_embed: Callable[[Iterable[dict]], dict[str, list[float]]] | None = None,
                 snippet_len: int = 220) -> None:
        self._embed = embed
        self._docs_embed = docs_embed
        self.snippet_len = snippet_len
        self._cache: dict[str, dict[str, list[float]]] = {}

    @property
    def available(self) -> bool:
        try:
            import numpy  # noqa: F401
        except ImportError:
            return False
        return self._embed is not None and self._docs_embed is not None

    def score(self, query: str, docs: Iterable[dict]) -> list[Hit]:
        if not self.available:
            raise RuntimeError(
                "向量检索未启用：需要 numpy 与外部嵌入函数（embed / docs_embed）。"
                "配置里把 retrieval.scorers 的 vector 去掉即可只跑关键词。")
        import numpy as np
        docs = list(docs)
        if not docs:
            return []
        key = self._cache_key(docs)
        if key not in self._cache:
            self._cache[key] = self._docs_embed(docs)  # type: ignore[misc]
        vectors = self._cache[key]
        qv = np.asarray(self._embed(query), dtype="float32")  # type: ignore[misc]
        qn = qv / (np.linalg.norm(qv) + 1e-9)
        hits: list[Hit] = []
        for i, d in enumerate(docs):
            v = vectors.get(d.get("doc_id", str(i)))
            if v is None:
                continue
            dv = np.asarray(v, dtype="float32")
            dn = dv / (np.linalg.norm(dv) + 1e-9)
            cos = float(np.dot(qn, dn))
            if cos > 0:
                hits.append(Hit(
                    doc_id=d.get("doc_id", str(i)), path=d.get("path", ""),
                    title=d.get("title", ""), snippet=_snippet(d.get("text", ""), [], self.snippet_len),
                    score=cos, source_id=d.get("source_id", ""),
                    matched_by=["vector"], meta={"cosine": round(cos, 6)},
                ))
        hits.sort(key=lambda x: (-x.score, x.path))
        return hits

    @staticmethod
    def _cache_key(docs: list[dict]) -> str:
        """对全量文档的 doc_id 与 text 做指纹，避免超过 200 篇后缓存串文档。"""
        import hashlib
        h = hashlib.sha256()
        for d in docs:
            h.update(str(d.get("doc_id", "")).encode("utf-8"))
            h.update(b"\0")
            h.update(str(d.get("text", "")).encode("utf-8"))
            h.update(b"\1")
        return f"{len(docs)}:{h.hexdigest()[:16]}"


# ---------------------------------------------------------------- 融合
def rrf_fuse(rankings: list[list[Hit]], k: int = 60,
             weights: list[float] | None = None) -> list[Hit]:
    """加权 RRF（Reciprocal Rank Fusion）融合多路排序。

    公式：score(d) = Σ_i w_i / (k + rank_i(d))
    RRF 只看名次不看原始分，因此 BM25 的量纲问题不会污染向量分——这是它比
    「加权求和」更稳的地方，也是 minirag 等成熟项目采用它的原因。
    """
    if not rankings:
        return []
    weights = weights or [1.0] * len(rankings)
    fused: dict[str, Hit] = {}
    acc: dict[str, float] = defaultdict(float)
    by: dict[str, list[str]] = defaultdict(list)
    for w, ranking in zip(weights, rankings):
        for rank, h in enumerate(ranking, start=1):
            acc[h.doc_id] += w / (k + rank)
            by[h.doc_id].extend(h.matched_by)
    for did, s in acc.items():
        # 取该 doc 首个命中的对象作为载体，合并分数与命中方式
        for ranking in rankings:
            for h in ranking:
                if h.doc_id == did:
                    h.score = s
                    h.matched_by = sorted(set(by[did]))
                    fused[did] = h
                    break
            if did in fused:
                break
    out = sorted(fused.values(), key=lambda x: (-x.score, x.path))
    return out


def _snippet(text: str, terms: list[str], length: int = 220) -> str:
    """截取包含关键词的片段。找不到关键词时取开头。"""
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) <= length:
        return flat
    low = flat.lower()
    best = -1
    for t in terms:
        if not t:
            continue
        p = low.find(t.lower())
        if p >= 0 and (best < 0 or p < best):
            best = p
    if best < 0:
        return flat[:length] + "…"
    start = max(0, best - length // 3)
    end = min(len(flat), start + length)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return prefix + flat[start:end] + suffix
