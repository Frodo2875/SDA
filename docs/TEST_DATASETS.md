# SDA 测试数据集与接入方式

核验日期：2026-12-03。优先使用下面两套完整的教育领域表格数据，另用一套文档解析基准检验 OCR、表格和来源位置。公开数据不能替代本仓库的中文校园业务合成案例。

| 数据集 | 完整内容 | SDA 测试用途 | 获取与许可 |
| --- | --- | --- | --- |
| [UCI Student Performance](https://archive.ics.uci.edu/dataset/320/student-performance) | 数学 395 行、葡语 649 行；各 33 个原始字段，包含成绩、缺勤、学习与问卷信息 | CSV 上传、字段发现、缺勤统计、成绩聚合；转换 JSONL 检验半结构化解析 | [完整原始包](https://archive.ics.uci.edu/static/public/320/student+performance.zip)；CC BY 4.0；Cortez，DOI 10.24432/C5TG7T |
| [UCI Predict Students' Dropout and Academic Success](https://archive.ics.uci.edu/dataset/697/predict+students+dropout+and+academic+success) | 4,424 行、36 个特征及 Target；包含入学、课程与两学期学业信息 | 学籍状态分组、选课与成绩统计；较大表格的来源定位 | [完整原始包](https://archive.ics.uci.edu/static/public/697/predict+students+dropout+and+academic+success.zip)；CC BY 4.0；Realinho 等，DOI 10.24432/C5MC89 |
| [OmniDocBench](https://github.com/opendatalab/OmniDocBench) | 约 1.6 千页多语种、多版式文档；包含学术论文、教材、手写内容，附文字、表格、区域及阅读顺序标注 | 图片 OCR、扫描材料、版面定位与表格提取评测 | [完整数据及版本](https://huggingface.co/datasets/opendatalab/OmniDocBench/tree/main)；数据仅限研究、禁止商用；仓库代码的 Apache 2.0 许可不等于数据内容许可 |

OmniDocBench 上游持续更新，页面介绍与数据浏览器的页数可能不同。正式评测应固定下载 revision 和样本清单，不能将不同版本结果直接比较。本次完成来源与适配方式核验，未下载或运行其完整 OCR 评测。SDA 也不承诺公式识别或完整复现官方基准指标。

## 本地完整数据与验证

```bash
python scripts/prepare_public_datasets.py
python scripts/validate_public_datasets.py
```

前一个命令保留两套 UCI 原始 ZIP，并生成完整 CSV、JSONL、答案和 SHA-256 清单，位于 `data/public_datasets/`。下载使用已核验压缩包哈希，源文件变动时停止；重跑可复用缓存，禁止覆盖内容不同的文件。源数据及生成产物按仓库规则留在本地，不加入 Git。

后一个命令在临时数据库中，通过真实上传、Schema、聚合和 Evidence 定位路径核验三张完整表，不连接模型、不修改应用数据库。本次 8 项检查全部通过：

| 表格 | 行数 | 可复核结果 |
| --- | ---: | --- |
| student-mat.csv | 395 | absences 总和 2,255；G3 均值 10.415190 |
| student-por.csv | 649 | absences 总和 2,375；G3 均值 11.906009 |
| dropout/data.csv | 4,424 | Dropout 1,421；Enrolled 794；Graduate 2,209 |

每项计算都校验了聚合来源可以定位。原始与转换文件的 SHA-256 在各数据集的 `manifest.json` 中。统计值见摘要中的 `uci_aggregate_checks`。[公开评测摘要](benchmarks/public_summary.json)

## 通过真实后端与模型复测

2026-12-03 使用 Uvicorn 启动 SDA，经本机 HTTP 上传三张完整 CSV，调用项目配置的 `deepseek-flash` 运行聊天工具。数学表、葡语表和学业状态表的 8 项统计全部与原始 CSV 一致，均打开了至少一处来源凭证。学业状态表的 4,424 行中，Dropout 1,421 行，Enrolled 794 行，Graduate 2,209 行。

首轮葡语表和学业状态表的聚合工具成功，聊天生成返回 HTTP 400。跟踪记录显示，数学表一次聚合问答发给模型的峰值输入达 716,444 tokens。修复后，每次大聚合保留完整统计结果，给模型附带最多 8 条来源样例。完整逐格证据仍保留在工具结果与原文定位接口。三张表复跑均完成，数学表的峰值输入降到 18,019 tokens。

| 上传内容 | 原始记录 | 文本 chunks | 实测 |
| --- | ---: | ---: | --- |
| 数学与葡语 CSV | 395 / 649 | 0 / 0 | 两张表各识别 34 列 |
| 学业状态 CSV | 4,424 | 0 | 识别 38 列 |
| 数学与葡语 JSONL | 395 / 649 | 13,430 / 22,066 | 两份文件的末行 `G3` 均排在首位，分别为 9 和 11 |
| 学业状态 JSONL | 4,424 | 168,112 | 单文件 5,513,772 字符超过 500 万上限，拆为两份各 2,212 行。两份文件的末行 `Target` 均排在首位 |
| UCI 原始字段说明 TXT | — | 38 | 英文查询命中 `G3` 和 `absences`。中文改写未命中英文 `G3` 原文 |

DB 校验通过，实际写入 203,646 条文本块、全文索引与向量。聊天通过检索正确引用字段说明第 36 行，回答 G3 是最终成绩，取值 0–20。[公开评测摘要](benchmarks/public_summary.json)

进一步给单次聚合工具的模型响应 JSON 设置 4 KiB 字节预算。字节数是跨模型的保守估计，实际 token 数取自模型接口。三张完整表重复验证后，8 项统计仍与原始 CSV 一致。数学、葡语和学业状态表的峰值模型输入分别从 18,019、17,937、15,931 tokens 降到 14,618、14,524、7,203 tokens。模型在聚合完成后返回错误时，后端可用已算出的聚合结果显示数值和分组，完整结果、来源仍通过工具调用输出。[公开复测摘要](benchmarks/public_summary.json)

## 文件、表结构与向量分别存在哪里

- **CSV、TSV、XLSX** 的原文件保存在上传目录。SQLite 的 `files`、`table_schemas`、`schema_fields` 保存文件和表结构元数据。单元格值留在源文件，查询时按 Schema 重新读取，用 Python 执行筛选、分组与聚合。此路径不建文本块、FTS 或向量，引用定位到行列或单元格。
- **TXT、PDF 等文档** 的原文件同样保存在上传目录。解析后的正文、文本块和位置元数据写入 `document_chunks`。JSONL 属于半结构化材料，当前复用文档路径，每个叶子字段都可以成为一个文本块，原始行号和 JSON 路径用于回查。
- **关键词分支** 使用 SQLite FTS5 的字符 trigram，即字符 3-gram，以 BM25 排序。**向量分支** 使用英文和数字词元、中文单字与中文双字特征，经 SHA-256 映射到 2,048 个桶并做 L2 归一化。稀疏向量写入 SQLite 的 `document_hash_vectors`，相似度是归一化向量点积，即余弦相似度。两路候选使用 RRF 融合后重排。
- 默认本地哈希检索不使用 BPE 或训练型 embedding。原始测试中，英文 `final year grade` 的首条证据来自哈希向量召回，中文改写未命中。可选 BGE-M3 跨语言召回的配置和测试见 [BGE-M3 检索说明](BGE_M3_RETRIEVAL.md)。

## 适配规则与使用边界

- 原始 UCI 表格使用分号分隔，适配输出统一为 UTF-8、逗号分隔并保留全部原始字段。
- 新增 `record_id` 只是“数据集内行标识”，不是学生身份，不应自动映射成真实学号。两科成绩含重叠学生，不能直接把 395 + 649 当作不重复人数。
- 原始字段的量纲保持不变。例如 G3 使用原数据成绩尺度，不转换为国内百分制，也不据此判断中国学校的奖学金资格。
- 数值统计优先上传完整 CSV。完整 JSONL 用于格式与分块实验；当前 JSON 路径逐叶子建块，4,424 行、38 字段可能产生约 16.8 万 chunks，不适合按“一个文件”估计检索负担。大型表格应走结构化查询。
- 将公开数据的真实统计任务与 `examples/student_materials/` 的考勤、实习、电子档案、简历及通知问答分开评估。后者包含合成政策、日期、同名和重复记录，不能用于实际审批。
- OmniDocBench 接入时上传原始 JPG/PNG 或 PDF，标注 JSON 留在评测侧作为参考答案；不要把答案文件一起加入待评测知识库。可按标注内容比较 OCR 文本、表格和 bbox；不支持的公式等能力单独记录。
