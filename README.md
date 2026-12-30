# xy-bridge —— 零依赖的知识库 MCP 服务

> 零第三方依赖（需先装 Python 3.10 或以上；仅用 Python 自带功能，不必额外安装任何库）。
> 自带安装器、MCP 协议测试客户端、服务核心及脱敏示例数据。
> 定位：**设备运维，设备管理人员自建知识库的桥梁。**
> 设备运维，设备管理人员自建知识库的桥梁。
> 版本 v1.1.0 ｜ 2026-12-30

---

## 包内有什么

| 路径 | 作用 |
|---|---|
| `scripts/install.py` | **安装器**：查环境、生成各客户端配置片段；`--apply` 可自动写入 WorkBuddy 配置（首次安装直接新建，已有配置先备份再只合并、不覆盖） |
| `scripts/mcp_probe.py` | **测试客户端**：不依赖任何 MCP SDK，直接发 JSON-RPC 验证服务通不通（stdio / http 两种模式） |
| `src/` | 服务核心（配置层 / 检索层 / 数据源层 / 协议层） |
| `config/kb_mcp.yaml` | 配置文件：改这里换知识库，不用改代码；`governance` 段（可选）配台账、别名表和密级上限
| `sample_data/` | 通用脱敏示例数据，供开箱验证；含 `资料总索引示例.xlsx`、`检索关键词别名示例.xlsx` 两张治理示例表 |

---

## 从 GitHub 下载到本机

1. 先装 **Python 3.10 或以上**：到 https://www.python.org/downloads/ 下载安装，安装第一屏务必勾选 **Add Python to PATH**（不勾的话后面命令会提示「不是内部或外部命令」），装完重新打开命令行。
2. 在 GitHub 仓库页点「Code → Download ZIP」，下载后解压到本机任意文件夹（中文名、带空格都支持）；也可以直接用 `git clone` 拉取。
3. 打开命令行：**不要敲 `cd` 路径**——在资源管理器里进到「能看见 `README.md` 的那一层文件夹」，点一下顶部地址栏，输入 `cmd` 后回车，命令行就直接开在这个目录里。

> **中文 Windows 必看**：若命令行或客户端打印中文时报编码错，在「系统属性 → 环境变量 → 用户变量」新增 `PYTHONUTF8=1`，重开命令行即可（新版已做 UTF-8 加固，设上更保险）。
> **开了代理软件 / 公司 VPN 必看**：代理会连带拦住本机地址，请在系统变量加 `NO_PROXY=127.0.0.1,localhost`，或在代理软件里勾选「绕过本地地址 / 局域网」，否则 HTTP 模式连不上本机服务。

---

## 三十秒验证

在刚才打开的命令行里依次粘贴执行：

```bash
python src/kb_mcp_server.py --self-test
python scripts/install.py
python scripts/mcp_probe.py
```

期望结果：
- 自检：`自检结果：13/13 通过`（其中 3 项是治理检查；配置里没写治理段时显示「跳过」，也算通过）
- 安装器：打印 Python 版本、依赖状态和各客户端配置片段（默认不改动任何配置）
- 测试客户端：`探测结果：14/14 通过`

---

## 接入你的 AI 客户端

**方式 A：让安装器帮你配（WorkBuddy）**

```bash
python scripts/install.py --apply
```

然后到连接器管理页 → 右上角「自定义连接器」→ 找到 `xy-bridge` → 点「信任」→ **开新会话**（工具表在会话启动时固定，不会热加载）。

> 其他客户端（Claude Desktop、Cursor 等）按下面方式 B 粘贴配置后，请**重启客户端**，工具表同样只在启动时读取。

**方式 B：手动复制配置片段**

运行 `python scripts/install.py`，它会按你本机实际路径生成可直接粘贴的 JSON 片段，适用于 WorkBuddy、Claude Desktop、Cursor 等标准 MCP 客户端。配置文件位置：WorkBuddy 为 `%USERPROFILE%\.workbuddy\mcp.json`，Claude Desktop 为 `%APPDATA%\Claude\claude_desktop_config.json`，Cursor 为 `~/.cursor/mcp.json`（文件不存在就照格式新建一个，只含 `"mcpServers": {}`）。把片段粘贴进 `"mcpServers"` 对象里即可：条目末尾的逗号按该文件原有格式保留或去掉，不要把 `,` 留在最后一个条目后面，否则会报 `Illegal trailing comma`。

**方式 C：HTTP 模式（供能发 HTTP 请求的客户端）**

```bash
python src/kb_mcp_server.py --mode http --port 18770 --token mysecret123
python scripts/mcp_probe.py --mode http --http http://127.0.0.1:18770/api --token mysecret123
```

口令请用英文或数字（如 `mysecret123`），**不要用中文**——HTTP 请求头不支持中文；请自行换成你自己的口令。口令优先从请求头 `X-KB-Token` 读取，也接受 POST 正文里的 `token` 字段；放在网址里（如 `?token=...`）会被拒绝；默认只监听本机 `127.0.0.1`。不要为了给别的设备访问而改成 `--host 0.0.0.0` 且不设口令，那等于把资料摊在局域网里。

> Windows 命令行里 `curl` 示例的 `\` 续行和单引号不适用；请把 `curl -X POST ...` 写成一行，正文用双引号并把内部双引号转义（`\"`），例如：
> `curl -X POST http://127.0.0.1:18770/api -H "Content-Type: application/json" -H "X-KB-Token: mysecret123" -d "{\"action\":\"kb_search\",\"args\":{\"query\":\"密封\"}}"`

**方式 D：命令行直查（任何能跑命令的 Agent）**

```bash
python src/kb_mcp_server.py --mode cli --action kb_search --query "密封" --top-k 3
python src/kb_mcp_server.py --mode cli --action kb_stats
```

---

## 换成你自己的知识库

编辑 `config/kb_mcp.yaml` 的 `sources` 段，三选一（也可同时配多个）：

```yaml
sources:
  # 本地目录
  - id: my_docs
    type: dir
    path: "D:/你的资料目录"
    include: ["*.md", "*.txt", "*.pdf", "*.docx", "*.xlsx"]

  # 已有的 SQLite FTS5 全文库
  - id: kb_main
    type: sqlite_fts
    path: "D:/你的知识库/全文库.sqlite"

  # 远端接口（认证头按需填写）
  - id: remote
    type: http
    path: "https://api.example.com/docs"
    headers:
      Authorization: "Bearer 你的令牌"
```

同时把 `security.roots` 改成允许读取的目录（本地数据源必须落在这些目录内，否则启动自检会直接报错；这是防越界读取的围栏）。`roots` 留空时会自动取全部数据源路径，非空时新增数据源要同步加进去：

```yaml
security:
  roots:
    - "{ROOT}/sample_data"
    - "D:/你的资料目录"
```

改完跑 `python src/kb_mcp_server.py --self-test` 验证，看到 `自检结果：13/13 通过` 即可。

---

## 治理功能（v1.1.0 新增，全部可选）

不写配置里的 `governance` 段，行为与旧版完全一样。需要时三项可单用、可合用，**都只管“查出来怎么说、给不给”，不改任何文件**：

| 配置项 | 管什么 | 不配时 |
|---|---|---|
| `ledger` 资料总索引台账 | 按路径查台账，给每条检索结果和取全文结果附「治理信息」：密级、状态、复核日期、提示（待确认＝未复核；作废＝不作依据；复核超期；台账未登记） | 不附治理信息 |
| `alias_table` 检索关键词别名表 | 查询里出现别名（如「干燥箱」）时，自动把同组标准词和同义词（如「烘箱、干燥炉、dryer」）补进检索，返回里写明「别名扩展」 | 按原查询词查 |
| `security_max` 密级上限 | 超过上限或未登记密级的资料**不返回**（没登记按「宁严勿漏」默认拦；`unlisted_security: allow` 可改成放行但提示未登记）；取全文被拦时返回错误码 `DENIED_SECURITY` | 不做密级过滤 |

- 台账、别名表都支持 `.xlsx` 和 `.csv`（只读，用 Python 自带功能解析，不需装库）；表头不用在第一行，程序会在前 12 行里自动找列名；列名不一致时改 `columns` / `alias_columns` 即可。
- 台账、别名表文件必须放在 `security.roots` 允许的目录之内，否则启动即报错。`review_max_days` 默认 365 天，复核日期超期只提示、不拦截。
- 包内自带两份脱敏示例（`sample_data/资料总索引示例.xlsx`、`sample_data/检索关键词别名示例.xlsx`），`config/kb_mcp.yaml` 已默认接上，可直接跑自检验证：示例里「检修工单.json」是受控级，默认上限「可共享」下检索不会带出、取全文会被拒。
- 换成自己的台账：把 `ledger`、`alias_table` 改成自己文件的路径，按实际表头核对 `columns` 和 `alias_columns`（缺哪列就删掉那行的列名，该项自动跳过）。用真实大台账（26924 行）实测装载约 4 秒，单次查询匹配约 0.01 秒（本机测试）。

---
注意：`scripts/mcp_probe.py` 只检查接口能否正常应答，检索词从当前配置的数据源里动态挑，不依赖包内示例词；换成自己的知识库后再跑它仍应报 `14/14 通过`。若某一项不通过，看输出里 `[FAIL]` 那一行即可；需要看服务端详细协议交互时，给服务端启动参数加 `--verbose`（探测脚本本身没有 `--verbose`）。

---

## 五个工具（v1.1.0 起返回带治理信息）

| 工具 | 用途 | 必填参数 |
|---|---|---|
| `kb_search` | 检索知识库（BM25 + 精确匹配融合）；返回含「治理信息」，配别名表时含「别名扩展」，配密级上限时自动过滤 | `query` |
| `kb_get_doc` | 取某篇文档全文；返回含「治理信息」，超密级上限被拦返回 `DENIED_SECURITY` | `doc_id` |
| `kb_list_sources` | 列出已配置数据源 | — |
| `kb_stats` | 库概况；配治理时附「治理」概况（台账行数、状态分布、别名条数、已登记篇数） | — |
| `kb_reload` | 重新装载知识库 | — |

---

## 边界与常见问题

- **只读**：不提供任何写操作；读取范围由 `security.roots` 限定（越界的数据源启动即报错，运行期也会跳过越界文件、快捷方式与目录联接）。治理功能同样只读：台账和别名表只读不写，检索与取全文都受密级上限约束。
- **治理段不配也能用**：`governance` 整段删掉或留空，行为与 v1.0.2 一致；只配其中一两项时，其余项按「未配置」跳过，自检会标「跳过」。
- **零依赖也能跑**：PyYAML、PDF 解析库均为可选，缺失时自动降级（内置 YAML 解析器、PDF 仅留元数据）。向量检索为预留扩展位：需自行注入嵌入函数，若在 `retrieval.scorers` 里加入 `vector` 会明确报错，不会静默跳过。
- **访问留痕**：默认不记日志；如需留痕，在客户端配置的 `args` 末尾加 `"--client", "调用方名字"`，之后每次调用在 `logs/xy-bridge-access.log` 记一行（时间、调用方、动作、耗时、成功与否），不记录检索词和文档正文；命令行直查默认也不写日志。
- **两字中文词**：中文按二元切分，「触媒」「密封」这类两字词可直接命中。
- **首次查询稍慢**：惰性装载，首次查询建索引后缓存；大目录请用 `include` 收窄范围。
- **单文件大小**：单个文件超过 5 MB 时**只读取前 5 MB**，超出部分忽略（上限见 `config/kb_mcp.yaml` 的 `security.max_file_bytes`）；超大台账请拆分或调大上限。
- **探测报 `服务端无响应`**：检查安装器生成的 `command` 是否指向本机 Python、`args` 里的路径是否指向解压后的 `src/kb_mcp_server.py`；需要看详细通信过程可在服务端启动参数加 `--verbose`。
- **配置编码**：`config/kb_mcp.yaml` 请用 UTF-8 保存；若用记事本另存为 ANSI/GBK，启动会明确提示「配置文件不是 UTF-8 编码」。
- **公开仓库前**：`config/kb_mcp.yaml` 里可能写了你本机的真实资料路径，推到公开 GitHub 仓库前请先还原成示例路径，或把个人配置另存为 `config/*.local.yaml` 并加入 `.gitignore`，避免暴露本机目录结构。
