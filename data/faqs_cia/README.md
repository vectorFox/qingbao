# FAQS CIA Dataset

这个目录保存从 [faqs.org CIA Released Documents](http://www.faqs.org/cia/index.html) 抽取并结构化后的数据，目标是直接支持后续的分析、可视化和论文写作。

## 文件说明

- `manifest.json`
  抓取摘要，包括源地址、抓取时间、时间段数量、文档数量、已抓正文数量。
- `periods.json`
  137 个时间段索引页的结构化列表。
- `documents_metadata.jsonl`
  全量文档元数据，推荐用于脚本分析；每行一条 JSON。
- `documents_metadata.csv`
  与 `jsonl` 对应的表格版，适合直接导入 Excel、R、Stata、Tableau。
- `documents/*.json`
  单篇文档的正文文件，字段包含标题、创建时间、发布日期、正文段落数组和全文拼接文本。

## 元数据字段

- `doc_no`: CIA FOIA 文档号
- `title`: 文档标题
- `release_date`: 网站索引页中的 released date，标准化为 `YYYY-MM-DD`
- `release_date_raw`: 原站原始日期文本
- `period_id`: 所属时间段索引编号
- `period_label`: 所属时间段标签
- `mirror_path`: faq.org 镜像相对路径
- `mirror_url`: faq.org 镜像完整链接
- `foia_url`: 对应的 CIA FOIA 原始链接

## 单篇正文字段

- `doc_no`
- `title`
- `release_date`
- `created_date`
- `period_id`
- `period_label`
- `mirror_url`
- `foia_url`
- `ocr_warning`: 是否为 OCR 文本
- `paragraph_count`
- `text`: 用双换行拼接后的全文
- `paragraphs`: 段落数组

## Python 抓取

优先使用 Python 版本：

`[scripts/scrape_faqs_cia.py](C:\Users\FoxNest\Documents\GitHub\qingbao\scripts\scrape_faqs_cia.py)`

依赖文件：

`[requirements.txt](C:\Users\FoxNest\Documents\GitHub\qingbao\requirements.txt)`

Notebook 版本：

`[notebooks/faqs_cia_scraper.ipynb](C:\Users\FoxNest\Documents\GitHub\qingbao\notebooks\faqs_cia_scraper.ipynb)`

该脚本依赖少量常见 Python 包，支持：

- 全量刷新元数据
- 全量或分批抓取正文
- 自动跳过已保存正文
- 请求重试
- 原子写入，避免长跑过程中写坏文件

当前仓库中的优化版本实际使用：

- `requests`
- `beautifulsoup4`
- `lxml`
- `pandas`
- `tqdm`
- `notebook`

安装依赖：

```bash
pip install -r requirements.txt
```

### 只刷新元数据

```bash
python scripts/scrape_faqs_cia.py
```

### 抓取正文样本

```bash
python scripts/scrape_faqs_cia.py --fetch-documents --max-documents 100
```

### 全量抓取正文

```bash
python scripts/scrape_faqs_cia.py --fetch-documents
```

### 仅基于现有元数据继续抓正文

如果你已经有 `documents_metadata.jsonl`，不想每次重复刷新索引：

```bash
python scripts/scrape_faqs_cia.py --fetch-documents --skip-metadata-refresh
```

### 长时间运行建议

- 先运行一次 `python scripts/scrape_faqs_cia.py`，确认元数据正常
- 然后运行 `python scripts/scrape_faqs_cia.py --fetch-documents --skip-metadata-refresh`
- 中断后可以直接重新执行同一条命令，脚本会跳过已经保存的 `documents/<doc_no>.json`
- 默认请求间隔较保守；如果站点稳定，可以自行调 `--delay` 和 `--jitter`

## 使用建议

- 做时间序列分析时，优先使用 `release_date`，并把 `created_date` 作为事件发生时间或原始成文时间的候选字段。
- 做主题模型或实体识别时，建议优先使用 `documents/*.json` 中的 `paragraphs`，比直接处理整段 `text` 更方便清洗。
- 论文写作时，建议引用 `doc_no + title + created_date + foia_url`，便于复核来源。
- 该站点正文是 OCR 结果，存在拼写误差、断词和缺字，严谨分析前最好补一层清洗和纠错。
