# 数据源 Providers 指南

UZI-Skill 采用多数据源 + 自动 failover 架构 (v2.10.3 起)。本文档列出**所有能接入**的 providers 及配置方法。

**默认路径**：沿用既有 A/港/美股行情链；A 股末层还会尝试 provider registry。**v3.10.0** 起，显式配置 K 线 provider 顺序时，正常入口先调用相应市场的 registry，并隔离缓存。诊断工具（在 scripts 目录运行）：
```bash
python -m lib.providers              # 看所有 provider 健康度
python -m lib.providers chain A      # 看 A 股每个维度的优先级链
UZI_PROVIDERS_KLINE=baostock,akshare python -m lib.providers chain A kline
```

## 优先级模型

registry 默认偏好如下（具体 fetcher 的历史接入程度有所不同，并非每个维度都已接到 registry）：

```
主源 akshare (0 key, 默认)
  ↓ 挂了
并行冗余 efinance (0 key, pip install efinance)
  ↓ 挂了
官方 API tushare (需 TUSHARE_TOKEN)
  ↓ 挂了
兜底 baostock (0 key, 已装)
```

可用 `UZI_PROVIDERS_<DIM>` 覆盖单维度优先级，如：
```bash
# 例如 K 线正常入口：先试配置源，再试支持同一参数的内置后备源
export UZI_PROVIDERS_KLINE=wmshare,akshare
```

## 已实现的 Providers

### 🟢 `akshare` · 零配置主源

**状态**: 已随 `requirements.txt` 安装
**特色**: 覆盖最广（A/港/美股 + 基金 + 期货 + 宏观）
**限制**: 爬虫聚合，字段偶有不稳；GFW 代理时挂

### 🟢 `baostock` · 零配置兜底

**状态**: 已随 `requirements.txt` 安装
**特色**: 官方合作，A 股历史财报 + K 线稳定
**限制**: 仅 A 股 · 需要 `login()`

### 🟡 `efinance` · 零 key 并行冗余（推荐装）

**启用**:
```bash
pip install efinance
```

**特色**:
- 内部走东财 + 同花顺 + 新浪聚合爬虫
- 国内网络稳定性 ≥ akshare
- 覆盖 A/港/美股 + ETF + 基金 + 可转债
- 与 akshare 字段格式不同，作为失败冗余

**建议**: akshare 冷启动慢 / 代理不通时，efinance 常能救场

### 🟡 `tushare` · 官方 API（推荐注册）

**启用**:
```bash
# 1. 访问 https://tushare.pro 注册（免费 120 积分）
# 2. 个人中心 → 接口 TOKEN 复制
pip install tushare
export TUSHARE_TOKEN=your_token_here
```

**特色**:
- **字段质量最高** · ISO 清洗流程 · 官方授权
- **财报深度 5-10 年** · 利润表 / 资产负债表 / 现金流 三表齐全
- **机构级衍生数据** · 龙虎榜席位细节 / 北向实时 / 期货逐笔
- **国内网络稳定** · 走 tushare.pro HTTPS（不是 GFW 风险路径）

**限制**: 免费 120 积分够跑 50 次左右；常用接口需 2000+ 分（贡献数据 / 充值）

### 🟡 `wmshare` · 可选行情源（A / HK / US，默认关闭）

感谢 [JerryZhou 的 #135](https://github.com/wbh604/UZI-Skill/pull/135)。Phase 1 仅接 K 线，不接财报、估值、L2、分钟线。官方数据 SDK [v4.60.1 契约](https://github.com/open-winmale/wmshare/tree/v4.60.1)；需自行选择安装，UZI 不会自动安装或自动发送请求。

```bash
# 仅在确认该第三方数据商及其额度机制后主动启用：
pip install wmshare==4.60.1
export UZI_PROVIDERS_KLINE=wmshare,akshare
# 如需自有额度，在本地配置 WMSHARE_CLIENT_ID / WMSHARE_CLIENT_SECRET（不要上传密钥）
# unset UZI_PROVIDERS_KLINE  # 恢复默认路径
```

- 正常 A/港/美股入口优先尝试配置顺序，可用的 `akshare`（三市场）、`baostock` / `tushare`（A 股日线，仅在可用时）作为后备；其它尚未实现同参数方法的 provider 跳过。不会为了补数据静默更换周期或复权口径。若所有兼容源失败，返回数据不可用，而非编造行情。
- 支持日/周/月、前复权/后复权/不复权。A 股成交量从股转手，港美保留股，涨跌幅从小数转百分数；行情源标注在结果中。检查四价、日期、重复项、请求区间，失败继续下一源。
- 用交易周上界估算最多 1000 根/次，超过窗口先回退，不自动分页或静默截断。缺少交易日可能来自休市、停牌、新上市或上游覆盖不足；不会据条数保证历史完整。服务商费用按物化行计；作者报告约 60–75 EC/行，120 根约 7200–9000 EC；实际价格、可用市场、共享匿名额度和限流以服务商为准。禁止把匿名池当不限量全市场抓取。
- 设置、调整或取消 provider 顺序会隔离 API 缓存、重新采集 K 线维度；如果相同配置下改变可用源/凭据，可用 `STOCK_NO_CACHE=1` 配合 `--no-resume` 重新取数。不会存储 API 密钥。
- 本次验证使用离线 mock，未安装 SDK、未调用真实行情或消耗服务商额度。实时覆盖、跨市场数据准确性仍需用户自行核验。

#### `wmshare` Phase 2 · 可选财务 / 估值源（A / HK / US，默认关闭）

在 Phase 1 K 线之外，可按维度单独启用财务与估值；**不设置环境变量时不 import、不调用 wmshare，完全走原路径**。

```bash
export UZI_PROVIDERS_FINANCIALS=wmshare   # 财务（A/HK/US）
export UZI_PROVIDERS_VALUATION=wmshare    # 估值（A/HK/US）
# unset ... 恢复默认路径
```

- **Financials**：调用 `statements.indicators(symbol, years=6, period="annual")`（A/HK/US 宽表），映射到 `fetch_financials` 现有输出合同：`revenue_history` / `net_profit_history`（亿元）、`financial_years`、`roe_history`、`gross_margin_history`、`net_margin_history`、`revenue_growth_yoy`、`net_profit_growth_yoy`、`financial_health`（debt_ratio/current_ratio/roic 等）、`dupont`、`eps`/`bps`/`currency`；若宽表提供 `netCashFlowfromOperatingActivities` 则附 OCF，否则诚实缺失。空结果、非有限值、年度错序或合同不符会抛 `ProviderError` 并回退原 legacy 财务路径，不伪造 0。
- **Valuation**：调用 `indicator.get` 预计算指标 `$PE_TTM_LAST` / `$PB_LAST` / `$PCT_PE_TTM_5Y_LAST` / `$PCT_PB_TTM_5Y_LAST`（A/HK/US），覆盖 `pe` / `pb` / `pe_quantile` / `pb_quantile`；A 股另取 `valuation.hist_stats(sym, "pe", "5y")` 的 series 降采样填充 `pe_history`（≤60 点）；`industry_pe` 与 DCF 仍走 UZI 原逻辑。失败保留 legacy 估值，不清空已有结果。
- **成本提示（2026-12-31 实测估算）**：`statements.indicators` 3 年约 7,525 EC/票（5 年略增）；`indicator.get` ≈ 13 EC/指标（估值 4 项 ≈ 52 EC）；`valuation.hist_stats` 热缓存约 4–200 EC。按需启用，避免全市场批量循环。
- **覆盖限制**：仅 Phase 2 范围（财报核心指标 + 估值），不接财报附注/公告文本/L2/分钟线；A 股 `statements.indicators` 未提供经营现金流字段时 `ocf_*` 缺失；HK/US 部分指标（如 ROIC/OCF）可能缺失，缺则留空或回退 legacy。财务/估值互不影响，可单独开启。

## 未实现但国内能用的 Providers

按 ROI 排，想加随时欢迎 PR：

### 零 key · 开源库

| Provider | pip 包 | 覆盖 | 亮点 |
|---|---|---|---|
| **adata** | `pip install adata` | A 股多源聚合 | 新兴开源，国内稳 |
| **AkTools HTTP** | `pip install aktools` | 同 akshare | HTTP 网关模式，可做远程共享 cache |
| **stockstats** | `pip install stockstats` | 技术指标 | 计算库，不是数据源 |

### 需要账号 · 券商 OpenAPI（免费）

| Provider | 账号条件 | 特色 |
|---|---|---|
| **富途 Futu OpenAPI** | 富途开户 | 港美股 + A 股实时 L2 盘口 |
| **长桥 Longbridge OpenAPI** | 长桥开户 | 港美股 · SDK 免费 |
| **老虎 Tiger API** | 老虎开户 | 美股为主 |
| **华泰 iQuant** | 华泰开户 | A 股量化环境 |

### 需要账号 · 研究平台（免费额度）

| Provider | 免费额度 | 特色 |
|---|---|---|
| **聚宽 JQData** | 100 次/日 | A 股研究，本地跑 |
| **米筐 RiceQuant** | 200 次/日 | 覆盖期货期权 |
| **QuantAxis** | 本地部署 | 量化框架 · 自建数据源 |

### 境外 · 美股专用（代理/VPN 才能用）

| Provider | 免费配额 | 特色 |
|---|---|---|
| **Financial Modeling Prep** | 250 次/日 | 美股 5 年财报 + 隐含 DCF |
| **Alpha Vantage** | 500 次/日 | 美股实时 + 技术指标 + 外汇 |
| **Polygon.io** | 5 次/分钟（历史） | 美股 tick-level |
| **OpenBB Platform** | 自身整合 10+ 源 | Python SDK `openbb` |
| **stooq.com** | 无限（直连 HTTP） | 美股/欧股日级历史 |

### 付费（不默认接，用户有授权时可自接）

Wind / 万得 · Choice · iFinD · Bloomberg · Refinitiv — 价钱不合理

## Health Check

查看当前所有 provider 的可用性：

```bash
cd skills/deep-analysis/scripts
python -c "from lib import providers; import json; print(json.dumps(providers.health_check(), ensure_ascii=False, indent=2))"
```

输出示例：
```json
{
  "akshare":  {"available": true,  "markets": ["A","H","U"], "requires_key": false, "status": "ok"},
  "efinance": {"available": false, "status": "unavailable"},
  "tushare":  {"available": false, "markets": ["A"], "requires_key": true, "status": "unavailable"},
  "baostock": {"available": true,  "markets": ["A"], "requires_key": false, "status": "ok"}
}
```

## 建议配置（国内用户）

**极简**（默认）：
```
akshare + baostock + DDGS
```

**标准**（推荐）：
```bash
pip install efinance
# akshare + efinance + baostock（+ DDGS）
```

**最稳**：
```bash
pip install efinance tushare
export TUSHARE_TOKEN=xxx
# 四层冗余，GFW 挂也能跑
```

**含境外**（需代理）：
```bash
pip install efinance tushare openbb
export TUSHARE_TOKEN=xxx
export FMP_API_KEY=xxx
```
