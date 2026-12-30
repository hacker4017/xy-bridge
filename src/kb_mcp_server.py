# -*- coding: utf-8 -*-
"""kb_mcp_server —— MCP 服务器主程序（协议层 + 工具层 + 入口）。

一次实现，三种接入方式：
    stdio（默认，MCP 客户端用）｜ http（本机端口，供 DSH/DB 等直连）｜ cli（命令行，供任何能跑命令的 Agent）

MCP 协议要点（本项目实测确认）：
- 传输是**换行分隔的 JSON-RPC 2.0**（不是 Content-Length 分帧）。
- 握手三步：客户端发 `initialize` → 服务回 serverInfo/capabilities → 客户端发
  `notifications/initialized` → 之后才 tools/list、tools/call。
- `initialize` 里要回 `protocolVersion`；客户端可能带三个版本号
  （2024-11-05 / 2025-03-26 / 2025-06-18），**回客户端给的那个**即可。
- `tools/list` 返回的每个工具要有 name / description / inputSchema（JSON Schema）。
- `tools/call` 的结果放 `content: [{type:"text", text:"..."}]`。

**只读优先**：默认所有工具都是只读的。写操作必须显式开 `security.read_only: false`
且单独实现，走「生成草稿 → 人确认 → 落盘」的流程，不允许工具直接改知识库。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# 允许以脚本方式直接运行（python src/kb_mcp_server.py）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from src.kb_mcp_config import (  # type: ignore
        ConfigError, ServerConfig, default_config_path, load_config,
    )
    from src.kb_mcp_governance import Governance  # type: ignore
    from src.kb_mcp_retrieval import (  # type: ignore
        ExactScorer, Hit, KeywordScorer, VectorScorer, rrf_fuse,
    )
    from src.kb_mcp_sources import build_adapter  # type: ignore
else:
    from .kb_mcp_config import (
        ConfigError, ServerConfig, default_config_path, load_config,
    )
    from .kb_mcp_governance import Governance
    from .kb_mcp_retrieval import (
        ExactScorer, Hit, KeywordScorer, VectorScorer, rrf_fuse,
    )
    from .kb_mcp_sources import build_adapter

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]


def _force_utf8() -> None:
    """中文 Windows 下强制 UTF-8 输出，避免 GBK 管道输出中文握手信息时报错。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def make_audit(cfg_path: Path, client: str):
    """生成访问审计回调：只记时间、调用方、动作、结果与耗时，绝不记查询词或正文。

    日志写到配置所在项目根的 logs/xy-bridge-access.log（JSONL 追加）。
    """
    if not client:
        return None
    parent = cfg_path.parent
    root = parent.parent if parent.name.lower() == "config" else parent
    log_path = root / "logs" / "xy-bridge-access.log"

    def audit(channel: str, action: str, ok: bool, elapsed_ms: float) -> None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "client": client, "channel": channel, "action": action,
                "ok": bool(ok), "ms": round(elapsed_ms, 1),
            }
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            print(f"[xy-bridge] 审计日志写入失败：{e}", file=sys.stderr)

    return audit


# ================================================================ 知识库
class KnowledgeBase:
    """把数据源 + 检索层组装成一个可查询的知识库。

    文档在**首次查询时惰性加载**并缓存——MCP 客户端常常连上只调一次
    capabilities，不该为此付出建索引的时间。
    """

    def __init__(self, cfg: ServerConfig) -> None:
        self.cfg = cfg
        self._docs: list[dict] | None = None
        self._by_id: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._load_errors: list[str] = []
        # 治理层（可选）：台账 / 别名表 / 密级上限；未配置时为 None，行为与旧版一致
        self._gov: Governance | None = Governance(cfg.governance) if cfg.governance.enabled else None
        snip = cfg.retrieval.snippet_len
        self._scorers = {
            "keyword": KeywordScorer(snippet_len=snip),
            "exact": ExactScorer(snippet_len=snip),
        }
        self._vector = VectorScorer(snippet_len=snip)
        self._built_at: float = 0.0
        self.audit = None  # 由 main 按 --client 注入；不含查询内容与正文

    # ---------- 文档装载 ----------
    def docs(self, refresh: bool = False) -> list[dict]:
        with self._lock:
            if self._docs is not None and not refresh:
                return self._docs
            docs: list[dict] = []
            errors: list[str] = []
            for sc in self.cfg.sources:
                try:
                    adapter = build_adapter(sc, security=self.cfg.security)
                    docs.extend(adapter.load())
                except Exception as e:
                    errors.append(f"数据源 {sc.id}({sc.type}) 加载失败：{type(e).__name__}: {e}")
            self._docs = docs
            self._by_id = {str(d.get("doc_id", "")): d for d in docs}
            self._load_errors = errors
            self._built_at = time.time()
            return docs

    @property
    def load_errors(self) -> list[str]:
        return list(self._load_errors)

    # ---------- 治理：状态提示 / 密级过滤 / 别名扩展 ----------
    def gov_check(self, doc: dict) -> tuple[bool, str]:
        """按密级上限判断该文档能否返回。未配置治理时一律放行。"""
        if self._gov is None:
            return True, ""
        ok, _, reason = self._gov.check(str(doc.get("path", "")))
        return ok, reason

    def gov_annotate(self, doc: dict) -> dict:
        if self._gov is None:
            return {}
        return self._gov.annotate(str(doc.get("path", "")))

    def gov_expand(self, query: str) -> tuple[str, dict | None]:
        if self._gov is None:
            return query, None
        return self._gov.expand(query)

    def doc_by_id(self, doc_id: str) -> dict | None:
        self.docs()
        return self._by_id.get(doc_id)

    # ---------- 检索 ----------
    def search(self, query: str, source_id: str | None = None, top_k: int | None = None,
               use_vector: bool = False) -> list[Hit]:
        rc = self.cfg.retrieval
        docs = self.docs()
        if source_id:
            docs = [d for d in docs if d.get("source_id") == source_id]
        if not docs:
            return []
        k = top_k or rc.top_k

        wanted = list(rc.scorers)
        if use_vector and "vector" not in wanted:
            wanted.append("vector")
        if "vector" in wanted and not self._vector.available:
            raise RuntimeError(
                "向量检索未启用：需要 numpy 与外部注入的 embed / docs_embed 函数；"
                "请把 retrieval.scorers 里的 vector 去掉，或不要传 use_vector=true。")

        rankings: list[list[Hit]] = []
        weights: list[float] = []
        for name in wanted:
            if name == "vector":
                w = rc.vector_weight
            elif name == "keyword":
                w = rc.keyword_weight
            else:
                w = rc.exact_weight
            if w <= 0:
                continue
            try:
                if name == "vector":
                    r = self._vector.score(query, docs)
                elif name == "keyword":
                    r = self._scorers["keyword"].score(query, docs)
                else:
                    r = self._scorers["exact"].score(query, docs)
            except Exception as e:
                self._load_errors.append(f"打分器 {name} 失败：{e}")
                continue
            rankings.append(r[:rc.max_candidates])
            weights.append(w)

        if not rankings:
            return []
        if len(rankings) == 1:
            fused = rankings[0]
        elif rc.use_rrf:
            fused = rrf_fuse(rankings, k=rc.rrf_k, weights=weights)
        else:
            fused = []
            seen = {}
            for w, r in zip(weights, rankings):
                for h in r:
                    h.score *= w
                    if h.doc_id not in seen or h.score > seen[h.doc_id].score:
                        seen[h.doc_id] = h
            fused = sorted(seen.values(), key=lambda x: -x.score)

        if rc.min_score > 0:
            fused = [h for h in fused if h.score >= rc.min_score]
        # 密级上限：超限或未登记（宁严勿漏）的命中先滤掉，再截断条数
        if self._gov is not None and self.cfg.governance.security_max:
            fused = [h for h in fused
                     if self.gov_check(self._by_id.get(h.doc_id, {"path": h.path}))[0]]
        return fused[:k]

    def stats(self) -> dict:
        docs = self.docs()
        by_source: dict[str, int] = {}
        by_ext: dict[str, int] = {}
        total_bytes = 0
        for d in docs:
            sid = d.get("source_id", "")
            by_source[sid] = by_source.get(sid, 0) + 1
            ext = str(d.get("meta", {}).get("ext", "")) or "(无扩展名)"
            by_ext[ext] = by_ext.get(ext, 0) + 1
            total_bytes += int(d.get("meta", {}).get("size", 0) or 0)
        stats = {
            "文档总数": len(docs),
            "总字节": total_bytes,
            "按数据源": by_source,
            "按类型": by_ext,
            "打分器": list(self.cfg.retrieval.scorers),
            "向量检索可用": self._vector.available,
            "向量检索说明": ("已启用" if self._vector.available else
                         "未启用（需外部注入 embed / docs_embed，当前发布版仅预留扩展位）"),
            "装载错误": self.load_errors,
            "数据源": [
                {"id": s.id, "type": s.type, "path": str(s.path or ""),
                 "description": s.description, "priority": s.priority}
                for s in self.cfg.sources
            ],
        }
        if self._gov is not None:
            g = self._gov.summary()
            matched = sum(1 for d in docs if self._gov.check(str(d.get("path", "")))[1] is not None)
            g["文档已登记台账"] = f"{matched}/{len(docs)}"
            stats["治理"] = g
        return stats


# ================================================================ 工具层
def build_tools(kb: KnowledgeBase, cfg: ServerConfig) -> list[dict]:
    """工具定义。每个工具有 name / description / inputSchema。"""
    return [
        {
            "name": "kb_search",
            "description": (
                "在配置的知识库中检索。按关键词打分（BM25）与精确子串两种方式检索并融合排序。"
                "中文两字词可直接命中（内部按二元切分）。可按数据源过滤。"
                "配置了检索关键词别名表时，查询命中别名会把同组标准词/同义词补进检索，"
                "并在返回的「别名扩展」里写明命中的别名编号与补充词。"
                "每条结果附「治理信息」：密级、状态（现行/作废/待确认）、复核日期及提示"
                "（待确认＝未复核；作废＝不作依据；复核超期＝超过复核期限）。"
                "配置了密级上限时，超过上限或未登记密级的资料不返回。"
                "返回：命中列表，含文件路径、标题、片段、分数、命中方式与治理信息。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索词，保留项目名、编号等关键限定词"},
                    "source_id": {"type": "string", "description": "只查某个数据源；不填查全部"},
                    "top_k": {"type": "integer", "description": "返回条数，默认取配置值"},
                    "use_vector": {"type": "boolean", "description": "是否加入向量检索（需已启用）"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "kb_get_doc",
            "description": (
                "按 doc_id 取一篇文档的完整正文。kb_search 返回的 doc_id 可直接传回。"
                "返回里附「治理信息」（密级、状态、复核日期、提示）；"
                "若该资料密级超过配置的密级上限或未登记密级（按宁严勿漏策略），"
                "返回 DENIED_SECURITY 错误，不返回正文。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string", "description": "文档唯一标识"},
                },
                "required": ["doc_id"],
            },
        },
        {
            "name": "kb_list_sources",
            "description": "列出已配置的数据源（id、类型、路径、描述、优先级）。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "kb_stats",
            "description": "返回知识库概况：文档总数、总字节、按数据源与类型的分布、启用的打分器、装载错误；配置了治理时附「治理」概况（台账行数、别名条数、密级上限、已登记篇数）。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "kb_reload",
            "description": "重新装载知识库（数据源内容变动后调用）。返回重载前后的文档数。",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]


def call_tool(kb: KnowledgeBase, name: str, args: dict) -> Any:
    """执行一个工具。返回可直接 JSON 序列化的结果。"""
    args = args or {}
    if name == "kb_search":
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "query 不能为空"}}
        expanded, alias_info = kb.gov_expand(query)
        hits = kb.search(
            expanded,
            source_id=str(args.get("source_id")) if args.get("source_id") else None,
            top_k=int(args["top_k"]) if args.get("top_k") else None,
            use_vector=bool(args.get("use_vector")),
        )
        results = []
        for h in hits:
            item = h.to_dict()
            doc = kb.doc_by_id(h.doc_id) or {"path": h.path}
            info = kb.gov_annotate(doc)
            if info:
                item["治理信息"] = info
            results.append(item)
        payload: dict[str, Any] = {
            "ok": True,
            "query": query,
            "命中数": len(results),
            "结果": results,
        }
        if expanded != query:
            payload["检索词"] = expanded
        if alias_info is not None:
            payload["别名扩展"] = alias_info
        if kb._gov is not None and kb.cfg.governance.security_max:
            payload["密级上限"] = kb.cfg.governance.security_max
        return payload

    if name == "kb_get_doc":
        did = str(args.get("doc_id") or "")
        d = kb.doc_by_id(did)
        if d is None:
            return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"无此 doc_id：{did}"}}
        allowed, reason = kb.gov_check(d)
        if not allowed:
            return {"ok": False, "error": {
                "code": "DENIED_SECURITY",
                "message": f"该资料不返回：{reason}"}}
        out: dict[str, Any] = {"ok": True, "doc": d}
        info = kb.gov_annotate(d)
        if info:
            out["治理信息"] = info
        return out

    if name == "kb_list_sources":
        return {"ok": True, "数据源": kb.stats()["数据源"]}

    if name == "kb_stats":
        return {"ok": True, **kb.stats()}

    if name == "kb_reload":
        before = len(kb.docs())
        after = len(kb.docs(refresh=True))
        return {"ok": True, "重载前文档数": before, "重载后文档数": after,
                "装载错误": kb.load_errors}

    return {"ok": False, "error": {"code": "UNKNOWN_ACTION", "message": f"未知工具：{name}"}}


# ================================================================ MCP 协议层
class MCPProtocol:
    """MCP 协议处理：initialize / tools/list / tools/call / notifications。"""

    def __init__(self, kb: KnowledgeBase, cfg: ServerConfig) -> None:
        self.kb = kb
        self.cfg = cfg
        self.tools = build_tools(kb, cfg)
        self.initialized = False
        self.client_info: dict = {}

    def handle(self, msg: dict) -> dict | None:
        """处理一条请求，返回响应（None 表示这是通知，不需响应）。"""
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            ver = req_ver if req_ver in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            self.client_info = params.get("clientInfo") or {}
            self.initialized = True
            result = {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.cfg.name, "version": self.cfg.version},
            }
            if self.cfg.instructions:
                result["instructions"] = self.cfg.instructions
            return self._ok(mid, result)

        if method in ("notifications/initialized", "initialized"):
            self.initialized = True
            return None

        if method == "ping":
            return self._ok(mid, {})

        if method in ("tools/list", "tools/call") and not self.initialized:
            return self._err(mid, -32002, "尚未完成 initialize 握手")

        if method == "tools/list":
            return self._ok(mid, {"tools": self.tools})

        if method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments") or {}
            t0 = time.perf_counter()
            try:
                payload = call_tool(self.kb, tname, targs)
            except Exception as e:
                payload = {"ok": False, "error": {"code": "EXEC_ERROR",
                                                 "message": f"{type(e).__name__}: {e}"}}
            if self.kb.audit:
                self.kb.audit("stdio", str(tname or ""), bool(payload.get("ok", True)),
                              (time.perf_counter() - t0) * 1000)
            text = json.dumps(payload, ensure_ascii=False, indent=1)
            is_err = not payload.get("ok", True)
            return self._ok(mid, {
                "content": [{"type": "text", "text": text}],
                "isError": is_err,
            })

        if mid is None:
            return None
        return self._err(mid, -32601, f"未实现的方法：{method}")

    @staticmethod
    def _ok(mid: Any, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _err(mid: Any, code: int, msg: str) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": msg}}


def serve_stdio(proto: MCPProtocol, verbose: bool = False) -> int:
    """stdio 传输：读 stdin 的每行 JSON，写 stdout 的每行 JSON。"""
    out = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as e:
            out.write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": f"Parse error: {e}"}}) + "\n")
            out.flush()
            continue
        resp = proto.handle(msg)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()
        if verbose:
            print(f"[xy-bridge] <- {raw[:160]}", file=sys.stderr)
    return 0


# ================================================================ HTTP 传输
def make_http_handler(kb: KnowledgeBase, cfg: ServerConfig, token: str | None):
    """本机 HTTP 传输。口令可选——有口令时必须带。

    仅绑定 127.0.0.1，外网访问不到。
    """

    class Handler(BaseHTTPRequestHandler):
        server_version = "xy-bridge/" + cfg.version

        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *a) -> None:
            sys.stderr.write("[xy-bridge-http] " + (fmt % a) + "\n")

        def do_GET(self) -> None:
            from urllib.parse import urlparse, parse_qs
            u = urlparse(self.path)
            if u.path == "/health":
                self._send(200, {"ok": True, "server": cfg.name, "version": cfg.version,
                                 "docs": len(kb.docs()), "token_required": bool(token)})
                return
            if u.path not in ("/", "/api"):
                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND"}})
                return
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if "token" in q:
                self._send(403, {"ok": False, "error": {
                    "code": "DENIED_TOKEN",
                    "message": "口令不得放在网址里，请改用 X-KB-Token 请求头或 POST 正文"}})
                return
            self._serve_query(q, allow_query_token=False)

        def do_POST(self) -> None:
            from urllib.parse import urlparse
            u = urlparse(self.path)
            if u.path not in ("/", "/api"):
                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND"}})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception as e:
                self._send(400, {"ok": False, "error": {"code": "BAD_JSON", "message": str(e)}})
                return
            if not isinstance(body, dict):
                self._send(400, {"ok": False, "error": {
                    "code": "BAD_JSON", "message": "请求正文必须是 JSON 对象"}})
                return
            q = dict(body)
            args = q.pop("args", None) or {}
            action = q.pop("action", None) or q.pop("tool", None)
            q.pop("client", None)
            q.pop("token", None)
            self._serve_query({"action": action, "args": args,
                               "token": body.get("token") or self.headers.get("X-KB-Token") or ""},
                              allow_query_token=True)

        def _serve_query(self, q: dict, allow_query_token: bool = True) -> None:
            if token:
                supplied = (q.get("token") if allow_query_token else "") or self.headers.get("X-KB-Token") or ""
                if not hmac.compare_digest(
                        hashlib.sha256(str(supplied).encode("utf-8")).digest(),
                        hashlib.sha256(str(token).encode("utf-8")).digest()):
                    self._send(403, {"ok": False, "error": {
                        "code": "DENIED_TOKEN", "message": "缺少或无效的口令"}})
                    return
            action = q.get("action") or q.get("tool")
            if not action:
                self._send(400, {"ok": False, "error": {"code": "BAD_REQUEST",
                                                       "message": "缺 action 参数"}})
                return
            args = q.get("args")
            if not isinstance(args, dict):
                args = {k: v for k, v in q.items() if k not in ("action", "tool")}
            t0 = time.perf_counter()
            try:
                payload = call_tool(kb, action, args)
            except Exception as e:
                payload = {"ok": False, "error": {"code": "EXEC_ERROR",
                                                 "message": f"{type(e).__name__}: {e}"}}
            if kb.audit:
                kb.audit("http", str(action), bool(payload.get("ok", True)),
                         (time.perf_counter() - t0) * 1000)
            self._send(200 if payload.get("ok", True) else 400, payload)

    return Handler


def serve_http(kb: KnowledgeBase, cfg: ServerConfig, host: str, port: int,
               token: str | None) -> int:
    Handler = make_http_handler(kb, cfg, token)
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        print(f"[xy-bridge] 端口 {port} 启动失败：{e}。请换一个 --port，或关掉占用该端口的程序。",
              file=sys.stderr)
        return 2
    local = host in ("127.0.0.1", "localhost", "::1")
    scope = "仅本机可访问" if local else f"警告：已绑定到非本机地址 {host}，请自行确认网络边界"
    print(f"[xy-bridge] HTTP 已启动 http://{host}:{port}/api"
          f"（{scope}，口令：{'启用' if token else '未启用'}）", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


# ================================================================ CLI
def serve_cli(kb: KnowledgeBase, cfg: ServerConfig, args) -> int:
    """命令行模式：--action kb_search --query "xxx"。输出 JSON 到 stdout。

    供任何能执行命令的 Agent 使用（DSH、WB 均可）。
    参数由主解析器统一解析（--action/--query/--source-id/--top-k/--doc-id/--use-vector），
    此处不再二次解析，避免两处参数定义漂移。
    """
    targs: dict = {}
    if args.action == "kb_search":
        targs = {"query": args.query}
        if args.source_id:
            targs["source_id"] = args.source_id
        if args.top_k:
            targs["top_k"] = args.top_k
        if args.use_vector:
            targs["use_vector"] = True
    elif args.action == "kb_get_doc":
        targs = {"doc_id": args.doc_id}
    else:
        targs = {}

    t0 = time.perf_counter()
    try:
        payload = call_tool(kb, args.action, targs)
    except Exception as e:
        payload = {"ok": False, "error": {"code": "EXEC_ERROR",
                                         "message": f"{type(e).__name__}: {e}"}}
    if kb.audit:
        kb.audit("cli", str(args.action), bool(payload.get("ok", True)),
                 (time.perf_counter() - t0) * 1000)
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0 if payload.get("ok", True) else 1


# ================================================================ 入口
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="xy-bridge-server",
        description="通用知识库 MCP 服务器：一次实现，stdio / http / cli 三种接入。")
    ap.add_argument("--config", default="", help="配置文件路径（YAML/JSON）")
    ap.add_argument("--mode", default="stdio",
                    choices=["stdio", "http", "cli"], help="运行模式，默认 stdio")
    ap.add_argument("--host", default="127.0.0.1", help="http 模式监听地址")
    ap.add_argument("--port", type=int, default=18770, help="http 模式端口")
    ap.add_argument("--token", default="", help="http 模式访问口令（留空则不校验）")
    ap.add_argument("--client", default="", help="标识调用方，写入日志，便于审计")
    ap.add_argument("--self-test", action="store_true", help="跑内置自检后退出")
    ap.add_argument("--verbose", action="store_true", help="打印协议交互到 stderr")
    # CLI 模式专用（--mode cli）
    ap.add_argument("--action", default="kb_stats", help="cli 模式：工具名，默认 kb_stats")
    ap.add_argument("--query", default="", help="cli 模式：检索词")
    ap.add_argument("--source-id", default="", help="cli 模式：只查某个数据源")
    ap.add_argument("--top-k", type=int, default=0, help="cli 模式：返回条数")
    ap.add_argument("--doc-id", default="", help="cli 模式：kb_get_doc 的文档 ID")
    ap.add_argument("--use-vector", action="store_true", help="cli 模式：加入向量检索")
    return ap


def self_test(kb: KnowledgeBase) -> int:
    """内置自检：把每个工具跑一遍，确认服务可用。"""
    checks: list[tuple[str, bool, str]] = []

    def chk(name: str, cond: bool, detail: str = "") -> None:
        checks.append((name, cond, detail))

    try:
        docs = kb.docs()
        chk("数据源装载", len(docs) > 0, f"{len(docs)} 篇"
            + ("；错误：" + "; ".join(kb.load_errors) if kb.load_errors else ""))
    except Exception as e:
        chk("数据源装载", False, f"{type(e).__name__}: {e}")
        docs = []

    r = call_tool(kb, "kb_stats", {})
    chk("kb_stats", r.get("ok") is True, str(r.get("文档总数", "?")))

    r = call_tool(kb, "kb_list_sources", {})
    chk("kb_list_sources", r.get("ok") is True and len(r.get("数据源", [])) > 0)

    # 参与抽样/取全文的文档：跳过被密级上限拦下的（否则示例里被拦的那篇会让抽样误报）
    allowed_docs = [d for d in docs if kb.gov_check(d)[0]] or docs

    if docs:
        q = allowed_docs[0].get("title") or "测试"
        try:
            r = call_tool(kb, "kb_search", {"query": q, "top_k": 3})
            chk("kb_search 命中", r.get("ok") is True, f"命中 {r.get('命中数', '?')} 条")
        except Exception as e:
            chk("kb_search 命中", False, f"{type(e).__name__}: {e}")

        # 两字中文词专项检查（本项目实战重点）：在前若干篇里找中文样本，避免首篇无中文误报
        cands: list[str] = []
        for doc in allowed_docs[:20]:
            for field in ("title", "text"):
                m = re.search(r"[\u4e00-\u9fff]{2}", str(doc.get(field, "")))
                if m and m.group(0) not in cands:
                    cands.append(m.group(0))
            if len(cands) >= 3:
                break
        word = ""
        hit = 0
        err_msg = ""
        for w in cands:
            try:
                rr = call_tool(kb, "kb_search", {"query": w, "top_k": 3})
            except Exception as e:
                err_msg = f"{type(e).__name__}: {e}"
                break
            if rr.get("命中数", 0) > 0:
                word, hit = w, rr.get("命中数", 0)
                break
        if word:
            chk("两字中文词可命中", True, f"「{word}」命中 {hit} 条")
        elif err_msg:
            chk("两字中文词可命中", False, err_msg)
        elif cands:
            chk("两字中文词可命中", False, "候选两字词均未命中")
        else:
            chk("两字中文词可命中", True, "库内无中文内容，跳过两字词检查")

        r = call_tool(kb, "kb_get_doc", {"doc_id": allowed_docs[0]["doc_id"]})
        chk("kb_get_doc", r.get("ok") is True)

    r = call_tool(kb, "kb_unknown", {})
    chk("未知工具被拒", r.get("ok") is False and r.get("error", {}).get("code") == "UNKNOWN_ACTION")

    # 安全围栏：本地数据源必须在 security.roots 之内
    if __package__ in (None, ""):
        from src.kb_mcp_config import _is_within as _within  # type: ignore
    else:
        from .kb_mcp_config import _is_within as _within
    local_srcs = [s for s in kb.cfg.sources if s.type != "http" and s.path]
    bounded = all(any(_within(s.path, r) for r in kb.cfg.security.roots) for s in local_srcs)
    chk("安全围栏 roots", bounded and bool(kb.cfg.security.roots),
        f"{len(kb.cfg.security.roots)} 个允许目录，{len(local_srcs)} 个本地数据源")

    # 向量检索状态如实报告：配置要 vector 却不可用则 FAIL
    wants_vector = "vector" in kb.cfg.retrieval.scorers
    chk("向量检索状态", (kb._vector.available if wants_vector else True),
        "已启用" if kb._vector.available else "未启用（预留扩展位，配置未启用）")

    # 治理①：台账状态提示（未配置台账则跳过）
    gov = kb._gov
    if gov is None or gov.ledger is None:
        chk("台账状态提示", True, "未配置台账，跳过")
    else:
        matched = sum(1 for d in docs if gov.ledger.lookup(str(d.get("path", ""))) is not None)
        ok = gov.ledger.row_count > 0 and matched > 0
        detail = f"台账 {gov.ledger.row_count} 行 / 已登记 {matched} 篇"
        if ok and allowed_docs:
            rr = call_tool(kb, "kb_search", {"query": str(allowed_docs[0].get("title") or "测试"), "top_k": 3})
            res = rr.get("结果", [])
            ok = bool(res) and all(
                isinstance(x.get("治理信息"), dict) and "状态" in x["治理信息"] for x in res)
            if res:
                gi = res[0]["治理信息"]
                detail += f"；首条 状态={gi.get('状态') or '?'} 提示={'；'.join(gi.get('提示') or []) or '无'}"
        chk("台账状态提示", ok, detail)

    # 治理②：别名扩展（未配置别名表则跳过）
    if gov is None or gov.aliases is None:
        chk("别名扩展", True, "未配置别名表，跳过")
    elif not gov.aliases.rows:
        chk("别名扩展", False, "别名表 0 条")
    else:
        row = next((r for r in gov.aliases.rows if len(r.terms) >= 2), None)
        if row is None:
            chk("别名扩展", True, "别名表只有标准词、没有同组别名，跳过")
        else:
            q = row.standard
            rr = call_tool(kb, "kb_search", {"query": q, "top_k": 3})
            exp = rr.get("别名扩展") or {}
            ok = rr.get("ok") is True and bool(exp.get("补充词"))
            chk("别名扩展", ok,
                f"「{q}」→ 补充 {exp.get('补充词')}；命中 {rr.get('命中数', 0)} 条")

    # 治理③：密级上限过滤（未配置上限则跳过）
    if gov is None or not kb.cfg.governance.security_max:
        chk("密级上限过滤", True, "未配置密级上限，跳过")
    else:
        lvl = kb.cfg.governance.security_max
        blocked = [d for d in docs if not kb.gov_check(d)[0]]
        allowed_levels = tuple(getattr(gov.ledger, "allowed_levels", ()) or ())
        if blocked:
            b = blocked[0]
            rr = call_tool(kb, "kb_get_doc", {"doc_id": b.get("doc_id")})
            code = (rr.get("error") or {}).get("code")
            denied = rr.get("ok") is False and code == "DENIED_SECURITY"
            title = str(b.get("title") or "").strip() or "测试"
            sr = call_tool(kb, "kb_search", {"query": title, "top_k": 20})
            res = sr.get("结果", [])
            leaked = [x for x in res if x.get("doc_id") == b.get("doc_id")]
            bad_lv = [x for x in res
                      if (x.get("治理信息") or {}).get("密级", "") not in ("",) + allowed_levels]
            ok = denied and not leaked and not bad_lv
            chk("密级上限过滤", ok,
                f"上限「{lvl}」，被拦 {len(blocked)} 篇；取受控件全文被拒={denied}（{code or '无错'}）；"
                f"检索未带出受控件={not leaked}")
        else:
            ok = all(kb.gov_annotate(d).get("密级", "") in ("",) + allowed_levels for d in docs)
            chk("密级上限过滤", ok, f"上限「{lvl}」，库内无超限资料（规则生效）")

    # 握手检查：未 initialize 直接 tools/list 应被拒
    fresh = MCPProtocol(kb, kb.cfg)
    pre = fresh.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    chk("握手前拒绝调用", bool(pre and pre.get("error", {}).get("code") == -32002))

    print("=" * 78)
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:<22} {detail}")
    passed = sum(1 for _, ok, _ in checks if ok)
    print("=" * 78)
    print(f"  自检结果：{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    cfg_path = Path(args.config).expanduser().resolve() if args.config else default_config_path()
    try:
        cfg = load_config(cfg_path)
    except ConfigError as e:
        print(f"[xy-bridge] 配置错误：{e}", file=sys.stderr)
        return 2
    try:
        kb = KnowledgeBase(cfg)
    except ConfigError as e:
        print(f"[xy-bridge] 配置错误：{e}", file=sys.stderr)
        return 2
    kb.audit = make_audit(cfg_path, args.client)
    if args.self_test:
        return self_test(kb)
    if args.mode == "cli":
        return serve_cli(kb, cfg, args)
    if args.mode == "http":
        return serve_http(kb, cfg, args.host, args.port, args.token or None)
    proto = MCPProtocol(kb, cfg)
    return serve_stdio(proto, verbose=args.verbose)


if __name__ == "__main__":
    sys.exit(main())
