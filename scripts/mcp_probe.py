# -*- coding: utf-8 -*-
"""mcp_probe.py —— MCP 协议测试客户端。

不依赖任何 MCP SDK，纯标准库实现握手与调用，用来验证「你的 MCP 服务到底通不通」。

用法：
    python scripts/mcp_probe.py --mode stdio --command "<python>" --args "'含空格的脚本路径' --mode stdio"
    python scripts/mcp_probe.py --mode stdio                    # 用默认配置启动本项目
    python scripts/mcp_probe.py --mode http --http http://127.0.0.1:18770/api --token xxx

输出：握手结果、工具清单、每个工具的调用结果。
退出码 0=全部通过，1=有失败。
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PY = sys.executable
DEFAULT_SERVER = str(ROOT / "src" / "kb_mcp_server.py")
DEFAULT_CONFIG = str(ROOT / "config" / "kb_mcp.yaml")

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]


def _force_utf8() -> None:
    """中文 Windows 下强制 UTF-8 输出，避免 GBK 控制台打印中文时报错。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def pick_query_candidates(config_path: str) -> list[str]:
    """从当前配置的数据源里挑候选检索词，使换掉示例资料后探测仍不依赖示例词。"""
    cands: list[str] = []
    try:
        sys.path.insert(0, str(ROOT))
        from src.kb_mcp_config import load_config  # type: ignore
        cfg = load_config(Path(config_path).expanduser().resolve())
        for src in cfg.sources:
            if src.type != "dir" or not src.path or not src.path.exists():
                continue
            n = 0
            for p in sorted(src.path.rglob("*")):
                if not p.is_file() or p.suffix.lower() not in (
                        ".txt", ".md", ".csv", ".json", ".py", ".yaml", ".yml", ".log"):
                    continue
                try:
                    sample = p.stem + "\n" + p.read_text(encoding="utf-8", errors="ignore")[:1500]
                except OSError:
                    continue
                for pat in (r"[\u4e00-\u9fff]{2}", r"[A-Za-z]{3,}"):
                    for m in re.finditer(pat, sample):
                        w = m.group(0)
                        if w not in cands:
                            cands.append(w)
                n += 1
                if n >= 20 or len(cands) >= 12:
                    break
            if len(cands) >= 12:
                break
    except Exception:
        pass
    return cands or ["测试", "设备", "data"]


class StdioClient:
    """stdio 传输的 MCP 客户端。"""

    def __init__(self, command: list[str], cwd: str | None = None) -> None:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self.proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            bufsize=1, cwd=cwd or str(ROOT), env=env)
        self._id = 0

    def _send(self, obj: dict) -> None:
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method,
                    "params": params or {}})
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"服务端无响应（方法 {method}）")
        return json.loads(line)

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class HttpClient:
    """HTTP 传输的 MCP 客户端。"""

    def __init__(self, base: str, token: str = "") -> None:
        self.base = base.rstrip("/")
        self.token = token

    def _post(self, path: str, payload: dict) -> dict:
        import urllib.request
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-KB-Token"] = self.token
        # base 可能已含 /api，避免拼成 /api/api
        url = self.base if self.base.rstrip("/").endswith(path) else self.base.rstrip("/") + path
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def call_tool(self, name: str, args: dict) -> dict:
        r = self._post("/api", {"action": name, "args": args,
                                "token": self.token})
        return r


def check(results: list[tuple[str, bool, str]], label: str, ok: bool, detail: str = "") -> None:
    results.append((label, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {label:<26} {detail}")


def probe_stdio(command: list[str], config: str = DEFAULT_CONFIG) -> int:
    results: list[tuple[str, bool, str]] = []
    client = StdioClient(command)
    try:
        print("=" * 78)
        print("  MCP 协议探测（stdio）")
        print("=" * 78)

        r = client.request("initialize", {
            "protocolVersion": PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": {"name": "mcp_probe", "version": "1.0"},
        })
        if "error" in r:
            check(results, "initialize", False, str(r["error"])[:80])
            return 1
        res = r.get("result", {})
        check(results, "initialize 握手", True,
              f"protocol={res.get('protocolVersion')} "
              f"server={res.get('serverInfo', {}).get('name')} "
              f"v{res.get('serverInfo', {}).get('version')}")

        client.notify("notifications/initialized")

        r = client.request("tools/list", {})
        tools = r.get("result", {}).get("tools", [])
        check(results, "tools/list", len(tools) > 0, f"{len(tools)} 个工具")
        for t in tools:
            has_schema = bool(t.get("inputSchema"))
            check(results, f"  schema: {t.get('name')}", has_schema,
                  (t.get("description") or "")[:44])

        # 从当前资料里动态挑词，取一个真实 doc_id 供 kb_get_doc 正向验证
        cands = pick_query_candidates(config)
        probe_word = cands[0]
        real_doc_id = ""
        for w in cands:
            r = client.request("tools/call", {"name": "kb_search", "arguments": {"query": w, "top_k": 1}})
            try:
                hits = json.loads(r["result"]["content"][0]["text"]).get("结果", [])
            except Exception:
                hits = []
            if hits:
                probe_word, real_doc_id = w, hits[0]["doc_id"]
                break

        # 逐个工具调用（必须同时无 JSON-RPC error 且 isError 不为 true）
        samples = {
            "kb_search": {"query": probe_word, "top_k": 3},
            "kb_get_doc": {"doc_id": real_doc_id},
            "kb_list_sources": {},
            "kb_stats": {},
            "kb_reload": {},
        }
        for t in tools:
            name = t["name"]
            args = samples.get(name, {})
            r = client.request("tools/call", {"name": name, "arguments": args})
            ok = "result" in r and r["result"].get("isError") is not True
            detail = ""
            if ok:
                content = r["result"].get("content", [])
                txt = content[0].get("text", "") if content else ""
                try:
                    payload = json.loads(txt)
                    detail = f"命中 {payload.get('命中数', payload.get('文档总数', '-'))}"
                except Exception:
                    detail = txt[:40]
            else:
                detail = str(r.get("error") or (r.get("result", {}).get("content") or [{}])[0].get("text", ""))[:60]
            check(results, f"  call: {name}", ok, detail)

        # 错误路径：未知工具应返回 isError=true 且结构化错误码
        r = client.request("tools/call", {"name": "__no_such_tool__", "arguments": {}})
        err_code = ""
        try:
            err_code = json.loads(r["result"]["content"][0]["text"]).get("error", {}).get("code", "")
        except Exception:
            pass
        graceful = r.get("result", {}).get("isError") is True and err_code == "UNKNOWN_ACTION"
        check(results, "未知工具被优雅拒绝", graceful, f"isError=true, code={err_code or '?'}")
    finally:
        client.close()

    # 握手前直接调 tools/list 应被拒
    pre_client = StdioClient(command)
    try:
        r = pre_client.request("tools/list", {})
        check(results, "握手前拒绝调用", r.get("error", {}).get("code") == -32002,
              str(r.get("error", {}).get("code", "?")))
    finally:
        pre_client.close()

    passed = sum(1 for _, ok, _ in results if ok)
    print("=" * 78)
    print(f"  探测结果：{passed}/{len(results)} 通过")
    print("=" * 78)
    return 0 if passed == len(results) else 1


def probe_http(base: str, token: str, config: str = DEFAULT_CONFIG) -> int:
    import urllib.request
    results: list[tuple[str, bool, str]] = []
    print("=" * 78)
    print("  MCP 协议探测（HTTP）")
    print("=" * 78)
    health = base.rsplit("/api", 1)[0] + "/health"
    try:
        with urllib.request.urlopen(health, timeout=10) as resp:
            h = json.loads(resp.read().decode("utf-8"))
        check(results, "health（免口令）", h.get("ok") is True,
              f"{h.get('server')} v{h.get('version')} | {h.get('docs')} 篇")
    except Exception as e:
        check(results, "health（免口令）", False, str(e)[:60])
        return 1

    if token:
        try:
            with urllib.request.urlopen(base, timeout=10) as resp:
                resp.read()
            check(results, "无口令应被拒", False, "竟然返回 200")
        except Exception as e:
            code = getattr(e, "code", None)
            check(results, "无口令应被拒", code == 403, f"HTTP {code}")
        # 网址里带口令必须被拒（口令不得进 URL / 日志）
        try:
            with urllib.request.urlopen(base + "?token=" + token, timeout=10) as resp:
                resp.read()
            check(results, "网址传口令应被拒", False, "竟然返回 200")
        except Exception as e:
            check(results, "网址传口令应被拒", getattr(e, "code", None) == 403,
                  f"HTTP {getattr(e, 'code', None)}")
    else:
        check(results, "无口令应被拒", True, "未启用口令，跳过")

    client = HttpClient(base, token)
    try:
        r = client.call_tool("kb_stats", {})
        check(results, "kb_stats", r.get("ok") is True,
              f"{r.get('文档总数')} 篇 | 打分器 {r.get('打分器')}")
        cands = pick_query_candidates(config)
        r = client.call_tool("kb_search", {"query": cands[0], "top_k": 3})
        check(results, "kb_search", r.get("ok") is True, f"命中 {r.get('命中数')} 条")
        r = client.call_tool("kb_list_sources", {})
        check(results, "kb_list_sources", r.get("ok") is True,
              f"{len(r.get('数据源', []))} 个数据源")
    except Exception as e:
        check(results, "工具调用", False, str(e)[:60])

    passed = sum(1 for _, ok, _ in results if ok)
    print("=" * 78)
    print(f"  探测结果：{passed}/{len(results)} 通过")
    print("=" * 78)
    return 0 if passed == len(results) else 1


def main() -> int:
    _force_utf8()
    ap = argparse.ArgumentParser(description="MCP 服务探测工具")
    ap.add_argument("--mode", default="stdio", choices=["stdio", "http"])
    ap.add_argument("--command", default=DEFAULT_PY, help="stdio 模式：可执行程序")
    ap.add_argument("--args", default="", help="stdio 模式：参数（空格分隔；含空格路径请用引号包裹）")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="配置文件")
    ap.add_argument("--http", default="", help="http 模式：服务地址")
    ap.add_argument("--token", default="", help="http 模式：访问口令")
    args = ap.parse_args()

    if args.mode == "http":
        if not args.http:
            print("http 模式需要 --http 指定服务地址", file=sys.stderr)
            return 2
        return probe_http(args.http, args.token, args.config)

    cmd = [args.command]
    if args.args:
        cmd += shlex.split(args.args)
    else:
        cmd += [DEFAULT_SERVER, "--mode", "stdio", "--config", args.config]
    return probe_stdio(cmd, args.config)


if __name__ == "__main__":
    sys.exit(main())
