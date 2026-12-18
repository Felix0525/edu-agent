# 工具手册

调用参数以宿主注册的 Schema 为准。按当前疑点选工具。工具返回的候选、结构校验和导出状态用于辅助核查，卷面归属、题意和作答要求由模型依据原图判断。

本手册中的原图均指 `input/image/` 下的定位图。普通模式定位图是试卷，答题卡模式定位图是答题卡。只有定位图参与 `input_images`、所有正式坐标、MinerU、YOLO、候选引用与叠图。

## 工具速查

### 辅助证据

| 要做的事 | 工具 |
|---|---|
| 采集输入图的原图路径、尺寸、OCR 和 YOLO | `collect_input_aux_evidence` |
| 查询指定区域的 OCR、YOLO 和可选裁片 | `read_aux_evidence` |

### 图片

| 要做的事 | 工具 |
|---|---|
| 看原图或裁片，可按需放大 | `read_image` |
| 查阅语义试卷或答案卷，可按需放大 | `read_reference_image` |
| 测量横线、括号、矩形框和单元格，按需看叠图 | `detect_image` |
| 对照草稿作答框与实际卷面 | `mark_and_compare_image` |

### 草稿处理与交付

| 要做的事 | 工具 |
|---|---|
| 首次写入或整体替换草稿 | `write` |
| 修复导致草稿无法解析的 JSON 结构标点 | `edit`（宿主提供时） |
| 修改指定作答字段或补作文主问题缺失的题型 | `patch_draft` |
| 批量移动草稿题目到对应原图 | `move_draft_questions` |
| 校验草稿结构，按需生成叠图 | `validate_draft` |
| 根据草稿和复核记录导出 JSON 与 HTML | `export_final_result` |

## 工具说明

### 通用参数

| 字段 | 类型与约定 |
|---|---|
| `plan` | 题区对象数组，一次 1–32 项。每项至少填 `input_image_index`，可选 `region`。按具体工具填写其余字段。 |
| `plan[].input_image_index` | 必填整数。本次输入图从 1 开始编号，与卷面印刷页码无关。 |
| `plan[].region` | 可选的四个整数 `[x1,y1,x2,y2]`，用对应原图的像素坐标。省略时取整张原图。 |
| `images` | 可选附件类型。支持此字段的工具默认 `both`，也可传 `original`（原图或原始裁片）、`marked`（叠图）、`none`（不附图）。文本与坐标仍会返回。 |
| `max_images` | 可选整数 0–8，默认 4。按附件数量计，原图加叠图可以占两张。实际附件还受宿主体积限制。 |
| `draft` | 草稿 JSON 路径，例如本轮的 `work/draft.json`。`patch_draft` 和 `move_draft_questions` 的目标必须在本轮 `work` 下。 |
| `plan[].grid_step` | 支持时可选，单位为原图像素。默认 0 表示不画坐标网格，开启时须为不小于 20 的整数。 |

实际收到的图片看返回的 `attachment_items` 或附件本身；`unattached_images` 中的路径表示有图但本次未附上。

### 辅助证据

#### `collect_input_aux_evidence`

唯一参数 `input_image_indices` 可省略。传入时是非空、无重复的本轮原图索引数组，按请求顺序返回。例如 `{"input_image_indices":[2]}` 只采集第 2 张原图，传 `{}` 采集全部。每张图返回 `original_image`、尺寸、OCR 和 YOLO 候选或服务状态。辅助服务无结果时，用 `read_image` 核对原图。

工具优先复用有效的辅助证据，空列表也可能是有效结果。YOLO 类别 `0` 为括号，`5` 为短横线。仅答题卡模式可有类别 `6`，其 `answer_sheet_option` 候选（如 `O1-1`）标出一题的整组填涂选项。按原图核对题号、边界和实际作答范围。

#### `read_aux_evidence`

证据区域编号由工具生成，返回字段为 `evidence_id`，以 `E` 开头。补看时传入 `read_aux_evidence.evidence_ids`，在草稿中引用该区域时填入 `region_id`。单个候选框有自己的 `candidate_id`，例如 `U2-3`。

| 参数 | 必填 | 含义 |
|---|---|---|
| `plan` | 与 `evidence_ids` 二选一 | 按图序和可选 `region` 查题区。 |
| `evidence_ids` | 与 `plan` 二选一 | 1–32 个本轮有效的区域编号字符串，每个编号指向已登记的原图区域。 |
| `images`、`max_images` | 否 | 参见通用参数。 |

返回与区域相交的 `ocr_lines`、`candidates` 和可选裁片或叠图。只读本轮已采集的证据，可在本地生成裁片。每个题区的 `source_status.ocr` 和 `source_status.yolo` 分别报告当前状态。`not_collected` 表示本轮还没有采集该来源；此时仍可查看裁片，如需 OCR 或 YOLO，再由模型调用 `collect_input_aux_evidence`。已采集但题区没有命中时，相应的行或候选列表为空。校验和导出也只使用已采集的证据。OCR 引用缺失时，错误会指出原图索引和行号。

`read_aux_evidence` 示例：

```json
{"plan":[{"input_image_index":1,"region":[100,200,900,450]}],"images":"both","max_images":2}
```

### 图片

查参考图用 `read_reference_image`，必填 `role` 和 `page`，不传 `plan`。查定位图用 `read_image`、`detect_image` 或 `mark_and_compare_image`，均按通用参数填写 `plan`。

#### `read_reference_image`

有参考图时提供。一次查看一张，`role` 取 `paper`（答题卡模式的试卷）或 `answer`（已提供的答案卷）。`page` 在所选组内从 1 开始。可选的 `region`、`zoom` 也放在顶层。省略 `region` 查看整页，裁切时填方向校正后的像素坐标 `[x1,y1,x2,y2]`。`zoom` 范围为 1–6，默认 1。附件过大时缩小范围或降低倍率。

```json
{"role":"answer","page":1,"region":[100,200,900,450],"zoom":2}
```

参考图只供辨读，不生成证据编号。参考图的页号和裁片坐标不能用作定位图索引或正式框。

#### `read_image`

顶层可选 `max_images`。每个题区可加 `zoom`（1–6，默认 1）。若放大后超出像素预算，工具会降低倍率。返回的 `region` 是原图范围，`image_size` 是裁片输出的 `[宽,高]`，`display_scale` 是裁片相对原图区域的实际 `[横向倍率,纵向倍率]`。

`read_image` 示例：

```json
{"plan":[{"input_image_index":1,"region":[100,200,350,360],"zoom":2}],"max_images":1}
```

#### `detect_image`

顶层可选 `images`、`max_images` 和 `kinds`。顶层 `kinds` 是本次测量的默认类别。题区自带 `kinds` 时，按该题区的类别测量。两层都省略时用 `["line","brackets","frame","cell"]`。

| `plan[]` 字段 | 类型与含义 |
|---|---|
| `kinds` | 非空的检测类别字符串数组，只作用于本题区。 |
| `font_height` | 4–500 的整数，单位为原图像素。仅在已量得局部印刷字高时使用，辅助短线、倾斜线和印刷括号检测。 |
| `grid_step` | 坐标网格线间距，参见通用参数。 |

常用检测类别如下。

| `kinds` | 适用场景 | 返回的框 |
|---|---|---|
| `line` | 常规直横线 | 横线及上方留出的书写空间，作为作答区候选。 |
| `short_line` | 句中较短的填空线，含小间断 | 短线墨迹框。结合原图判断线上方的实际书写范围。 |
| `ruled_line` | 较长的书写横线，含扫描断段 | 同行近邻片段合并后的线条框，宽度至少为裁片的约 35%。 |
| `row_line` | 同一行有多个横线片段，需要看它们如何分组 | 按行归并的线条框，并给出行序、分段序和片段数。 |
| `printed_brackets` | 原卷印刷的作答括号 | 左右括号配对得到的区域候选，按原图核对归属。 |
| `frame` | 试卷、教辅或答题卡上的各尺寸矩形框，包括大作答区 | 矩形区域候选，按原图核对四边和用途。 |
| `cell` | 有完整印刷边框的表格格子 | 单元格内部区域及其行列序号。 |

其余可用类别包括 `brackets`（括号候选）、`ink_row`（印刷字行）、`horizontal_ink`（水平墨迹）、`vertical_ink`（垂直墨迹）、`curved_ink`（弯曲线墨迹）及 `tilted_line`（倾斜线）。测量候选返回在 `measurements[].candidates`，其中 `bbox` 是原图坐标。`bbox_role` 标明框是墨迹或区域候选，`suggested_answer_bbox` 存在时可用于辅助判断实际书写区。

几种参数可能检出同一条线，按原图判断是否属于同一作答位。YOLO 返回的 `underline` 是候选类别，调用 `detect_image` 时使用其 Schema 中的测量类型。

**按需测量矩形。** 先按题意和印刷标记找实际作答处。边界清楚就直接定位。只需测量矩形时，传 `"kinds":["frame"]`，让 `region` 包住四边并留出余量。可把多个题区放进同一 `plan`。

- 核对四边、内部分隔和题号归属，吻合就停止测量。外框跨题时逐题核对内部边界。[同一外框内的多个小问](question-card.md#同一外框内的多个小问)按印刷标记和书写空间定位。一个词的连续字格可取整组外框，表格逐格作答用 `cell`。注意区分题图、提示框和实际书写区，如图内编号对应图外答题线时应定位到答题线。
- `boundary_status` 为 `touches_crop` 时检查裁切，边界被截断就扩大范围核对。漏检时仍以原图为准，只有局部边线存疑才补测相应方向的 `horizontal_ink` 或 `vertical_ink`。

下面的示例在第一块区域测量矩形，第二块区域单独测括号。

```json
{
  "kinds": ["frame"],
  "plan": [
    {"input_image_index": 1, "region": [100, 200, 900, 450]},
    {"input_image_index": 1, "region": [100, 500, 900, 750], "kinds": ["printed_brackets"]}
  ],
  "images": "marked",
  "max_images": 2
}
```

#### `mark_and_compare_image`

顶层必填 `draft` 和 `plan`，可选 `images` 和 `max_images`。每个题区可加 `grid_step`。

根据草稿和本轮框开关生成叠图。区域和框保持一致时可以复用叠图，`image_cache_hit` 表示本次是否复用。

```json
{"draft":"work/draft.json","plan":[{"input_image_index":1,"region":[100,200,900,450]}],"images":"both","max_images":2}
```

### 草稿处理与交付

#### `write`

按[输出约定](./output.md#草稿写法与证据引用)将完整 JSON 对象写入 `work/draft.json`。每次 `write` 都会覆盖原文件。改主问题题干、材料正文或增删作答项时，写回包含全部未改内容的完整草稿。可局部修订的字段见 [`patch_draft`](#patch_draft)，只调整题目归页时用 `move_draft_questions`。

#### `edit`

仅在 `work/draft.json` 无法解析时使用。根据报错行列用 `read` 查看附近原文，核对前后嵌套关系。只增删或替换字符串外的 `{ } [ ] , :`，其他内容原样保留。

把所有修复放进同一次调用的 `edits` 数组。每个 `oldText` 都要逐字匹配修改前草稿中的唯一位置，重叠的修改合并为一项。保留足够定位的上下文，`newText` 只改必要的标点。

```json
{"path":"work/draft.json","edits":[{"oldText":"\"id\":17,,\"question_code\"","newText":"\"id\":17,\"question_code\""}]}
```

整批修改后 JSON 能解析才写回。失败时原稿不变，补交时须包含全部修复。成功后运行 `validate_draft` 核对结构。宿主未提供此工具、无法可靠定位或需修改其他内容才能恢复解析时，用 `write` 写回完整草稿。

#### `patch_draft`

必填 `draft` 和非空数组 `updates`。主问题补写和作答项修订用不同的更新对象，可在同一批提交。整份草稿校验通过才写回。

**补作文主问题题型。** `validate_draft` 报 `missing_essay_type` 时，核对原题确实是作文，将错误中的 `update` 原样放入 `updates`。以下示例补写 ID 为 21 的主问题。

```json
{"draft":"work/draft.json","updates":[{"question_id":21,"question_fields":{"type":"作文题"}}]}
```

该对象只传 `question_id` 和 `question_fields`。仅当原稿主问题没有 `type` 键、作文体裁和标题合法、唯一作答项已为作文题且符合留空要求时可补一次。已有 `type` 不能覆盖，其他主问题字段不能修改。

**修订已有作答项。** 每个作答项更新对象包含以下字段。

| 字段 | 类型与含义 |
|---|---|
| `question_id` | 正整数，取草稿题目的 `id`。 |
| `answer_index` | 正整数，取该题内的 `answer.index`。 |
| `fields` | 非空对象，只包含要替换的作答字段。同一作答项的多处修改合为一个更新对象。 |

可改字段为 `answer_stem`、`type`、`standard_answer`、`correct_rule`、`fallibility_error_analysis`、`solve_thought`（字符串），`score`（数字或 `null`），以及 `answer_parts`、`choice_options`、`knowledge_points`、`score_points`、`material_ids`（数组）。字段内容沿用[输出约定](./output.md)。

答题卡模式还可修改 `answer_position_type`（位置类型）、`option_codes`（编号数组）和 `answer_location_desc`（非空字符串）。调整作答框时，同步核对位置描述。有答案卷时，非作文项可整体替换 [`answer_source`](answer-images.md)。重读答案卷确认转录有误时，在同一次更新里同步修正 `answer_source.raw_answer` 和 `standard_answer`，复核相关评阅字段。

以下为无答案卷时同时修改题目 ID 42 的答案和题目 ID 57 的作答框的示例。

```json
{
  "draft": "work/draft.json",
  "updates": [
    {"question_id": 42, "answer_index": 1, "fields": {"standard_answer": "keeps on"}},
    {"question_id": 57, "answer_index": 1, "fields": {
      "answer_parts": [{"input_image_index": 1, "bbox": [100, 580, 320, 610]}]
    }}
  ]
}
```

- 数组字段整体替换。补一条书写线时，`answer_parts` 要同时传已有实框和新框。作答框跨图时，工具将作答项的图序更新为首个分块所在的原图。
- `patched` 表示校验后已写回，`unchanged` 表示提交内容与草稿一致。失败时草稿保持原样，按返回的字段路径或错误原因修正后再提交。位置改动需要看图时，用 `mark_and_compare_image` 核对该题区。

#### `move_draft_questions`

必填 `draft` 和非空数组 `moves`。每个移动对象包含：

| 字段 | 类型与含义 |
|---|---|
| `question_ids` | 非空正整数数组，填草稿中题目的 `id`。同一题在整次调用中只移动一次。 |
| `target_input_image_index` | 正整数，普通模式取题干起始图，答题卡模式取首个实际作答区所在卡图。 |

```json
{"draft":"work/draft.json","moves":[{"question_ids":[63,64,65],"target_input_image_index":5}]}
```

按目标原图调整题目所属的 `questions` 数组和题目级图序，题目 ID、题文和物理框的坐标保持原样。有物理分块的作答项继续使用其自身的原图索引，无分块时随题干图序更新。目标页按已有题目 ID 保持阅读顺序，整批校验通过后写回。题干框与目标图冲突或题目 ID 顺序不合法时，按返回的错误路径修正。

`moved` 表示已写回，`changes` 列出移动的题目 ID 和原图索引。`unchanged` 表示题目已经在对应原图。参数或结构有误时保留原草稿。

#### `validate_draft`

必填 `draft`。只校验结构时传草稿路径；需要同轮生成叠图时，在可选 `plan` 的每项加上必填的 `mode:"compare"`，并可设置 `grid_step`、顶层 `images` 和 `max_images`。`kinds`、`font_height` 仅用于测量，校验叠图时省略。通过时返回 `valid_structure`，结构错误返回 `invalid` 和错误路径。

```json
{"draft":"work/draft.json","plan":[{"mode":"compare","input_image_index":1,"region":[100,200,900,450]}],"images":"marked","max_images":1}
```

JSON 无法解析时先按 [`edit`](#edit) 的说明修复。返回 `invalid` 时按字段路径核对，有 `details` 时读取完整错误清单。若错误都能用 [`patch_draft`](#patch_draft) 修订，在同一批更新中修正，否则按错误类型调整归页或重写完整草稿。作答框高度不足时，对照原图重新定位完整作答区，避免只把框扩大到最低高度。校验、叠图及导出使用同一份共享填空拆分结果，拆分记录见 `shared_answer_regions_log`。

#### `export_final_result`

必填 `draft`（草稿路径）和 `review`（复核对象）。校验合格后生成 `result.json`、`report.html` 和复核记录。整卷已核对后可直接导出，`ready` 表示导出完成。若失败，按报出的字段和原因修正。最终报告从结果 JSON 渲染并内嵌定位图。宿主负责生成 `work/answer_sources.json`，请勿自行创建或修改该文件。

`export_final_result` 示例：

```json
{"draft":"work/draft.json","review":{"input_images":[{"input_image_index":1,"coverage_evidence":"核对整张原图的两栏、栏首续题及页尾作答区"}],"input_limitations":[{"scope":"阅读第59题","missing":"续页上的选项 B–D","evidence":"检查本次唯一输入图，末题只印到选项 A","input_image_indices":[1]}],"missing_answer_evidence":[{"question_id":59,"answer_index":1,"evidence":"缺少选项 B–D，无法确认标准答案"}],"unresolved":[]}}
```

以下字段均为对象数组。除 `input_images` 必填外，其余按实际情况填写，适用时须提供。

| `review` 字段 | 每项填写什么 | 何时填写 |
|---|---|---|
| `input_images` | `input_image_index`（整数）、`coverage_evidence`（核查说明）；可选 `evidence_ids`（本轮区域编号字符串数组）。 | 按输入顺序覆盖全部原图，每张一项，包括无题页。 |
| `input_limitations` | `scope`、`missing`、`evidence`（非空字符串）和 `input_image_indices`（非空、无重复的原图索引数组）。 | 确认缺录音、续页或选项等输入时填写，同一原因可合并。选择题有标准答案但无选项时，也须记录缺少选项的依据。 |
| `unresolved` | `path`（问题位置）、`reason`（原因），均为字符串。 | 卷面可见但遗漏、框错或仍有关键疑点时填写。非空会阻断导出。 |
| `missing_answer_evidence` | `question_id`、`answer_index`（整数）和 `evidence`（非空依据）。 | 非作文的 `standard_answer` 留空时，按作答项登记。 |
| `no_answer_area` | `question_id`、`answer_index`（整数）和 `evidence`（非空依据）。 | 专属作答区和对应子问题文位置均未提供，`answer_parts` 留空时，按作答项登记。 |
| `shared_areas` | `answers`（至少两个不同的作答对象，每项含 `question_id`、`answer_index`）和 `evidence`（非空依据）。 | 多个作答项确实需共用同一位置。 |

交付档位和框开关由宿主设置。关闭题干框或材料框时，保留正文、引用和必要题图。低档和高级采用相同的语义完整性要求。
