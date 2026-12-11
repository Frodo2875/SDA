<p align="center">
  <img src="Logo/Student_Document_Agent.png" width="150" alt="Student Document Agent Logo">
</p>

<h1 align="center">Student Document Agent</h1>

<p align="center">从材料问答、规则判断到研究报告，让工具执行有边界，让结果有来源。</p>

SDA 是面向学生材料的文档研究 Agent。它将文件发现、表格 Schema 检查、工具计算、本地与网页检索，以及确认后的报告交付组织成一个可操作的工作空间。

例如，用户只需问“判断 S001 是否符合一等奖学金资格”，Agent 会发现材料、读取真实表格结构、查询成绩与科研、检索评审规则，再由 Python 工具完成判断。缺材料时说明缺失，重名时要求澄清，文件修改须先预览并由用户确认。

**技术栈：** Python · FastAPI · Pydantic · SQLite · Streamlit · Function Calling · RAG · Tavily

**V7 验收（2026-10-19）：** 852 项自动化测试通过，14 项真实 API 场景通过，22 个真实浏览器检查点通过。[查看方法与边界](docs/VALIDATION.md)

**知识库扩展（2026-12-03）：** 876 项自动化测试通过；新增 XML、JSONL / NDJSON、TSV；提供 11 份非奖学金校园材料及两套完整 UCI 数据集的下载、适配与验证脚本。新增知识库文本块统计和库内检索入口。[容量测试](docs/KNOWLEDGE_CAPACITY.md) · [材料与格式](docs/MATERIAL_SUPPORT.md) · [数据集与适配](docs/TEST_DATASETS.md)

可按需为知识库启用 BGE-M3 跨语言检索。模型与向量索引均保存在本地，复用原有关键词索引及原文引用。[配置与复测](docs/BGE_M3_RETRIEVAL.md)

**证据核验（2026-12-04）：** 明确的数值范围问题会核对原文，必要时在原范围内补查一次。884 项自动化测试通过。三张完整 UCI 表的 16 项统计与凭证核对通过，DSPy 范围专项通过 12/12 题。[公开评测摘要](docs/benchmarks/public_summary.json) · [DSPy 复测方法](evals/README.md#dspy-证据核验评测)

**知识库多轮对话实测（2026-12-11）**。SDA 按知识库会话绑定经工具核验的学号，并在证据覆盖或重复检索无进展时收敛。使用真实 DeepSeek API、本地 BGE-M3 和同一批 7 份合成材料（13 题、17 轮）复测，完整 Wiki 模式的多轮消歧从 **0/3 提升到 3/3**，触发 Token 预算压缩的请求从 **27 次降到 4 次**，平均查询延迟从 **6.14 秒降到 4.82 秒**。延迟按对话轮次计算，Wiki 冷编译单独计量。 [实测报告](evals/results/wiki_ablation_followups/wiki_ablation.md) · [逐题 JSON](evals/results/wiki_ablation_followups/wiki_ablation.json) · [复现方法](evals/README.md#rag-与-wiki-实验消融)

## 项目亮点

| 能力 | 实现方式 |
| --- | --- |
| 自然语言驱动工具执行 | 通过 Function Calling 调用白名单工具，以 Pydantic 校验参数；奖学金工作流显式允许有预算的文件发现与 Schema 检查 |
| 计算与规则判断可复查 | 筛选、聚合和资格判断由 Python 执行；聚合记录计算方式、筛选条件、贡献单元格与证据 ID |
| 本地与公开来源联合研究 | 支持本地文档、Tavily 搜索和指定 URL；来源路由与执行器共同限制工具范围，明确“不联网”时仅允许本地工具 |
| 长任务可恢复 | SQLite 持久化任务状态、工具结果与检查点，支持异步研究、取消、重试、恢复及 Trace 查看 |
| 交付需要用户确认 | 报告草稿可导出 Word / Markdown；写入先展示预览，确认后执行，Word 支持版本快照与恢复 |

### 实际界面

以下均为真实前后端与模型验收截图，使用合成材料，不含真实学生资料或认证信息。

**自然语言资格判断：用户不提供文件 ID、字段或工具调用步骤，Agent 自行完成材料发现与规则判断。**

![合成学生材料的自然语言资格判断](docs/images/scholarship-workflow.png)

**表格聚合与来源定位：计算结果关联实际参与计算的单元格，并展示筛选条件。**

![表格聚合、计算条件与原始单元格定位](docs/images/aggregation-evidence.png)

## 工作流程

```mermaid
flowchart TD
    U[用户问题与材料] --> UI[Streamlit 工作空间]
    UI --> A[Agent：来源路由与工具调用]
    A --> D[文件发现与 Schema 检查]
    D --> P[白名单 Python 工具：查询、计算、规则判断]
    A --> L[本地文档检索]
    A --> W[Tavily 搜索 / 指定 URL]
    P --> E[统一证据与来源定位]
    L --> E
    W --> E
    E --> Q[证据质量检查与告警]
    Q --> O[回答 / 研究结果 / 报告草稿]
    O --> C[预览与用户确认]
    C --> V[导出、版本快照与 Word 恢复]
    A -.复杂研究任务.-> T[异步任务、检查点与 Trace]
```

系统复用文档解析、检索、Agent Runtime 和证据结构。普通问答、深度研究、报告生成对应不同交互入口，复用后端能力。

## 能力与技术实现

- **文档处理**：支持 PDF、Word、Excel、PowerPoint、Markdown、TXT、JSON / JSONL / NDJSON、XML、CSV / TSV 和图片；保留页码、段落、行号、JSON 路径、XML 路径、Sheet、Cell 等定位信息，并具备 OCR 处理路径。
- **表格工具**：读取真实 Schema，通过结构化参数完成筛选、排序、分组和聚合，不执行模型生成的 SQL / Python 表达式。
- **本地检索**：关键词与向量结果融合，使用 RRF 与重排；默认本地特征哈希向量在索引时持久化，检索分批读取并保留 Top-N，避免每次构建全量稠密向量。默认重排是确定性规则，预留可替换接口。
- **Web 检索**：通过 Tavily 查询公开资料，或直接读取指定 URL；网页内容按不可信数据处理，URL 获取包含 SSRF 防护。
- **证据与任务**：Unified Evidence 4.0 关联本地与网页来源；任务保存实际工具调用、阶段和检查点，支持恢复后继续执行。
- **前后端**：FastAPI 提供 API，SQLite 保存任务、证据与版本元数据，Streamlit 提供知识库、聊天、研究任务、报告中心和系统状态页面。

## 快速开始

### 1. 安装

需要 Python 3.10+，以及支持工具调用的 OpenAI-compatible Chat Completions API。仅在需要联网搜索时配置 Tavily。

```bash
git clone https://github.com/Frodo2875/SDA.git
cd SDA
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Windows 使用 `.venv\Scripts\Activate.ps1` 激活环境。

### 2. 配置

```bash
cp .env.example .env
```

在本地 `.env` 中填写：

```dotenv
LLM_API_KEY=
LLM_BASE_URL=
LLM_MODEL=

# 可选：Tavily Web Search
WEB_SEARCH_PROVIDER=tavily
TAVILY_API_KEY=
TAVILY_BASE_URL=https://api.tavily.com
WEB_SEARCH_TIMEOUT_SECONDS=8
WEB_SEARCH_DEFAULT_TOP_K=5
```

模型与搜索配置仅保存在本地。仓库只提供不含认证值的 `.env.example`。

### 3. 启动前后端

```bash
python -m uvicorn backend.main:app --reload --port 8000
```

另开终端：

```bash
source .venv/bin/activate
python -m streamlit run frontend/app.py
```

访问前端 <http://127.0.0.1:8501>；API 文档位于 <http://127.0.0.1:8000/docs>。前端默认连接本机 8000 端口，可通过 `BACKEND_BASE_URL` 覆盖。

### 4. 使用

1. 创建知识库，上传材料并查看解析、索引状态。
2. 进入聊天，选择普通问答、深度研究或报告生成。
3. 查看回答与参考资料，按需打开原文或研究任务详情。
4. 在报告中心预览草稿，确认后导出 Word / Markdown。
5. 长任务可查看 Trace，执行取消、重试或恢复。

仓库内四份示例材料由 `scripts/generate_test_data.py` 生成，全部为虚构数据。学生身份工具沿用 `学生基本信息.xlsx` 等约定文件；前端上传的约定材料也可读取。同名文件不会自动覆盖。

新增的 `examples/student_materials/` 覆盖考勤、活动签到、选课、电子档案、实习申请、问卷、简历、通知和研究报告，全部为合成数据。通过正常上传入口导入独立知识库：

```bash
python scripts/generate_student_materials.py --import-kb '校园事务演示库（合成）'
```

该命令保留已有材料，同名不同内容时停止。知识库详情页显示可检索文本块数量；「检索本知识库」仅查询该库文本资料，表格仍通过聊天的 Schema / 查询 / 聚合工具处理。API 可使用 `POST /api/knowledge-bases/{id}/search`，或为 `retrieve_document` 提供 `scope.knowledge_base_id`。这不等同于多用户访问控制。

### 跨文档 Wiki

在知识库详情的「跨文档 Wiki」中启用。SDA 将已索引的文档正文交给现有模型配置异步编译，先按单文档提取带原文摘录的事实，再按库合并实体与主题。相同内容和解析结果复用 SQLite 提取缓存。页面从 `data/wiki/<库 ID>/revisions/<版本 ID>/` 发布，原文件不参与编辑。可移出知识库来停止检索，并保留其它库的资料。Word 上传原件的确认编辑生成可下载副本。

从该知识库新建聊天后，带明确库范围的综合问题会先查已发布 Wiki，再按需检索原文。单条政策核对、表格计算和未绑定库的会话走现有链路。库内容变更后，编译期间回退原文。每次模型调用最多传递 8 条 Wiki 声明及短原文摘录，完整证据仍可通过 `evidence_id` 定位。状态与健康检查可使用 `GET /api/knowledge-bases/{id}/wiki` 和 `GET /api/knowledge-bases/{id}/wiki/lint`。 [编译规范](backend/wiki/SCHEMA.md)

### 模型上下文预算

每次调用前统计实际发送的消息和工具 Schema，并为回复预留空间。可以用 `SDA_MODEL_CONTEXT_LIMIT` 设置部署模型的总窗口，用 `SDA_RESERVED_OUTPUT_TOKENS` 设置输出预留和生成上限。多模型部署可用 `SDA_MODEL_CONTEXT_LIMITS` 配置 JSON 映射，支持模型名、`服务主机名/模型名`、`服务主机名/*` 和 `*`。默认总窗口为 32,768，默认输出预留总窗口的四分之一且最多 8,192 Token。可选 `SDA_TOKENIZER_PATH` 指定本机对应模型的 tokenizer JSON。默认使用保守离线估算并留出协议开销和安全余量。

接近上限时，SDA 优先压缩较早的工具消息，再收紧会话摘要与较早问答，最后缩短当前摘录。工具调用协议、原始问题和引用 ID 保留。压缩作用于发送给模型的消息，完整工具结果和证据可从后端回查。仍超出预算时，该次请求在本地返回 `context_budget_exceeded`，Trace 记录估算值、输入预算、输出预留和压缩次数。

## 测试与验证

```bash
pytest -q
```

| 验证类型 | 日期 | 结果 | 含义 |
| --- | --- | --- | --- |
| pytest 回归 | 2026-12-11 | **928 passed** | 参数、工具、证据、知识库多轮对话、工作流、API 和前端等回归 |
| 真实 API 专项 | 2026-10-19 | 14 / 14 | 实际模型、多格式问答、聚合、Tavily、跨来源研究与 URL 获取 |
| 真实浏览器验收 | 2026-10-19 | 22 / 22 检查点 | 冷启动资格判断、来源定位、研究、审批下载与 Word 恢复等实际交互 |

真实验证没有替换模型回答或搜索结果。自动化回归中包含固定适配器；这些数字不代表生产准确率。[验证详情与复现方式](docs/VALIDATION.md)

## 安全与能力边界

- 上传文件、OCR 与网页正文均是不可信数据，不能改变工具权限或代替用户确认。
- 以工具白名单、参数 Schema、来源范围与工作流依赖共同约束执行。
- 写入、删除、撤销和恢复须经过用户确认；模型不能调用确认接口自行批准。
- API Key、环境文件、数据库、运行日志、上传材料、版本文件和完整本地验收记录不纳入新提交。
- **证据质量检查仍是告警机制**，不保证逐句事实正确，也尚未形成覆盖全部研究任务的自动补检索闭环。
- **默认面向本地单用户运行**。库内检索入口和显式 `knowledge_base_id` 范围支持按库检索；普通聊天、研究和其他工具仍可能使用其他库的资料，尚无多用户权限控制。聊天历史主要保存在浏览器会话。
- 不支持任意 PDF / Excel 原文编辑或任意 Word 原文覆盖；Markdown 导出与 Word 版本恢复的能力不同。

公开部署需另行配置身份认证、访问控制、HTTPS、上传容量限制与备份。OCR、视觉处理及复杂业务的实际效果应另行评估，不能由本轮合成材料验收推断。

## 项目结构

```text
backend/
├── agent.py          # 受控工具调用与回答流程
├── runtime/          # 工作流、异步任务、重试与恢复
├── services/         # 文档、检索、证据、审批与报告
└── tools/            # 白名单查询、计算与规则工具
frontend/             # Streamlit 页面、组件与 API Client
tests/                # 单元、集成、前端与真实浏览器验收
evals/                # 固定评估案例与指标契约
scripts/              # 合成材料生成、隔离验收服务
docs/                 # 架构、公开验证摘要与界面截图
```

当前代码为 V7 基础上的可靠性修复；`v7-final-stable` 是历史冻结标签，不包含本次修复。

- [公开验证记录](docs/VALIDATION.md)
- [V7 架构与既有限制](docs/V7_FINAL_ARCHITECTURE.md)
- [聊天文档操作与确认机制](docs/CHAT_DOCUMENT_ACTIONS.md)
