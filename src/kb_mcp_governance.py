# -*- coding: utf-8 -*-
"""kb_mcp.governance —— 治理层（可选，全部只读）。

把知识库的「台账 / 别名表」两张表读进来，给只读桥补三样本领：
1. **状态提示**：命中或取全文时，附带该资料的 密级 / 状态 / 复核日期 与提示
   （待确认＝未复核；作废＝不作依据；复核超期＝距今天数超过上限）。
2. **别名扩展**：查「干燥箱」时，按别名表把同义词「烘箱」等一并带进检索词。
3. **密级上限过滤**：配置 security_max（如「可共享」）后，超过上限的资料不返回；
   未在台账登记密级的资料按 unlisted_security（默认 deny，宁严勿漏）处理。

零第三方依赖：xlsx 用标准库 zipfile + xml 直接读；csv 用标准库 csv。
配置里不写 governance 段时，本模块不参与，服务行为与旧版一致。
"""
from __future__ import annotations

import csv
import datetime
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .kb_mcp_config import ConfigError, GovernanceConfig


# ================================================================ 读表（xlsx / csv）
def _col_index(cell_ref: str) -> int | None:
    m = re.match(r"([A-Za-z]+)", cell_ref or "")
    if not m:
        return None
    n = 0
    for ch in m.group(1).upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _xml_unescape(s: str) -> str:
    import html
    return html.unescape(s)


def _read_xlsx_sheets(path: Path) -> dict[str, list[list[str]]]:
    """用标准库读 xlsx：返回 {表名: 行列表}，每行是按列号对齐的字符串列表。"""
    from .kb_mcp_sources import _excel_serial_to_date, _xlsx_date_styles  # 复用已有日期处理

    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            xml = z.read("xl/sharedStrings.xml").decode("utf-8", errors="ignore")
            for si in re.findall(r"<si>(.*?)</si>", xml, re.S):
                si = re.sub(r"<rPh\b.*?</rPh>", "", si, flags=re.S)  # 去掉拼音注音
                shared.append(_xml_unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
        date_styles = _xlsx_date_styles(z, names)

        # 表名 → 工作表文件路径
        rel_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8", errors="ignore")
            for tag in re.findall(r"<Relationship\b[^>]*/>", rels):
                rid = re.search(r'Id="([^"]+)"', tag)
                tgt = re.search(r'Target="([^"]+)"', tag)
                if rid and tgt:
                    t = tgt.group(1).lstrip("/")
                    if not t.startswith("xl/"):
                        t = "xl/" + t
                    rel_map[rid.group(1)] = t
        sheet_files: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            wbx = z.read("xl/workbook.xml").decode("utf-8", errors="ignore")
            for tag in re.findall(r"<sheet\b[^>]*/>", wbx):
                nm = re.search(r'name="([^"]*)"', tag)
                rid = re.search(r'r:id="([^"]+)"', tag)
                if nm and rid and rel_map.get(rid.group(1)) in names:
                    sheet_files.append((_xml_unescape(nm.group(1)), rel_map[rid.group(1)]))
        if not sheet_files:
            for i, n in enumerate(sorted(x for x in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", x))):
                sheet_files.append((f"Sheet{i + 1}", n))

        result: dict[str, list[list[str]]] = {}
        for sname, fn in sheet_files:
            xml = z.read(fn).decode("utf-8", errors="ignore")
            rows: list[list[str]] = []
            for row_body in re.findall(r"<row\b[^>]*>(.*?)</row>", xml, re.S):
                cells: dict[int, str] = {}
                pos = 0
                for attrs, body in re.findall(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", row_body, re.S):
                    ref = re.search(r'\br="([A-Za-z]+\d+)"', attrs)
                    ci = _col_index(ref.group(1)) if ref else None
                    if ci is None:
                        ci = pos
                    pos = ci + 1
                    t = re.search(r't="([^"]+)"', attrs)
                    ctype = t.group(1) if t else ""
                    s = re.search(r'\bs="(\d+)"', attrs)
                    style_idx = int(s.group(1)) if s else -1
                    if ctype == "inlineStr":
                        is_body = re.search(r"<is>(.*?)</is>", body or "", re.S)
                        val = _xml_unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", is_body.group(1), re.S))) if is_body else ""
                    else:
                        v = re.search(r"<v>(.*?)</v>", body or "", re.S)
                        if not v:
                            continue
                        val = _xml_unescape(v.group(1))
                        if ctype == "s":
                            try:
                                val = shared[int(val)]
                            except (ValueError, IndexError):
                                continue
                        elif ctype not in ("str", "d") and style_idx in date_styles:
                            val = _excel_serial_to_date(val)
                    cells[ci] = val.strip()
                if cells:
                    width = max(cells) + 1
                    rows.append([cells.get(i, "") for i in range(width)])
            result[sname] = rows
    return result


def _read_csv_rows(path: Path) -> list[list[str]]:
    data = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = data.decode("utf-8", errors="replace")
    return [row for row in csv.reader(text.splitlines()) if any(c.strip() for c in row)]


def read_table(path: Path, sheet: str = "") -> list[list[str]]:
    """读一张表：xlsx 按 sheet 名取（空或找不到则取第一张有内容的表），csv 直接读。"""
    if path.suffix.lower() == ".csv":
        return _read_csv_rows(path)
    sheets = _read_xlsx_sheets(path)
    if sheet:
        if sheet not in sheets:
            raise ConfigError(f"表「{sheet}」不在文件 {path.name} 里，现有表：{' / '.join(sheets)}")
        return sheets[sheet]
    for rows in sheets.values():
        if rows:
            return rows
    return []


def _find_header(rows: list[list[str]], required: list[str], scan: int = 12) -> tuple[int, dict[str, int]]:
    """在前 scan 行里找表头：所有 required 列都出现的第一行。返回 (行下标, {列名: 列号})。"""
    for i, row in enumerate(rows[:scan]):
        colmap = {str(c).strip(): j for j, c in enumerate(row) if str(c).strip()}
        if all(r in colmap for r in required):
            return i, colmap
    return -1, {}


# ================================================================ 台账与别名表
@dataclass
class LedgerEntry:
    path: str = ""
    security: str = ""
    status: str = ""
    review: str = ""
    extra: dict = field(default_factory=dict)


def _norm_path(p: str) -> str:
    s = str(p or "").strip().replace("\\", "/").lower()
    while s.startswith("./"):
        s = s[2:]
    return s.strip("/")


def _parse_date(s: str) -> datetime.date | None:
    m = re.match(r"^\s*(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(s or ""))
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


class Ledger:
    """资料总索引台账（只读）。按路径匹配资料行，给状态提示、做密级过滤。"""

    def __init__(self, path: Path, sheet: str, columns: dict, security_max: str,
                 security_levels: tuple[str, ...], unlisted: str, review_max_days: int) -> None:
        self.path = path
        self.security_max = security_max
        self.security_levels = security_levels
        self.unlisted = unlisted
        self.review_max_days = review_max_days
        rows = read_table(path, sheet)
        if not rows:
            raise ConfigError(f"台账文件是空的：{path}")
        hi, colmap = _find_header(rows, [columns["path"]])
        if hi < 0:
            raise ConfigError(
                f"台账 {path.name} 里找不到表头列「{columns['path']}」（前 12 行逐行找过）")
        # 可选列：有就用，没有就留空
        c_path = colmap[columns["path"]]
        c_sec = colmap.get(columns.get("security", ""), None)
        c_st = colmap.get(columns.get("status", ""), None)
        c_rv = colmap.get(columns.get("review", ""), None)
        self.entries: dict[str, LedgerEntry] = {}
        self.row_count = 0
        self.status_counts: dict[str, int] = {}
        for row in rows[hi + 1:]:
            def cell(ci):
                return str(row[ci]).strip() if ci is not None and ci < len(row) else ""
            p = cell(c_path)
            if not p:
                continue
            self.row_count += 1
            e = LedgerEntry(path=p, security=cell(c_sec), status=cell(c_st), review=cell(c_rv))
            key = _norm_path(p)
            old = self.entries.get(key)
            # 同一路径多行时：现行优先；其余保留先出现的
            if old is None or (old.status != "现行" and e.status == "现行"):
                self.entries[key] = e
        for e in self.entries.values():
            st = e.status or "待确认"
            self.status_counts[st] = self.status_counts.get(st, 0) + 1
        self.allowed_levels = (security_levels[:security_levels.index(security_max) + 1]
                               if security_max else ())
        # 按“文件名”给台账建索引并缓存查询结果：大台账（几万行）× 全库统计时不至于又慢又卡
        self._by_name: dict[str, list[str]] = {}
        for key in self.entries:
            name = key.rsplit("/", 1)[-1]
            self._by_name.setdefault(name, []).append(key)
        self._cache: dict[str, LedgerEntry | None] = {}

    # ---------- 匹配 ----------
    def lookup(self, doc_path: str) -> LedgerEntry | None:
        p = _norm_path(doc_path)
        if not p:
            return None
        e = self.entries.get(p)
        if e is not None:
            return e
        if p in self._cache:
            return self._cache[p]
        found: LedgerEntry | None = None
        # 台账里写的是全路径、文档给的是相对路径（或反过来）：同文件名的行里按路径边界后缀匹配
        for k in self._by_name.get(p.rsplit("/", 1)[-1], ()):
            if k.endswith("/" + p) or p.endswith("/" + k):
                found = self.entries[k]
                break
        self._cache[p] = found
        return found

    # ---------- 密级过滤 ----------
    def level_allowed(self, level: str) -> bool:
        return level in self.allowed_levels

    def check_doc(self, doc_path: str) -> tuple[bool, LedgerEntry | None, str]:
        """返回 (是否放行, 台账行, 拒绝原因)。没配 security_max 时一律放行。"""
        entry = self.lookup(doc_path)
        if not self.security_max:
            return True, entry, ""
        if entry is None:
            if self.unlisted == "allow":
                return True, None, ""
            return False, None, "未在台账登记密级（按宁严勿漏策略不返回）"
        lvl = entry.security
        if not lvl:
            return False, entry, "台账中密级为空（按未确认不返回）"
        if not self.level_allowed(lvl):
            return False, entry, f"密级「{lvl}」超过上限「{self.security_max}」"
        return True, entry, ""

    # ---------- 状态提示 ----------
    def annotate(self, entry: LedgerEntry | None, today: datetime.date | None = None) -> dict:
        today = today or datetime.date.today()
        if entry is None:
            return {"密级": "", "状态": "未登记", "复核日期": "",
                    "提示": ["台账未登记（状态未复核）"]}
        status = entry.status or "待确认"
        tips: list[str] = []
        if status == "作废":
            tips.append("此件已作废，仅供追溯，不作依据")
        elif status == "待确认" or not entry.status:
            tips.append("状态未复核（待确认）")
        d = _parse_date(entry.review)
        if not entry.review:
            tips.append("复核日期未填（未复核）")
        elif d is None:
            tips.append("复核日期看不懂（按未复核处理）")
        elif status != "作废":
            age = (today - d).days
            if age > self.review_max_days:
                tips.append(f"复核已超期（距 {today.isoformat()} 已 {age} 天，超过 {self.review_max_days} 天）")
        return {"密级": entry.security, "状态": status, "复核日期": entry.review, "提示": tips}


@dataclass
class AliasRow:
    row_id: str = ""
    standard: str = ""
    terms: list[str] = field(default_factory=list)


def _split_terms(s: str) -> list[str]:
    out: list[str] = []
    for t in re.split(r"[;；、,，/|\s]+", str(s or "")):
        t = t.strip()
        if t and t not in ("无", "—", "-", "无别名") and t not in out:
            out.append(t)
    return out


class AliasBook:
    """检索关键词别名表（只读）。查询里出现任一别名/标准词，就把同组其余词补进检索。"""

    def __init__(self, path: Path, sheet: str, columns: dict, max_rows: int = 5,
                 max_terms: int = 12) -> None:
        self.path = path
        self.max_rows = max_rows
        self.max_terms = max_terms
        rows = read_table(path, sheet)
        if not rows:
            raise ConfigError(f"别名表是空的：{path}")
        hi, colmap = _find_header(rows, [columns["standard"]])
        if hi < 0:
            raise ConfigError(
                f"别名表 {path.name} 里找不到表头列「{columns['standard']}」（前 12 行逐行找过）")
        c_std = colmap[columns["standard"]]
        c_id = colmap.get(columns.get("id", ""), None)
        c_al = colmap.get(columns.get("aliases", ""), None)
        c_ot = colmap.get(columns.get("other", ""), None)
        self.rows: list[AliasRow] = []
        for row in rows[hi + 1:]:
            def cell(ci):
                return str(row[ci]).strip() if ci is not None and ci < len(row) else ""
            std = cell(c_std)
            if not std:
                continue
            terms = [std] if len(std) >= 2 else []
            for part in (cell(c_al), cell(c_ot)):
                terms.extend(t for t in _split_terms(part) if len(t) >= 2 and t not in terms)
            if terms:
                self.rows.append(AliasRow(row_id=cell(c_id) or std, standard=std, terms=terms))

    def expand(self, query: str) -> tuple[str, dict]:
        """返回 (扩展后的检索词, 扩展说明)。没有命中别名时原样返回并给空说明。"""
        q = (query or "").strip()
        qlow = q.lower()
        ids: list[str] = []
        added: list[str] = []
        for r in self.rows:
            if len(ids) >= self.max_rows:
                break
            if any(t.lower() in qlow for t in r.terms):
                ids.append(r.row_id)
                for t in r.terms:
                    if t.lower() not in qlow and t not in added:
                        added.append(t)
        added = added[:self.max_terms]
        if not added:
            return q, {"命中编号": ids, "补充词": []}
        return q + " " + " ".join(added), {"命中编号": ids, "补充词": added}


# ================================================================ 对外门面
class Governance:
    """治理能力总入口：台账 + 别名表 + 密级上限。"""

    def __init__(self, gcfg: GovernanceConfig) -> None:
        self.cfg = gcfg
        self.ledger: Ledger | None = None
        self.aliases: AliasBook | None = None
        if gcfg.ledger is not None:
            self.ledger = Ledger(
                gcfg.ledger, gcfg.ledger_sheet, gcfg.columns,
                gcfg.security_max, gcfg.security_levels,
                gcfg.unlisted_security, gcfg.review_max_days)
        if gcfg.alias_table is not None:
            self.aliases = AliasBook(gcfg.alias_table, gcfg.alias_sheet, gcfg.alias_columns)

    def expand(self, query: str) -> tuple[str, dict | None]:
        if self.aliases is None:
            return query, None
        expanded, info = self.aliases.expand(query)
        return expanded, info

    def check(self, doc_path: str) -> tuple[bool, LedgerEntry | None, str]:
        if self.ledger is not None:
            return self.ledger.check_doc(doc_path)
        if self.cfg.security_max:
            # 配了密级上限却没配台账：全部按 unlisted 策略办
            if self.cfg.unlisted_security == "allow":
                return True, None, ""
            return False, None, "未配置台账，无法核对密级（按宁严勿漏策略不返回）"
        return True, None, ""

    def annotate(self, doc_path: str, today: datetime.date | None = None) -> dict:
        entry = self.ledger.lookup(doc_path) if self.ledger is not None else None
        if self.ledger is not None:
            return self.ledger.annotate(entry, today)
        return {"密级": "", "状态": "未配置台账", "复核日期": "", "提示": []}

    def summary(self) -> dict:
        out: dict[str, Any] = {
            "台账": str(self.cfg.ledger) if self.cfg.ledger else "未配置",
            "别名表": str(self.cfg.alias_table) if self.cfg.alias_table else "未配置",
            "密级上限": self.cfg.security_max or "未限制",
            "未登记密级资料": self.cfg.unlisted_security if self.cfg.security_max else "不适用",
        }
        if self.ledger is not None:
            out["台账行数"] = self.ledger.row_count
            out["台账状态分布"] = self.ledger.status_counts
        if self.aliases is not None:
            out["别名条数"] = len(self.aliases.rows)
        return out