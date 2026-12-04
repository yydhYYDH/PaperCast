# xhs_eval · 小红书历史论文帖的 Agent 评估

用 **DSH 默认模型 `group/wb-deepseek`** 当评审 Agent，对 PaperCast 已经发到小红书的论文图文做两路打分：

1. **文字评审 Agent**：5 个维度（新颖性 / 吸引力 / 叙事性 / 信息密度 / 可信度），各 1–10 分，加权成文字总分；
2. **图片评审 Agent**：只看**实际发布顺序的前 3 张**（第 1 张是封面），逐张打「美观程度」，
   按位置权重 **0.7 / 0.3 / 0.1**（按实际张数归一化）得到图片分；
3. **综合分** = 文字 0.6 + 图片 0.4（`--text-weight` 可调）。

随后用**只读**方式从本机 xiaohongshu-mcp 抓每篇的点赞 / 收藏 / 评论 / 分享，
计算评分与互动的相关性（Pearson / Spearman / 置换检验 / 年龄校正），输出表格与报告。

`factors.py` 是第二层：评分与互动不相关之后，继续做 **factor mining**——抽 65 个可测因子
（标题/正文/封面视觉/LLM 评分/论文热度/发布时机），按 9 组假设做族内 BH-FDR、max-stat 置换、
多结果一致性检验和 LOOCV，回答「那到底是什么在影响互动」。

> 只读：`GET /api/v1/user/me` + `POST /api/v1/feeds/detail`。
> **不发布、不排期、不点赞、不评论。** 每篇详情会真开一次浏览器，脚本默认按 22 秒/篇节流
> （MCP 预算 30 会话 / 10 分钟，见 `docs/xhs-account-safety.md`）。

## 目录

```
ops/xhs_eval/
├── README.md        # 本文件
├── common.py        # 路径/模型配置、OpenAI 兼容调用、JSON 工具
├── judges.py        # 两个评审 Agent 的 prompt、图片预处理、加权
├── evaluate.py      # 收集历史帖子 → 跑评审 → var/eval/<tag>/scores.json
├── metrics.py       # 只读抓小红书互动 → var/eval/<tag>/metrics.json
├── report.py        # 合并评分与互动 → report.md / table.csv / scatter.svg
└── factors.py       # 互动 factor mining → factors.md / features.csv / factors.json
```

输入（只读）：

- `var/state/hf-daily-job/seen.json`：发帖台账（arXiv id、runId、标题、排期时间）；
- `var/runs/<runId>/publish/xiaohongshu/export/publish_request.json`：**实际发布**的标题/正文/标签/图片顺序。

输出（默认 `var/eval/xhs-YYYYMMDD/`，`var/` 不进 git）：

| 文件 | 内容 |
| --- | --- |
| `scores.json` | 每篇的文字/图片分、维度分、理由、模型原始输出（截断） |
| `metrics.json` | 每篇的点赞/收藏/评论/分享/发布时间 + 未匹配清单 |
| `profile.json` | 账号主页快照（昵称、粉丝、获赞收藏、60 条笔记） |
| `table.csv` | 全量明细表（UTF-8 BOM，Excel 可直接开） |
| `report.md` | 中文报告（方法、总览、相关性、明细、局限） |
| `scatter.svg` | 综合分 vs 点赞 / 收藏两张散点图 |
| `correlation.json` | 机器可读的相关性结果 |
| `factors.md` | factor mining 报告（假设、族检验、稳健性、结论） |
| `features.csv` | 38 篇 × 65 个因子的明细表 |
| `factor_correlations.csv` | 每因子 × 4 结果变量的 ρ / p / BH q |
| `factors.json` | factor mining 的机器可读结果 |

## 用法

```bash
# 0) 只收集、不调模型，先看台账对不对
python3 ops/xhs_eval/evaluate.py --dry-run

# 1) 文字 + 图片评审（并发 4；支持断点续跑，--force 重评）
python3 ops/xhs_eval/evaluate.py --concurrency 4

# 2) 只读抓互动（约 14 分钟；--pace 控制节流，--days 只看最近 N 天）
python3 ops/xhs_eval/metrics.py --pace 22 --days 30

# 3) 汇总 + 相关性 + 报告
python3 ops/xhs_eval/report.py

# 4) factor mining（假设 + 验证；论文热度默认读 var/eval/<tag>/hf_meta.json 缓存）
python3 ops/xhs_eval/factors.py --out var/eval/xhs-20261204
# 可选：重新拉论文热度缓存（只读本机后端 /api/hf-daily）
python3 ops/xhs_eval/factors.py --refresh-hf
```

只想试一两篇：

```bash
python3 ops/xhs_eval/evaluate.py --limit 2
python3 ops/xhs_eval/metrics.py --limit 2 --pace 22
```

## Factor mining（factors.py）

回答的问题不是「评分准不准」，而是「既然评分和互动不相关，那互动到底由什么决定」。

### 9 组假设

| 假设 | 内容 |
| --- | --- |
| H1 曝光主导 | 赞/藏同源；互动由平台分发曝光决定 |
| H2 LLM 评分 | 文字/图片评分越高互动越高 |
| H3 选题 | agent/基准/视频/视觉/LLM 互动不同 |
| H3b 内容类型 | 方法/分析 vs 基准/系统（人工标注，探索） |
| H4 标题 | 数字/问号/反差/长度影响点击 |
| H5 正文结构 | 句子短/数字多/英文多更吃香 |
| H6 封面视觉 | 更亮/更花/更精致点击更高 |
| H7 论文热度 | HF upvotes / 有代码 / freshness 带动互动 |
| H8 发布时机 | 时段/星期/账号阶段影响曝光 |
| H9 可预测性 | 这些因子能不能预测互动（LOOCV） |

### 验证方法

- 每因子 × 4 个结果变量（点赞、收藏、赞+藏、收藏占比）算 Spearman ρ；
- **族内 BH-FDR** 控制多重比较；
- **族内 max-stat 置换**：随机打乱结果变量，看「一族里最强的 |ρ|」是否超出随机水平；
- **多结果一致性**：同一因子是否在多个结果上方向一致（Σρ²，整行置换）；
- **LOOCV**：这些因子对「没见过的新帖」有没有预测力；
- **稳健性**：bootstrap、逐点删除、去掉 Top3/Bottom3、winsorize、偏相关（长度/选题/年龄/封面/类型/HF 热度）。

### 结论（2026-12-04，n=38）

- 点赞与收藏几乎是同一个信号（r=0.94、ρ=0.91），互动高度过度离散（方差/均值=20×），
  **第一因子是平台分发曝光**，不在我们数据里；
- 65 个因子里最强的单因子是「正文句子数 → 收藏」（ρ=-0.47），全因子 max-stat p=0.14；
  按 H5 族内看 p=0.026，控制长度/选题/年龄后仍 ρ≈-0.41，方法类内部 ρ≈-0.57，去离群点也稳；
  但多结果一致性 max-stat p=0.059，**只能算 suggestive 的工作假设**；
- 评分/标题/封面/论文热度/时机：都测不到；HF 论文热度甚至略负（ρ≈-0.19，p≈0.26）；
- 全因子岭回归 LOOCV R² 为负：拿这些因子预测互动不如猜均值。

### 只读与数据来源

- 互动数据来自 `metrics.json`（MCP 只读抓取，未发布/未排期/未互动）；
- 论文热度来自本机 papercast-server 的 `/api/hf-daily?date=`，缓存到 `var/eval/<tag>/hf_meta.json`；
- 不碰 `var/runs` 以外的发布链路，不调用任何写接口。

## 模型配置

默认走 **DSH 自己的 Magpie 网关**（与 DSH 会话里用的 `group/wb-deepseek` 是同一个）：

```
base = http://127.0.0.1:3425/v1
model = group/wb-deepseek
key  = MAGPIE_GATEWAY_KEY（优先环境变量，其次 ~/.dsh/.env）
```

`~/.dsh/.env` 是 DSH 的凭据文件（工作区外），脚本只读不写、不复制进仓库。
本机网关不可用时自动退回 `apps/papercast-server/.env` 的 `LLM_BASE_URL / LLM_MODEL / LLM_API_KEY`
（同一个模型的远端中转）。也可显式覆盖：

```bash
XHS_EVAL_LLM_BASE=... XHS_EVAL_LLM_MODEL=... XHS_EVAL_LLM_KEY=... \
  python3 ops/xhs_eval/evaluate.py
```

## 打分口径

### 文字（5 维，权重和为 1）

| key | 维度 | 权重 | 评什么 |
| --- | --- | --- | --- |
| `novelty` | 新颖性 | 0.25 | 选题/结论的信息增量，是否反直觉；复述摘要要低分 |
| `hook` | 吸引力 | 0.25 | 标题+开头能否让人想点开；有没有具体冲突/数字 |
| `narrative` | 叙事性 | 0.20 | 结构、节奏、起承转合；像讲故事而非堆术语 |
| `density` | 信息密度 | 0.20 | 机制、数字、结论、启示的密度；空话要低分 |
| `credibility` | 可信度 | 0.10 | 表述克制、数字可回溯；夸大/标题党要低分 |

### 图片（只评前 3 张）

- 位置权重：第 1 张 0.7、第 2 张 0.3、第 3 张 0.1，按实际张数归一化
  （3 张时 = 0.636 / 0.273 / 0.091；2 张时 = 0.7 / 0.3；1 张时 = 1.0）；
- 只评「美观程度」：构图/配色/字体排版/留白/清晰度/信息流里的封面吸引力；
- 图片会缩到 720px 宽再送模型，控制 token，保持足够细节。

### 相关性

- **Pearson r**：线性相关；
- **Spearman ρ**：秩相关，对长尾点赞更稳；
- **置换 p**：双侧，打乱互动值 10000 次，看 |ρ| 达到观测值的比例（n 小时比 t 检验稳）；
- **年龄校正 ρ**：评分秩和互动秩分别对「发布天数」秩回归取残差后的 Pearson，
  粗略扣掉「新帖还没攒够赞」的混杂。

## 已知局限

- 样本只有台账里的 39 篇（2026-11-23 ~ 12-03），其中 1 篇主页不可见，实际 n=38；
- 发帖时间集中在 11 天内，点赞/收藏仍在增长，年龄校正只是粗略修正；
- 评委是单次 LLM 打分（temperature=0），同一篇重跑可能有 ±0.5 抖动，分数适合排序而非绝对质量线；
- 图片分只看前 3 张（封面 + 2 张内页），不是整组 12 张的平均；
- 互动数据是抓取时点快照。

## 与其它模块的边界

- 不碰 `apps/papercast-server` 的运行逻辑，只读 run 产物；
- 不接发布链路，不写 `publish/`；
- MCP 只调两条只读路由，遵守 `docs/xhs-account-safety.md` 的访问预算；
- 产物全部在 `var/eval/`，不进 git；要复现随时重跑（模型调用有成本）。
