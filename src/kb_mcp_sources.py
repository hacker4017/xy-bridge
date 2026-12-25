# -*- coding: utf-8 -*-
"""kb_mcp.sources —— 数据源层（SPI）。

职责：把「各种知识库存放的地方」统一成同一种文档结构：
    {"doc_id", "path", "title", "text", "source_id", "meta"}

**新增一个数据源 = 实现一个 SourceAdapter 子类 + 在配置里加一段**，
协议层与检索层完全不用改——这就是「通用性」的落点。

内置三种适配器：
- DirSource      扫本地目录（txt/md/json/csv/py/xlsx/docx/pdf/html/log）
- SqliteFtsSource 读已有的 SQLite FTS5 全文库（可直接对接现成的知识库全文库）
- HttpSource     拉远端 HTTP 接口返回的 JSON 文档列表

文本抽取尽量零依赖：xlsx/docx 用标准库 zipfile+xml 直接解，不引入 openpyxl/
python-docx；PDF 只做「能抽则抽」——抽不出就只留元数据，不让服务崩。
"""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterator

from .kb_mcp_config import SecurityConfig, SourceConfig, _is_within


class SourceAdapter:
    """数据源适配器基类。子类实现 load()。"""

    def __init__(self, cfg: SourceConfig) -> None:
        self.cfg = cfg

    def load(self) -> Iterator[dict]:
        """产出文档字典。默认空实现——不支持的类型应直接报错而不是静默返回空。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 load()")

    def _doc(self, doc_id: str, path: str, title: str, text: str, **meta) -> dict:
        return {
            "doc_id": doc_id,
            "path": path,
            "title": title,
            "text": text or "",
            "source_id": self.cfg.id,
            "meta": meta,
        }


# ---------------------------------------------------------------- 文本抽取
def extract_text(path: Path, max_bytes: int) -> tuple[str, dict]:
    """按扩展名抽文本。返回 (文本, 元信息)。抽不出内容时文本为空字符串。"""
    ext = path.suffix.lower()
    meta: dict = {"ext": ext, "size": path.stat().st_size}
    try:
        if ext in (".txt", ".md", ".py", ".yaml", ".yml", ".log", ".html", ".htm", ".csv"):
            data = path.read_bytes()[:max_bytes]
            encoding_ok = True
            for enc in ("utf-8", "gb18030", "utf-16", "latin-1"):
                try:
                    text = data.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                text = data.decode("utf-8", errors="replace")
                encoding_ok = False
            if ext in (".html", ".htm"):
                text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text, flags=re.S | re.I)
                text = re.sub(r"<[^>]+>", " ", text)
            meta["encoding_ok"] = encoding_ok
            return text, meta

        if ext == ".json":
            data = path.read_bytes()[:max_bytes]
            encoding_ok = True
            for enc in ("utf-8", "gb18030"):
                try:
                    raw = data.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                raw = data.decode("utf-8", errors="replace")
                encoding_ok = False
            meta["encoding_ok"] = encoding_ok
            try:
                obj = json.loads(raw)
                text = json.dumps(obj, ensure_ascii=False, indent=1)
            except json.JSONDecodeError:
                text = raw
            return text, meta

        if ext == ".xlsx":
            return _extract_xlsx(path, max_bytes), meta

        if ext == ".docx":
            return _extract_docx(path, max_bytes), meta

        if ext == ".pdf":
            return _extract_pdf(path), meta
    except Exception as e:  # 单个文件坏掉不应拖垮整个源
        meta["error"] = f"{type(e).__name__}: {e}"
        return "", meta
    meta["skipped"] = "unsupported_ext"
    return "", meta


def _xlsx_date_styles(z: zipfile.ZipFile, names: list[str]) -> set[int]:
    """从 styles.xml 找出日期格式的单元格样式索引。"""
    if "xl/styles.xml" not in names:
        return set()
    xml = z.read("xl/styles.xml").decode("utf-8", errors="ignore")
    custom_date: set[int] = set()
    for nf in re.findall(r"<numFmt\b([^>]*)/>", xml):
        fid = re.search(r'numFmtId="(\d+)"', nf.group(1))
        code = re.search(r'formatCode="([^"]*)"', nf.group(1))
        if fid and code and re.search(r"[ymd]", code.group(1), re.I):
            custom_date.add(int(fid.group(1)))
    builtin_date = {14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47}
    styles: set[int] = set()
    xfs = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", xml, re.S)
    if not xfs:
        return styles
    for idx, xf in enumerate(re.findall(r"<xf\b([^>]*?)(?:/>|>)", xfs.group(1), re.S)):
        fid = re.search(r'numFmtId="(\d+)"', xf)
        if fid and int(fid.group(1)) in (builtin_date | custom_date):
            styles.add(idx)
    return styles


def _excel_serial_to_date(raw: str) -> str:
    """把 Excel 日期序列号转成 YYYY-MM-DD（1900 日期系统）。"""
    import datetime

    try:
        n = float(raw)
        if 1 <= n <= 2958465:
            return (datetime.date(1899, 12, 30) + datetime.timedelta(days=n)).isoformat()
    except (ValueError, OverflowError):
        pass
    return raw


def _extract_xlsx(path: Path, max_bytes: int) -> str:
    """用标准库解 xlsx：读 sharedStrings、内联文本、公式缓存值、日期格式与 sheet 单元格。"""
    out: list[str] = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            xml = z.read("xl/sharedStrings.xml").decode("utf-8", errors="ignore")
            for si in re.findall(r"<si>(.*?)</si>", xml, re.S):
                txt = "".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))
                shared.append(_unescape(txt))
        date_styles = _xlsx_date_styles(z, names)
        sheets = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        for sh in sheets[:20]:
            xml = z.read(sh).decode("utf-8", errors="ignore")
            vals: list[str] = []
            for attrs, body in re.findall(r"<c\b([^>]*)>(.*?)</c>", xml, re.S):
                t = re.search(r't="([^"]+)"', attrs)
                ctype = t.group(1) if t else ""
                s = re.search(r'\bs="(\d+)"', attrs)
                style_idx = int(s.group(1)) if s else -1
                v = re.search(r"<v>(.*?)</v>", body, re.S)
                if ctype == "inlineStr":
                    is_body = re.search(r"<is>(.*?)</is>", body, re.S)
                    if is_body:
                        txt = "".join(re.findall(r"<t[^>]*>(.*?)</t>", is_body.group(1), re.S))
                        vals.append(_unescape(txt))
                    continue
                if not v:
                    continue  # 公式无缓存值时不把公式文本误当数据
                raw = _unescape(v.group(1))
                if ctype == "s":
                    try:
                        raw = shared[int(raw)]
                    except (ValueError, IndexError):
                        continue
                elif ctype == "d":
                    pass  # ISO 日期字符串，原样保留
                elif style_idx in date_styles:
                    raw = _excel_serial_to_date(raw)
                vals.append(raw)
            if vals:
                out.append(f"[{sh}] " + " | ".join(vals))
        # 单元格总数可能巨大，截断以控制内存
    text = "\n".join(out)
    return text[:max_bytes]


def _extract_docx(path: Path, max_bytes: int) -> str:
    """用标准库解 docx：word/document.xml 里的段落文本。"""
    with zipfile.ZipFile(path) as z:
        if "word/document.xml" not in z.namelist():
            return ""
        xml = z.read("word/document.xml").decode("utf-8", errors="ignore")
    paras: list[str] = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        t = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", p, re.S))
        t = _unescape(t).strip()
        if t:
            paras.append(t)
    return "\n".join(paras)[:max_bytes]


def _extract_pdf(path: Path) -> str:
    """PDF 尽力抽取：优先 PyMuPDF，其次 pypdf，都没有则返回空（只留元数据）。"""
    try:
        try:
            import pymupdf  # type: ignore
            doc = pymupdf.open(str(path))
            text = "\n".join(doc[i].get_text() for i in range(min(doc.page_count, 500)))
            doc.close()
            return text
        except ImportError:
            pass
        try:
            import fitz  # type: ignore
            doc = fitz.open(str(path))
            text = "\n".join(doc[i].get_text() for i in range(min(doc.page_count, 500)))
            doc.close()
            return text
        except ImportError:
            pass
        try:
            from pypdf import PdfReader  # type: ignore
            r = PdfReader(str(path))
            return "\n".join((p.extract_text() or "") for p in r.pages[:500])
        except ImportError:
            pass
    except Exception:
        return ""
    return ""


def _unescape(s: str) -> str:
    return html.unescape(s)


# ---------------------------------------------------------------- 适配器
class DirSource(SourceAdapter):
    """扫描本地目录。递归遍历，按 include/exclude 过滤。

    大目录建议配合 security.max_file_bytes 与配置里的 exclude 规则使用，
    否则首次建索引会很慢。
    """

    def __init__(self, cfg: SourceConfig, security: SecurityConfig | None = None) -> None:
        super().__init__(cfg)
        self.security = security

    def load(self) -> Iterator[dict]:
        root = Path(self.cfg.path) if self.cfg.path else None
        if not root or not root.exists():
            raise FileNotFoundError(f"数据源 {self.cfg.id} 的路径不存在：{root}")
        sec = self.security
        allowed = set(sec.allowed_extensions) if sec else {
            ".txt", ".md", ".json", ".csv", ".py", ".yaml", ".yml",
            ".xlsx", ".docx", ".pdf", ".html", ".htm", ".log"}
        max_bytes = sec.max_file_bytes if sec else 5 * 1024 * 1024
        roots = sec.roots if sec else (root,)
        if not any(_is_within(root, r) for r in roots):
            raise PermissionError(f"数据源 {self.cfg.id} 的路径「{root}」超出 security.roots 允许范围")
        n = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and d != "__pycache__"
                           and any(_is_within(Path(dirpath) / d, r) for r in roots)]
            for fn in filenames:
                if fn.startswith("~$") or fn.startswith("."):
                    continue
                p = Path(dirpath) / fn
                if p.suffix.lower() not in allowed:
                    continue
                if not self.cfg.matches(fn):
                    continue
                try:
                    if not any(_is_within(p, r) for r in roots):
                        continue
                    size = p.stat().st_size
                except OSError:
                    continue
                text, meta = extract_text(p, max_bytes)
                if size > max_bytes:
                    meta["truncated"] = True
                rel = str(p.relative_to(root)).replace("\\", "/")
                yield self._doc(f"{self.cfg.id}:{rel}", rel, fn, text, **meta)
                n += 1


class SqliteFtsSource(SourceAdapter):
    """读已有的 SQLite FTS5 全文库。

    直接对接现成的知识库全文库（schema: docs/pages/pages_fts），
    也兼容更简单的 (path, text) 或 (id, path, title, text) 表。
    """

    def __init__(self, cfg: SourceConfig, security: SecurityConfig | None = None) -> None:
        super().__init__(cfg)
        self.security = security

    def load(self) -> Iterator[dict]:
        db = Path(self.cfg.path) if self.cfg.path else None
        if not db or not db.exists():
            raise FileNotFoundError(f"数据源 {self.cfg.id} 的库文件不存在：{db}")
        if self.security and not any(_is_within(db, r) for r in self.security.roots):
            raise PermissionError(f"数据源 {self.cfg.id} 的库文件「{db}」超出 security.roots 允许范围")
        uri = f"file:{str(db).replace(chr(92), '/')}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            if {"docs", "pages", "pages_fts"} <= tables:
                sql = ("SELECT d.rel, p.loc, p.text FROM pages_fts f "
                       "JOIN pages p ON p.id=f.rowid JOIN docs d ON d.id=p.doc_id")
                for rel, loc, text in con.execute(sql):
                    text = text or ""
                    yield self._doc(f"{self.cfg.id}:{rel}#{loc}", f"{rel}#{loc}",
                                    Path(rel).name if rel else "", text, loc=loc)
            else:
                # 退化路径：找一张有 text 列的表，按可用列取 (id, path, text)
                for t in sorted(tables):
                    cols = {c[1] for c in con.execute(f'PRAGMA table_info("{t}")')}
                    if "text" not in cols:
                        continue
                    pathcol = next((c for c in ("path", "rel", "file") if c in cols), None)
                    idcol = "id" if "id" in cols else None
                    sel = ", ".join([f'"{idcol}"' if idcol else "rowid"]
                                    + ([f'"{pathcol}"'] if pathcol else []) + ['"text"'])
                    try:
                        # rowid 不出现在 PRAGMA table_info 里，普通表仍可直接 SELECT
                        cur = con.execute(f'SELECT {sel} FROM "{t}" LIMIT 100000')
                    except sqlite3.OperationalError:
                        # 视图无 rowid：退化为仅取 path/text
                        if not pathcol:
                            continue
                        cur = con.execute(f'SELECT "{pathcol}", "text" FROM "{t}" LIMIT 100000')
                        for i, (pth, txt) in enumerate(cur):
                            yield self._doc(f"{t}:{i}", str(pth or ""),
                                            Path(str(pth or "")).name, txt or "")
                        break
                    for i, row in enumerate(cur):
                        if pathcol:
                            did, pth, txt = row
                        else:
                            did, txt = row
                            pth = ""
                        yield self._doc(str(did), str(pth or ""),
                                        Path(str(pth or "")).name, txt or "")
                    break
        finally:
            con.close()


class HttpSource(SourceAdapter):
    """从远端 HTTP 接口拉文档。

    约定：GET {url} 返回 JSON，结构为
        {"documents": [{"id":..., "path":..., "title":..., "text":...}, ...]}
    或直接是一个列表。认证走 headers（配置里配）。
    """

    def __init__(self, cfg: SourceConfig, url: str = "", headers: dict | None = None) -> None:
        super().__init__(cfg)
        self.url = url or (str(cfg.path) if cfg.path else "")
        self.headers = headers or cfg.headers or {}

    def load(self) -> Iterator[dict]:
        if not self.url:
            raise ValueError(f"数据源 {self.cfg.id} 未配置 url")
        req = urllib.request.Request(self.url, headers=self.headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"数据源 {self.cfg.id} 返回的不是合法 JSON：{e}") from e
        docs = obj.get("documents", obj) if isinstance(obj, dict) else obj
        if not isinstance(docs, list):
            raise ValueError(f"数据源 {self.cfg.id} 的 JSON 结构无法识别（应为列表或含 documents 的对象）")
        for i, d in enumerate(docs):
            if not isinstance(d, dict):
                continue
            did = str(d.get("id") or d.get("doc_id") or i)
            yield self._doc(did, str(d.get("path") or did), str(d.get("title") or did),
                            str(d.get("text") or ""), **{
                                k: v for k, v in d.items()
                                if k not in ("id", "doc_id", "path", "title", "text")})


def build_adapter(cfg: SourceConfig, security: SecurityConfig | None = None, **kw) -> SourceAdapter:
    """按配置类型造适配器。新增类型就在这里加一个分支。"""
    if cfg.type == "dir":
        return DirSource(cfg, security=security)
    if cfg.type == "sqlite_fts":
        return SqliteFtsSource(cfg, security=security)
    if cfg.type == "http":
        return HttpSource(cfg, **kw)
    raise ValueError(f"不支持的数据源类型：{cfg.type}")
