# 本地 BGE-M3 检索

SDA 可在现有全文和哈希检索之外加入 BGE-M3 的跨语言召回。三个分支按名次融合，存在同一文档块时用 `chunk_id` 合并。文档和证据继续使用原有文件 ID、页码、段落、行号与 JSON 路径。CSV、TSV、XLSX 的 Schema 与聚合入口沿用现有实现。

## 启用

可选运行依赖是 `numpy`、`onnxruntime` 和 `tokenizers`，验收使用 ONNX Runtime 1.23.2、tokenizers 0.22.2。模型在本地 CPU 执行，运行时无需发起模型下载或发送检索内容。

```bash
python -m pip install numpy onnxruntime tokenizers
```

从以下任一路径下载指定版本，将文件放到同一目录。项目中的 `data/models/` 已包含在 Git 忽略规则中。

| 版本 | 文件 | 位置 |
| --- | --- | --- |
| BAAI 原始 ONNX | `model.onnx`、`model.onnx_data`、`Constant_7_attr__value`、`tokenizer.json` | [BAAI 固定版本](https://huggingface.co/BAAI/bge-m3/tree/5617a9f61b028005a4858fdac845db406aefb181/onnx) |
| INT8 ONNX 导出 | `sentence_transformers_int8.onnx` 和 BAAI 的 `tokenizer.json` | [Xenova 固定版本](https://huggingface.co/Xenova/bge-m3/blob/4de13258303883538bd53b696b452bf8099f0858/onnx/sentence_transformers_int8.onnx) |

```bash
export SDA_BGE_M3_MODEL_DIR="$PWD/data/models/bge-m3-int8-4de1325/onnx"
python scripts/prepare_bge_m3_index.py
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

可重复运行索引命令补齐新上传或重新解析的文档。对于大库，可用 `--file-id` 多次指定本批目标，逐批启用。没建密集索引的文件继续参与全文和哈希检索。清除 `SDA_BGE_M3_MODEL_DIR` 后重启即恢复原有两路检索。

## 索引与回退

- `document_hash_vectors` 持久化原有 2,048 维稀疏特征。
- `document_dense_vectors` 按 `chunk_id`、模型版本和文本哈希存 1,024 维 Float32 BLOB，每个向量 4,096 字节。原始和 INT8 索引有独立版本键。重建或删除 chunks 时，SQLite 外键同步清除派生行。
- 检索先限制文件、页码和元数据范围，再批量读取密集向量，按余弦打分。模型加载或编码失败时使用原有关键词和哈希结果，并返回 `BGE_M3_UNAVAILABLE`。`semantic_candidate_count` 和 `semantic_score` 用于确认新分支是否命中。
- 建索引和单次查询的性能取决于硬件、文本长度和文档规模。密集分支当前扫描授权范围内的已建向量，旧的哈希容量报告不能直接作为 BGE-M3 的容量承诺。

```bash
python scripts/evaluate_bge_m3.py --model-dir "$SDA_BGE_M3_MODEL_DIR"
```

## 通用稠密向量与分块开关

在启动后端和回填脚本的进程中设置 `SDA_EMBEDDING_PROVIDER`。默认 `auto` 延续原行为，有
`SDA_BGE_M3_MODEL_DIR` 时使用 BGE-M3；`hash` 强制使用全文加本地哈希，`bge_m3` 显式选用已有
本地 BGE-M3，`openai` 使用 OpenAI 兼容的 Embeddings API。

```bash
export SDA_EMBEDDING_PROVIDER=openai
export SDA_EMBEDDING_BASE_URL=http://127.0.0.1:8080/v1
export SDA_EMBEDDING_MODEL=填写服务端部署的模型名
export SDA_EMBEDDING_DIMENSIONS=填写服务端实际返回的向量维度
python scripts/prepare_dense_index.py --file-id "$SDA_FILE_ID"
```

需要认证时通过进程环境提供 `SDA_EMBEDDING_API_KEY`。同名模型更新后可用
`SDA_EMBEDDING_MODEL_REVISION` 区分新旧向量。回填命令可以重复运行，省略 `--file-id`
会处理全部已索引文档。回填向端点发送文档片段，线上检索只发送查询文本。端点不通、响应无效或缺少
匹配的索引时，仍可使用全文和本地哈希召回。通用向量与原有 BGE-M3 向量分别存储。

`SDA_CHUNKER=boundary` 为普通文本 PDF、Word、Markdown、TXT 和演示文稿的长文本块启用
段落、行和句末优先切分。OCR 区域、表格、单元格和半结构化字段继续使用现有切分。默认
`legacy`。已索引文件可通过 `POST /api/files/{file_id}/reindex` 逐个切换。对因切分而更换的
已引用片段，原件 SHA256 仍一致时可通过既有 `evidence_id` 打开原位置。切回 `legacy` 后逐个
重索引即可恢复旧分块，重索引后可再次执行所用向量回填命令。

该命令使用 UCI 原始字段字典和同一批 24 个中英问题比较两种检索方式。报告包括每题首位和前五位命中、原文行以及耗时，测试数据写入临时数据库。

## 实测结果

2026-12-03 使用 SHA-256 校验后的 INT8 导出在本机 CPU 运行，索引 UCI 原始字段说明的 38 个文本块。

| 查询 | 原检索 Hit@1 | 启用 BGE-M3 Hit@1 | 原检索 Hit@5 | 启用 BGE-M3 Hit@5 |
| --- | ---: | ---: | ---: | ---: |
| 中文查英文 | 0/12 | 9/12 | 0/12 | 11/12 |
| 英文查英文 | 12/12 | 12/12 | 12/12 | 12/12 |
| 合计 | 12/24 | 21/24 | 12/24 | 23/24 |

热运行的查询中位数从 6.72 ms 到 30.18 ms。将密集分支的余弦门槛从 0.45 提至 0.50 后，四道无关问题在两种配置下都只有一道返回了证据，正例命中数保持一致。这里的问答集和语料较小，结果不能外推为大规模语料准确率或延迟。

通过实际 HTTP 的库内检索和原文定位接口复核，「期末总成绩的取值范围」首位命中英文字段字典第 36 行。[公开评测摘要](benchmarks/public_summary.json)
