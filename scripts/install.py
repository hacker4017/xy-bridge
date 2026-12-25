# -*- coding: utf-8 -*-
"""install.py —— 一键安装/配置助手。

做三件事：
1. 检测环境（Python 版本、可用模块、目录可写性）
2. 生成各客户端的 MCP 配置片段（WorkBuddy / Claude Desktop / Cursor / 通用）
3. 可选：把配置片段写进 WorkBuddy 的 mcp.json（**默认不写**，需显式 --apply）

安全：写配置前先备份；只做「合并」，**不覆盖已有服务器**；写后回读校验。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "src" / "kb_mcp_server.py"
CONFIG = ROOT / "config" / "kb_mcp.yaml"
SERVER_NAME = "xy-bridge"


def _force_utf8() -> None:
    """中文 Windows 下强制 UTF-8 输出，避免 GBK 控制台打印中文或提示符号时报错。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def detect_env() -> dict:
    """检测运行环境。"""
    info: dict = {}
    info["python"] = sys.version.split()[0]
    info["executable"] = sys.executable
    info["platform"] = sys.platform
    for mod in ("yaml", "numpy", "pymupdf", "pypdf"):
        try:
            __import__(mod)
            info[mod] = True
        except ImportError:
            info[mod] = False
    try:
        info["writable"] = os.access(ROOT, os.W_OK)
    except Exception:
        info["writable"] = False
    return info


def server_entry(python_exe: str = "") -> dict:
    """生成 mcp.json 里的一条服务器配置。"""
    exe = python_exe or sys.executable
    return {
        "type": "stdio",
        "command": exe,
        "args": [str(SERVER), "--mode", "stdio", "--config", str(CONFIG)],
        "disabled": False,
    }


def render_snippets(python_exe: str = "") -> str:
    """生成各客户端的配置片段文本。

    转义要点：json.dumps 对 Windows 路径已经转义成两个反斜杠，这**正是合法
    JSON 的写法**，直接粘进 mcp.json 就对了，**不能再多转一层**。
    （实测教训：多转一层会让路径变成四反斜杠，粘进 JSON 后解析成两个，路径就废了。）
    """
    entry = server_entry(python_exe)
    body = json.dumps(entry, ensure_ascii=False, indent=2)
    # 整块缩进四格，首行换成 "mcpServers" 下的条目名，末行收成条目结尾，保证可直接粘贴
    lines = ["    " + ln for ln in body.splitlines()]
    lines[0] = f'    "{SERVER_NAME}": {{'
    lines[-1] = "    },"
    body = "\n".join(lines)
    return f"""
=== WorkBuddy（也适用于 Claude Desktop / Cursor 等 MCP 客户端）===
编辑配置文件： Windows 为 %USERPROFILE%/.workbuddy/mcp.json；macOS/Linux 为 ~/.workbuddy/mcp.json
在 "mcpServers" 对象里加入下面这一项（注意保留原有的其他条目）：

{body}

  [注意] 写完后必须：连接器管理页 → 右上角「自定义连接器」入口 → 找到 {SERVER_NAME} → 点「信任」
  [注意] 点完信任后必须开新会话（工具表会话级固定，不热加载）

=== Claude Desktop ===
配置文件位置：
  Windows: %APPDATA%\\Claude\\claude_desktop_config.json
  macOS:   ~/Library/Application Support/Claude/claude_desktop_config.json
在 "mcpServers" 里加入同上内容。

=== Cursor ===
配置文件位置： ~/.cursor/mcp.json
在 "mcpServers" 里加入同上内容。

=== 命令行 Agent（不需要配置，直接调）===
  python "{SERVER}" --mode cli --action kb_search --query "触媒" --top-k 3

=== HTTP 方式（供豆包等客户端直连）===
  启动：python "{SERVER}" --mode http --port 18770 --token mysecret123
  调用：curl -X POST http://127.0.0.1:18770/api \\
          -H "Content-Type: application/json" \\
          -H "X-KB-Token: mysecret123" \\
          -d '{{"action":"kb_search","args":{{"query":"触媒"}}}}'
"""


def apply_to_workbuddy(python_exe: str = "") -> tuple[bool, str]:
    """把配置合并进 ~/.workbuddy/mcp.json。已存在同名服务器则跳过（不覆盖）。"""
    home = Path.home()
    target = home / ".workbuddy" / "mcp.json"
    data: dict = {"mcpServers": {}}
    if target.exists():
        try:
            with open(target, "rb") as f:
                data = json.loads(f.read().decode("utf-8"))
        except Exception as e:
            return False, f"现有 mcp.json 解析失败，未改动：{e}"
        if not isinstance(data.get("mcpServers"), dict):
            data["mcpServers"] = {}
    existing = data["mcpServers"].get(SERVER_NAME)
    if existing:
        return False, f"已存在同名服务器 {SERVER_NAME}，未改动（避免覆盖你现有配置）"

    is_new = not target.exists()
    bak = None
    if is_new:
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        bak = target.with_suffix(f".json.bak_{time.strftime('%y%m%d-%H%M%S')}")
        shutil.copy2(target, bak)
    data["mcpServers"][SERVER_NAME] = server_entry(python_exe)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)

    # 回读校验
    with open(target, "rb") as f:
        back = json.loads(f.read().decode("utf-8"))
    if SERVER_NAME not in back.get("mcpServers", {}):
        if bak:
            shutil.copy2(bak, target)
        else:
            target.unlink(missing_ok=True)  # 仅清理本次新建的文件
        return False, "回读校验失败，已回滚"
    return True, f"已写入 {target}（{'新建，无旧文件需备份' if is_new else '备份 ' + bak.name}）"


def main() -> int:
    ap = argparse.ArgumentParser(description="xy-bridge 安装助手")
    ap.add_argument("--python", default="", help="指定 python 可执行文件路径")
    ap.add_argument("--apply", action="store_true",
                    help="真正写入 ~/.workbuddy/mcp.json（默认只打印片段）")
    args = ap.parse_args()

    _force_utf8()
    info = detect_env()
    print("=" * 78)
    print("  xy-bridge 安装助手")
    print("=" * 78)
    print(f"  Python        {info['python']}  ({info['executable']})")
    print(f"  平台          {info['platform']}")
    print(f"  项目根        {ROOT}")
    print(f"  服务脚本      {SERVER}")
    print(f"  配置文件      {CONFIG}")
    print(f"  目录可写      {'是' if info['writable'] else '否'}")
    print(f"  PyYAML        {'已装' if info['yaml'] else '未装（会自动降级到内置解析器）'}")
    print(f"  numpy         {'已装（向量检索仍需外部嵌入函数，当前仅预留扩展位）' if info['numpy'] else '未装（仅关键词检索）'}")
    print(f"  PDF 抽取      {'可用' if (info['pymupdf'] or info['pypdf']) else '不可用（PDF 只留元数据）'}")

    print()
    print("=" * 78)
    print("  客户端配置片段")
    print("=" * 78)
    print(render_snippets(args.python))

    print("=" * 78)
    if args.apply:
        ok, msg = apply_to_workbuddy(args.python)
        print(f"  写入 WorkBuddy 配置：{'成功' if ok else '未执行'} —— {msg}")
        if ok:
            print("  [注意] 下一步：连接器管理页点「信任」，然后开新会话")
    else:
        print("  提示：加 --apply 参数可直接写入 ~/.workbuddy/mcp.json（默认只打印，不动你的文件）")
        print('  留痕：如需访问日志，在配置 args 末尾再加 "--client", "调用方名字"')
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
