# -*- coding: utf-8 -*-
"""xy-bridge —— 通用知识库 MCP 服务器。

一次实现，三种接入方式：
    stdio  → MCP 客户端（WorkBuddy / Claude Desktop / Cursor 等）
    http   → 本机端口（DSH / 豆包 等能发请求的客户端）
    cli    → 命令行（任何能执行命令的 Agent）

零第三方依赖即可运行；向量打分器为预留扩展位，需调用方自行注入嵌入函数，配置启用但无嵌入函数时明确报错。

快速开始：
    python src/kb_mcp_server.py --self-test
    python src/kb_mcp_server.py --mode cli --action kb_search --query "模头"
    python src/kb_mcp_server.py --mode stdio        # 供 MCP 客户端拉起
"""
from .kb_mcp_config import ConfigError, ServerConfig, load_config
from .kb_mcp_retrieval import ExactScorer, Hit, KeywordScorer, VectorScorer, rrf_fuse
from .kb_mcp_sources import SourceAdapter, build_adapter

__version__ = "1.0.2"
__all__ = [
    "ConfigError", "ServerConfig", "load_config",
    "ExactScorer", "Hit", "KeywordScorer", "VectorScorer", "rrf_fuse",
    "SourceAdapter", "build_adapter",
]
