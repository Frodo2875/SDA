# Evaluation fixtures

该目录保存固定评估输入、验收预期和评测脚本。

- `agent_cases.json`：自然语言任务、期望 Tool、Evidence 模式、状态和人工复核标记。
- `coverage_manifest.json`：U/R/P/D/W/B/E 编号到 pytest 用例的固定映射。
- `metric_definitions.json`：指标分子、分母和适用范围定义。
- `manual_review.json`：无法通过稳定断言判断的自然语言复核项。

自然语言内容不以固定答案做 100% 字符串匹配；自动化只判断 Tool、状态、Evidence、审批和安全约束。

## V3.10 Trace Evaluation

- `v3_10_cases.json`：Tool 耗时、Retrieval、Workflow、Token/Cost 和评估比率案例。
- `v3_10_results.json`：案例总数、成功数、失败数、成功率和错误率。

成功率定义为 `successful_cases / total_cases`，错误率定义为
`failed_cases / total_cases`。Token 仅使用模型 API 返回的 usage；Cost 仅使用显式配置的
USD/1M tokens 单价，未配置时为 0。

## V3 Final Evaluation

- `v3_final_manifest.json`：OCR、Table、Retrieval、Evidence、Workflow、Async 与
  Safety 固定验收数据集；每项只引用真实 pytest 节点。
- `run_v3_final_evaluation.py`：逐指标执行 Manifest，以本次 JUnit 结果计算分子、分母、
  成功率、平均延迟和 P95；同时通过隔离数据库运行固定 Trace workload 统计 Tool/LLM
  调用次数。
- `v3_requirement_traceability.json`：F01-F12、O01-O10、R201-R210、WF01-WF10、
  S01-S10 到既有测试的机器可读映射。
- `run_v3_requirement_tests.py`：按正式类别去重并执行映射中的真实测试。
- `v3_final_results.json`：V3.22 本次实际运行结果快照，不作为后续运行的预设期待值。

运行命令：

```bash
python evals/run_v3_final_evaluation.py
python evals/run_v3_requirement_tests.py
```

这里的 accuracy/rate 分母是 Manifest 中的固定、受控验收案例，不代表开放世界生产数据的
统计精度。自然语言表达质量继续人工复核。Token usage 或价格不可获得时输出
`unavailable`，不以 0 伪装为真实用量或成本。

## V4 Evaluation 2.0

- `v4_evaluation_dataset.json`：17 个全虚构固定材料规范；二进制材料由测试在临时目录生成。
- `v4_final_manifest.json`：视觉、手写、KIE、表格、Evidence、General、Domain、Agentic
  Retrieval 与 Safety 指标到真实 pytest 节点的映射。
- `v4_demo_manifest.json`：Demo A/B/C 的可重复自动验收链路。
- `run_v4_final_evaluation.py`：以本次 JUnit 结果计算 rate、平均/P95 延迟；通过生产控制层
  实测检索轮次、停止原因和 Trace 调用计数。
- `v4_final_results.json`：V4.11 实际运行快照，不是预填目标。

运行：`python evals/run_v4_final_evaluation.py`。所有 usable/accuracy/rate 仅表示固定离线
样本与适配器契约通过率，不代表真实 OCR/手写模型的开放数据准确率；三个手写样本保留人工
复核入口。不可获得的 Token/Cost 明确输出 `unavailable`。

## DSPy 证据核验评测

该脚本通过真实 HTTP 对比原检索与核验检索。正例要求首条证据来自 UCI 字段字典的正确行并能定位原文；核验模式还要求返回准确的上下限。负例要求在当前知识库没有支持材料时不给出证据结论。逐题错误类型写入 JSON。

准备 `small`（仅 `student.txt`）、`mixed`（该字典和完整 `student-mat.jsonl`）与 `scalar_only`（仅 JSONL）三个知识库。字典取自 Student Performance 官方压缩包，混合库和字典库关联同一文件。启用 BGE-M3 并建好索引后，把三个知识库 ID 和 `dictionary` 文件 ID 写入 `fixture.json`。

```bash
python -m pip install -r evals/requirements-dspy.txt
python evals/evaluate_document_verification.py \
  --base-url http://127.0.0.1:8000 --fixture fixture.json --output /tmp/sda-dspy.json
```

## RAG 与 Wiki 实验消融

`wiki_cases.json` 固定了七份合成材料、跨文档综合题、表格统计题、多轮消歧对话和稠密检索探针。`evaluate_wiki.py` 通过真实 Agent 调用配置好的 OpenAI 兼容服务，在三个全新 SQLite 库分别上传、分块和建索引。完整模式执行一次无缓存的 Wiki 编译。证据用现有 HTTP 定位接口逐条核验。生产库和上传目录独立于临时评测库。

| 模式 | 分块 | 召回 | Wiki |
| --- | --- | --- | --- |
| `baseline` | legacy | FTS5 + 本地哈希 RRF | 关闭 |
| `rag` | boundary | FTS5 + 本地哈希 + BGE-M3 三路 RRF | 关闭 |
| `full` | boundary | 同 `rag` | 开启 |

使用现有 `.env` 中的 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL` 及可用的本地 BGE-M3 ONNX 目录。评测使用与在线 Agent 相同的上下文预算配置。

```bash
python evals/evaluate_wiki.py \
  --model-dir data/models/bge-m3-int8-4de1325 \
  --output-dir /tmp/sda-wiki-ablation
```

工作负载按模式、按题顺序执行。`--repeats` 可增加每模式的查询次数，重复轮会使用新会话，但同一模式只编译一次。`--mode` 可重复传入，默认运行三种模式。每完成一种模式即写出 `wiki_ablation.json` 和 `wiki_ablation.md`，JSON 保留逐轮判分、模型实际 usage、工具与路由记录。发生模型请求错误时保留该轮并记为失败，缺失的 usage 记为不可用。

用 `--wiki-routing pre_tuning` 可复现表格聚合路由微调前的三模式对照。默认运行当前路由。可用 `--mode full --case-id S01 --case-id S04 --case-id T01 --case-id T02 --case-id T03 --case-id T04` 实测微调后的两道综合题和四道表格题。聚焦复跑也使用完整语料和全新知识库。

复测知识库身份继承与检索早停可使用 `--compare-with evals/results/wiki_ablation/wiki_ablation.json`。脚本校验两次的题集、模型、召回与预算配置，并在报告中列出多轮消歧、预算压缩、平均和 P95 延迟、工具轮次耗尽的变化。两次表格路由配置有差异时，报告会标明。

冷编译失败时，评测遵循生产队列的重试上限和退避时间，复用已成功的单文档提取缓存。完整模式的编译耗时和 Token 包含本次运行的重试。

答对一题需要每轮满足固定事实和禁止项断言，表格值同时验证最终回答和实际 Python 聚合。`evidence_id` 定位率以实际返回的 ID 为分母，应有来源覆盖率额外记入遗漏。平均和 P95 延迟以聊天轮次为单位，独立证据核验另行执行。阈值探针使用真实 BGE-M3 分数对比正例 Hit@5 和无关查询候选率，用于诊断稠密召回层。
