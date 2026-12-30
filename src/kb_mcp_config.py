# -*- coding: utf-8 -*-
"""kb_mcp.config —— 配置层。

职责：从 YAML（或 JSON）读配置，逐层合并默认值，做类型与取值校验，产出不可变的
配置对象。配置文件读不到、YAML 解析失败、字段非法，都必须**在启动时就报错**，
不能等到第一次查询才失败——那会让 MCP 客户端拿到一个半死不活的服务。

设计约束（源自实战教训）：
- 配置**不依赖第三方库**。PyYAML 缺失时自动降级到内置的极简 YAML 子集解析器，
  只支持本项目配置用到的语法（嵌套映射、列表、标量、注释），够用且零依赖。
- 一切路径统一用 pathlib，且**在配置层就转成绝对路径**，后续代码不再拼字符串。
- 校验失败抛 ConfigError，调用方据此给出「哪一项、期望什么、实际什么」，
  而不是一句 "invalid config"。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    """配置不合法。消息里必须带上具体项与期望值，便于一眼定位。"""


# ---------------------------------------------------------------- 极简 YAML
def _parse_scalar(text: str) -> Any:
    """把一个 YAML 标量转成 Python 值。仅覆盖本项目需要的类型。

    支持引号字符串（含双引号转义）、行内 # 注释、行内列表 [...]。
    """
    s = text.strip()
    if not s:
        return ""
    if s[0] in ("'", '"'):
        quote = s[0]
        end = -1
        i = 1
        while i < len(s):
            if quote == '"' and s[i] == "\\" and i + 1 < len(s):
                i += 2
                continue
            if s[i] == quote:
                end = i
                break
            i += 1
        if end != -1:
            inner = s[1:end]
            if quote == '"':
                escapes = {"\\": "\\", '"': '"', "n": "\n", "t": "\t", "r": "\r", "/": "/"}
                inner = re.sub(r"\\(.)", lambda m: escapes.get(m.group(1), m.group(1)), inner)
            return inner
    else:
        # 行内注释：# 前面必须是空白或行首，避免误伤 URL / 口令里的 #
        cm = re.search(r"\s+#", s)
        if cm:
            s = s[:cm.start()].strip()
    low = s.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "none", "~"):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    # 行内列表 [a, b, c]：按逗号切分，但引号内的逗号不当分隔符
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        parts: list[str] = []
        buf: list[str] = []
        quote = ""
        for ch in inner:
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch == ",":
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        parts.append("".join(buf))
        return [_parse_scalar(x) for x in parts]
    return s


def _split_key_value(text: str) -> tuple[str, str] | None:
    """把 'key: value' 拆成 (key, value)。

    只有冒号前是合法键名且冒号后是空格或行尾时才算映射，否则整段当标量，
    这样 instructions 里含 ':' 的说明文字不会被截断。
    """
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*:(?:\s+(.*))?$", text)
    if not m:
        return None
    return m.group(1), (m.group(2) or "").strip()


def _mini_yaml(text: str) -> dict:
    """极简 YAML 解析：支持嵌套映射、'- ' 列表、# 注释、缩进层级。

    仅用于 PyYAML 缺失时的降级路径。遇到本解析器不支持的语法会抛 ConfigError，
    提示用户安装 PyYAML，而不是给出错误的解析结果。
    """
    root: dict = {}
    # 栈：(缩进, 容器)，容器为 dict 或 list
    stack: list[tuple[int, Any]] = [(-1, root)]
    lines = text.splitlines()

    for lineno, raw in enumerate(lines, 1):
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()

        # 弹出缩进大于当前层的栈帧
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if body.startswith("- "):
            item = body[2:].strip()
            if not isinstance(parent, list):
                raise ConfigError(f"第 {lineno} 行：列表项出现在非列表位置（缺 PyYAML，请 pip install pyyaml）")
            kv = _split_key_value(item) if not item.startswith(("'", '"')) else None
            if kv:
                # "- key: value" 形式 → 追加一个 dict
                k, v = kv
                entry: dict = {}
                entry[k] = _parse_scalar(v)
                parent.append(entry)
                stack.append((indent, entry))
            else:
                parent.append(_parse_scalar(item))
            continue

        kv = _split_key_value(body)
        if kv is None:
            raise ConfigError(f"第 {lineno} 行：无法解析「{body}」（缺 PyYAML，请 pip install pyyaml）")
        key, val = kv
        if not isinstance(parent, dict):
            raise ConfigError(f"第 {lineno} 行：映射项出现在非映射位置")
        if val == "":
            # 前瞻下一个有效行：缩进更深且以 '- ' 开头则建列表，否则建映射
            child: Any = {}
            for nxt in lines[lineno:]:
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent > indent and nxt.strip().startswith("- "):
                    child = []
                break
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_scalar(val)
    return root


def load_raw(path: Path) -> dict:
    """读配置文件为 dict。优先 YAML（PyYAML 在则用之），否则走极简解析器。"""
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        raise ConfigError(f"配置文件不是 UTF-8 编码（请用记事本另存为 UTF-8）：{path} → {e}") from e
    except OSError as e:
        raise ConfigError(f"配置文件无法读取：{path} → {e}") from e
    if path.suffix.lower() == ".json":
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise ConfigError(f"JSON 解析失败：{path} → {e}") from e
    try:
        import yaml  # type: ignore
    except ImportError:
        return _mini_yaml(text)
    try:
        data = yaml.safe_load(text)
    except Exception as e:
        raise ConfigError(f"YAML 解析失败：{path} → {e}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射（dict）：{path}")
    return data


# ---------------------------------------------------------------- 数据类
@dataclass
class SourceConfig:
    """一个数据源。"""

    id: str
    type: str                      # dir | sqlite_fts | http
    path: Path | None = None
    include: tuple[str, ...] = ("*",)
    exclude: tuple[str, ...] = ()
    description: str = ""
    priority: int = 0
    headers: dict[str, str] = field(default_factory=dict)  # http 数据源认证头

    def matches(self, name: str) -> bool:
        """文件名是否命中 include 且不命中 exclude（fnmatch 语义，不区分大小写）。"""
        import fnmatch
        low = name.lower()
        if not any(fnmatch.fnmatch(low, p.lower()) for p in self.include):
            return False
        return not any(fnmatch.fnmatch(low, p.lower()) for p in self.exclude)


@dataclass
class RetrievalConfig:
    """检索层配置。"""

    scorers: tuple[str, ...] = ("keyword",)
    top_k: int = 10
    max_candidates: int = 200
    min_score: float = 0.0
    keyword_weight: float = 0.6
    vector_weight: float = 0.4
    exact_weight: float = 0.2
    snippet_len: int = 220
    use_rrf: bool = True
    rrf_k: int = 60


@dataclass
class SecurityConfig:
    """安全与权限。"""

    roots: tuple[Path, ...] = ()
    read_only: bool = True
    max_file_bytes: int = 5 * 1024 * 1024
    allowed_extensions: tuple[str, ...] = (
        ".txt", ".md", ".json", ".csv", ".py", ".yaml", ".yml",
        ".xlsx", ".docx", ".pdf", ".html", ".htm", ".log",
    )


@dataclass
class GovernanceConfig:
    """治理配置（全部可选；三项都不配时行为与旧版完全一致，向后兼容）。

    - ledger：资料总索引台账（xlsx 或 csv），提供每份资料的 密级 / 状态 / 复核日期；
    - alias_table：检索关键词别名表（xlsx 或 csv），把口语别名扩成库内标准词；
    - security_max：密级上限（如「可共享」）；配置后超过上限或未登记的资料按
      unlisted_security 办（默认 deny，宁严勿漏）。
    """

    ledger: Path | None = None
    ledger_sheet: str = ""
    alias_table: Path | None = None
    alias_sheet: str = ""
    security_max: str = ""
    security_levels: tuple[str, ...] = ("可共享", "受控")
    unlisted_security: str = "deny"
    review_max_days: int = 365
    columns: dict = field(default_factory=lambda: {
        "path": "路径", "security": "密级", "status": "状态", "review": "复核日期"})
    alias_columns: dict = field(default_factory=lambda: {
        "id": "编号", "standard": "标准词",
        "aliases": "别名/同义词（中文）", "other": "英文/缩写/符号写法"})

    @property
    def enabled(self) -> bool:
        return bool(self.ledger or self.alias_table or self.security_max)


@dataclass
class ServerConfig:
    """服务总配置。"""

    name: str = "xy-bridge"
    version: str = "1.1.0"
    instructions: str = ""
    sources: tuple[SourceConfig, ...] = ()
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    governance: GovernanceConfig = field(default_factory=GovernanceConfig)
    config_path: Path | None = None

    def source_by_id(self, sid: str) -> SourceConfig | None:
        for s in self.sources:
            if s.id == sid:
                return s
        return None


# ---------------------------------------------------------------- 校验
def _as_str(v: Any, where: str, default: str = "") -> str:
    if v is None:
        return default
    if not isinstance(v, (str, int, float)):
        raise ConfigError(f"{where} 应为字符串，实际为 {type(v).__name__}")
    return str(v)


def _as_int(v: Any, where: str, default: int) -> int:
    if v is None:
        return default
    try:
        return int(v)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{where} 应为整数，实际为 {v!r}") from e


def _as_float(v: Any, where: str, default: float) -> float:
    if v is None:
        return default
    try:
        return float(v)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{where} 应为数字，实际为 {v!r}") from e


def _as_bool(v: Any, where: str, default: bool) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false", "yes", "no", "on", "off"):
        return v.lower() in ("true", "yes", "on")
    raise ConfigError(f"{where} 应为布尔值，实际为 {v!r}")


def _as_tuple(v: Any, where: str) -> tuple[str, ...]:
    if v is None:
        return ()
    if isinstance(v, str):
        return (v,)
    if isinstance(v, (list, tuple)):
        return tuple(str(x) for x in v)
    raise ConfigError(f"{where} 应为字符串列表，实际为 {type(v).__name__}")


def _is_within(path: Path, root: Path) -> bool:
    """判断 path 是否位于 root 目录之内（含自身），按绝对路径与符号链接解析后比较。"""
    try:
        p = path.resolve()
        r = root.resolve()
        return p == r or r in p.parents
    except OSError:
        return False


def _expand_cfg_path(value: object, config_path: Path | None) -> Path | None:
    """展开配置中的 {ROOT}（配置文件所在目录的上一级，即项目根目录）与 ~。"""
    if value is None or str(value).strip() == "":
        return None
    text = str(value)
    if "{ROOT}" in text and config_path is not None:
        # 配置文件在 <项目根>/config/ 下时取上一级；自定义路径时取配置文件所在目录
        parent = config_path.parent
        root = parent.parent if parent.name.lower() == "config" else parent
        text = text.replace("{ROOT}", str(root))
    return Path(text).expanduser().resolve()


def build_config(raw: dict, config_path: Path | None = None) -> ServerConfig:
    """把原始 dict 校验并组装成 ServerConfig。任何非法项都抛 ConfigError。"""
    if not isinstance(raw, dict):
        raise ConfigError("配置内容必须是映射（dict）")

    server = raw.get("server") or {}
    if not isinstance(server, dict):
        raise ConfigError("server 段必须是映射")

    name = _as_str(server.get("name"), "server.name", "xy-bridge")
    version = _as_str(server.get("version"), "server.version", "1.1.0")
    instructions = _as_str(server.get("instructions"), "server.instructions")

    # ---- 数据源 ----
    sources: list[SourceConfig] = []
    raw_sources = raw.get("sources") or []
    if not isinstance(raw_sources, list):
        raise ConfigError("sources 必须是列表")
    seen_ids: set[str] = set()
    for i, s in enumerate(raw_sources):
        where = f"sources[{i}]"
        if not isinstance(s, dict):
            raise ConfigError(f"{where} 必须是映射")
        sid = _as_str(s.get("id"), f"{where}.id")
        if not sid:
            raise ConfigError(f"{where}.id 不能为空")
        if sid in seen_ids:
            raise ConfigError(f"sources 中 id 重复：{sid}")
        seen_ids.add(sid)
        stype = _as_str(s.get("type"), f"{where}.type", "dir")
        if stype not in ("dir", "sqlite_fts", "http"):
            raise ConfigError(f"{where}.type 不支持「{stype}」，可选：dir / sqlite_fts / http")
        p = s.get("path")
        path = _expand_cfg_path(p, config_path)
        raw_headers = s.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise ConfigError(f"{where}.headers 必须是映射（键=请求头名，值=请求头值）")
        headers = {str(k): _as_str(v, f"{where}.headers.{k}") for k, v in raw_headers.items()}
        sources.append(SourceConfig(
            id=sid, type=stype, path=path,
            include=_as_tuple(s.get("include"), f"{where}.include") or ("*",),
            exclude=_as_tuple(s.get("exclude"), f"{where}.exclude"),
            description=_as_str(s.get("description"), f"{where}.description"),
            priority=_as_int(s.get("priority"), f"{where}.priority", 0),
            headers=headers,
        ))
    if not sources:
        raise ConfigError("至少要配置一个数据源（sources）")

    # ---- 检索 ----
    r = raw.get("retrieval") or {}
    if not isinstance(r, dict):
        raise ConfigError("retrieval 段必须是映射")
    scorers = _as_tuple(r.get("scorers"), "retrieval.scorers") or ("keyword",)
    for s in scorers:
        if s not in ("keyword", "vector", "exact"):
            raise ConfigError(
                f"retrieval.scorers 含不支持的打分器「{s}」，可选：keyword / vector / exact")
    kw = _as_float(r.get("keyword_weight"), "retrieval.keyword_weight", 0.6)
    vw = _as_float(r.get("vector_weight"), "retrieval.vector_weight", 0.4)
    ew = _as_float(r.get("exact_weight"), "retrieval.exact_weight", 0.2)
    if kw < 0 or vw < 0 or ew < 0:
        raise ConfigError("retrieval 的权重不可为负")
    if kw + vw > 0 and abs(kw + vw - 1.0) > 1e-6:
        # 归一化而非报错：用户写 0.6/0.6 时按比例归一，避免用户困惑
        total = kw + vw
        kw, vw = kw / total, vw / total
    retrieval = RetrievalConfig(
        scorers=scorers,
        top_k=max(1, min(_as_int(r.get("top_k"), "retrieval.top_k", 10), 100)),
        max_candidates=max(10, min(_as_int(r.get("max_candidates"), "retrieval.max_candidates", 200), 5000)),
        min_score=_as_float(r.get("min_score"), "retrieval.min_score", 0.0),
        keyword_weight=kw, vector_weight=vw, exact_weight=ew,
        snippet_len=max(40, min(_as_int(r.get("snippet_len"), "retrieval.snippet_len", 220), 4000)),
        use_rrf=_as_bool(r.get("use_rrf"), "retrieval.use_rrf", True),
        rrf_k=max(1, _as_int(r.get("rrf_k"), "retrieval.rrf_k", 60)),
    )

    # ---- 安全 ----
    sec = raw.get("security") or {}
    if not isinstance(sec, dict):
        raise ConfigError("security 段必须是映射")
    roots: list[Path] = []
    for r0 in _as_tuple(sec.get("roots"), "security.roots"):
        rp = _expand_cfg_path(r0, config_path)
        if rp is None:
            continue
        if not rp.exists():
            raise ConfigError(f"security.roots 指向的目录不存在：{rp}")
        roots.append(rp)
    if not roots:
        # 未显式配置时，用全部数据源路径作为边界
        for s in sources:
            if s.path and s.path.exists():
                roots.append(s.path)
    security = SecurityConfig(
        roots=tuple(roots),
        read_only=_as_bool(sec.get("read_only"), "security.read_only", True),
        max_file_bytes=max(1024, _as_int(sec.get("max_file_bytes"), "security.max_file_bytes", 5 * 1024 * 1024)),
        allowed_extensions=tuple(
            "." + e.strip().lower().lstrip(".")
            for e in (_as_tuple(sec.get("allowed_extensions"), "security.allowed_extensions")
                      or SecurityConfig().allowed_extensions)
            if e.strip()
        ),
    )

    # 路径围栏真实生效：本地路径型数据源必须在 roots 之内（http 源无本地路径，不受此限）
    for s in sources:
        if s.type == "http" or s.path is None:
            continue
        if not any(_is_within(s.path, r) for r in security.roots):
            raise ConfigError(
                f"数据源 {s.id} 的路径「{s.path}」超出 security.roots 允许范围，"
                f"请把它加入 roots 或收窄数据源路径")

    # ---- 治理（全部可选）----
    graw = raw.get("governance") or {}
    if not isinstance(graw, dict):
        raise ConfigError("governance 段必须是映射")
    gov_defaults = GovernanceConfig()
    columns = dict(gov_defaults.columns)
    for k, v in (graw.get("columns") or {}).items():
        if k not in columns:
            raise ConfigError(f"governance.columns 不支持键「{k}」，可选：{' / '.join(columns)}")
        columns[k] = _as_str(v, f"governance.columns.{k}")
    alias_columns = dict(gov_defaults.alias_columns)
    for k, v in (graw.get("alias_columns") or {}).items():
        if k not in alias_columns:
            raise ConfigError(f"governance.alias_columns 不支持键「{k}」，可选：{' / '.join(alias_columns)}")
        alias_columns[k] = _as_str(v, f"governance.alias_columns.{k}")

    def _gov_file(key: str) -> Path | None:
        val = graw.get(key)
        if val is None or str(val).strip() == "":
            return None
        p = _expand_cfg_path(val, config_path)
        if p is None:
            return None
        if not p.exists():
            raise ConfigError(f"governance.{key} 指向的文件不存在：{p}")
        if not p.is_file():
            raise ConfigError(f"governance.{key} 不是文件：{p}")
        if not any(_is_within(p, r) for r in security.roots):
            raise ConfigError(f"governance.{key} 的文件「{p}」超出 security.roots 允许范围")
        return p

    levels = _as_tuple(graw.get("security_levels"), "governance.security_levels") or gov_defaults.security_levels
    security_max = _as_str(graw.get("security_max"), "governance.security_max").strip()
    if security_max and security_max not in levels:
        raise ConfigError(
            f"governance.security_max「{security_max}」不在 security_levels（{' / '.join(levels)}）里")
    unlisted = _as_str(graw.get("unlisted_security"), "governance.unlisted_security", "deny").strip().lower()
    if unlisted not in ("allow", "deny"):
        raise ConfigError(f"governance.unlisted_security 只能是 allow 或 deny，实际为「{unlisted}」")
    governance = GovernanceConfig(
        ledger=_gov_file("ledger"),
        ledger_sheet=_as_str(graw.get("ledger_sheet"), "governance.ledger_sheet"),
        alias_table=_gov_file("alias_table"),
        alias_sheet=_as_str(graw.get("alias_sheet"), "governance.alias_sheet"),
        security_max=security_max,
        security_levels=levels,
        unlisted_security=unlisted,
        review_max_days=max(1, _as_int(graw.get("review_max_days"), "governance.review_max_days", 365)),
        columns=columns,
        alias_columns=alias_columns,
    )

    return ServerConfig(
        name=name, version=version, instructions=instructions,
        sources=tuple(sources), retrieval=retrieval, security=security,
        governance=governance, config_path=config_path,
    )


def load_config(path: str | os.PathLike[str]) -> ServerConfig:
    """从文件读配置并组装。"""
    p = Path(path).expanduser().resolve()
    raw = load_raw(p)
    return build_config(raw, config_path=p)


def default_config_path() -> Path:
    """默认配置文件位置：环境变量 KB_MCP_CONFIG > 项目内 config/kb_mcp.yaml。"""
    env = os.environ.get("KB_MCP_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve().parent.parent
    return here / "config" / "kb_mcp.yaml"
