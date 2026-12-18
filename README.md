# edu-agent

基于 Fastify 和 Pi SDK 的同步 Skill 执行服务。第一阶段接入仓库内的 `paper-analysis`，使用 Pi 原生会话、Skill 加载、模型 Provider、工具注册和事件订阅。

## 启动

使用 Node.js 24 LTS、npm 和 Python 3.11 以上版本。开发环境验证版本为 Node.js 24.13.0、Python 3.13.5。

```powershell
npm ci
python -m pip install -r requirements.txt
Copy-Item .env.example .env
npm run build
npm start
```

启动后即可访问 `GET /health`。运行任务前，在 `.env` 中填写 `ARK_API_KEY` 和当前账号可用的接入点 ID（`ARK_MODEL_ID`）。服务默认使用火山方舟端点，思考强度为 `high`，输出上限为 65,536 个 token。可通过 `PYTHON` 指定虚拟环境中的 Python 可执行文件。

默认监听 `127.0.0.1:3000`，单轮超时 30 分钟。并发上限由 `MAX_CONCURRENT_RUNS` 控制。配置项见 `.env.example`。生产认证和网络隔离留在后续部署阶段。

### Docker

镜像使用 Node.js 24 和 Python 虚拟环境，包含 Pi SDK、现有 `paper-analysis` 及其图像工具。运行进程使用非 root 用户。容器内默认监听 `0.0.0.0:3000`，命名卷保存 `/app/data/runs` 下的输入、工件和日志。

```powershell
docker build -t edu-agent:local .
docker run --rm --init --name edu-agent --env-file .env `
  -e HOST=0.0.0.0 -e PORT=3000 -e RUN_ROOT=/app/data/runs -e PYTHON=/opt/venv/bin/python `
  -p 127.0.0.1:3000:3000 -v edu-agent-runs:/app/data/runs edu-agent:local
```

构建完成后，通过 `--env-file .env` 在启动时传入方舟密钥和模型配置。另开终端访问 `http://127.0.0.1:3000/health`。如果配置了 MinerU 或 YOLO，使用容器内可访问的服务地址。

如需使用 PyPI 镜像，构建时可传入 `--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`。

## HTTP

```powershell
Invoke-RestMethod http://127.0.0.1:3000/health

$body = @{
  task_id = "demo-001"
  skill = "paper-analysis"
  input = @{
    paper_images = @(
      @{
        mime_type = "image/jpeg"
        data = [Convert]::ToBase64String([IO.File]::ReadAllBytes("D:\exam\page-01.jpg"))
      }
    )
    question_card_images = @()
    answer_images = @()
    instruction = "按定位图顺序分析试卷"
    delivery_mode = "low"
    question_boxes = $false
    material_boxes = $false
  }
} | ConvertTo-Json -Depth 6

Invoke-RestMethod http://127.0.0.1:3000/api/v1/paper-analysis/run -Method Post `
  -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
  -TimeoutSec 1805
```

### 输入图片

| 输入字段 | 页数 | 用途 |
| --- | --- | --- |
| `paper_images` | 1–24，必填 | 提供试题语义。普通模式还承担定位。 |
| `question_card_images` | 0–24，可省略 | 非空时按[答题卡规则](skills/paper-analysis/references/question-card.md)建题、排序、分组、定位。试卷只用于补齐题干、材料、选项和小问等语义。 |
| `answer_images` | 0–24，可省略 | 按[答案卷规则](skills/paper-analysis/references/answer-images.md)逐个作答项提供标准答案及评阅依据。 |

三组各自按页序传入 JPEG 或 PNG，无需逐页对应。可选组传 `[]` 等同省略。每张使用标准 Base64 正文，上限 10 MiB、3,200 万像素。三组合计最多 1 亿像素，整个 HTTP JSON 请求体含缓存上限 64 MiB。`instruction` 可省略。默认交付档位为 `advanced`，开启题干框和材料框。

每轮只有一组定位图。答题卡模式使用 `question_card_images`，普通模式使用 `paper_images`。`result.input_images`、所有 `input_image_index`、全部框、HTML 叠图及辅助证据都使用这组图片的页序和校正方向后的像素坐标。图序从 1 开始。卡上未印的题干、材料和题图保留可提取的语义，对应框填 `[]`。

答题卡模式下，每个作答项包含作答形式 `answer_position_type`、填涂编号 `option_codes` 和位置描述 `answer_location_desc`。位置描述是非空字符串，例如「左栏填空题第 13（1）题，印刷逗号右侧的横线」。题文单独写入 `answer_stem`。多个小问共用同一大区时，可以共用完整作答框和位置描述。

两种模式下，试卷和答题卡上的手写、填涂只辅助定位。需要采用教师手写答案时，将该图放入 `answer_images`，允许同一图片同时用于试卷和答案卷。答案卷明确命中时忠实取答，缺卷或明确缺答时按题意求解。复核后仍模糊或相互冲突的答案留空。作文题的标准答案留空。先确定答案再生成评阅字段，依据不足的说明留空。

每个得分点包含 `name`、`correct_rule` 和 `score`。`score_points[].score` 仅记录答案卷明确给出的本步分值，未标明时为 `null`。主问题总分和作答项满分仍分别保存在 `questions[].score`、`answers[].score`。

### 响应

成功返回 `task_id`、`run_id`、`skill`、`status`、正式 `result` JSON、`digest`、`delivery_policy`、`model_requests`、`usage` 和 `artifacts`。工件路径是服务进程所在机器的绝对路径。HTML 报告嵌入原图，由工作目录保留。调用方可直接使用响应中的结构化 JSON。

`result.input_images[].questions[]` 中的[作文题](skills/paper-analysis/references/output.md#作文题)在主问题的 `type` 和唯一作答项的 `answers[0].type` 中均直接返回 `"作文题"`。仅作文主问题另返回 `essay_genre`（记叙文、想象文、应用文、不限文四选一）和 `essay_title`（卷面指定的题目，半命题保留空缺，无唯一指定题目时为 `""`）。

| HTTP 状态 | 意义 |
| --- | --- |
| 400、413 | 请求字段、图片或缓存图序无效，或请求体过大 |
| 422 | Agent 结束时未获得有效的导出回执和工件 |
| 429 | 并发上限已满 |
| 502 | 模型请求或 Python 工具宿主失败 |
| 503 | 模型未配置 |
| 504 | 执行超时 |

请求在服务端同步等待。客户端断开时取消本轮，关闭 Pi Session 与 Python 进程树。重复提交相同 `task_id` 会生成不同的 `run_id`。调用方可按任务状态管理重试和工件保留。

### 预置 MinerU / YOLO 缓存

可在 `input` 中同时或分别传入 `mineru` 和 `yolo`。二者以定位图从 1 开始的图序字符串为键，支持只传部分页面。例如 5 张试卷配 2 张答题卡时，键只能为 `"1"` 和 `"2"`，哈希和尺寸也必须对应答题卡。传入的是已有缓存文件解析后的 JSON 对象。

```python
import json
from pathlib import Path

def read_cache(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

# payload 是要提交给 POST /api/v1/paper-analysis/run 的请求体。
payload["input"]["mineru"] = {
    "1": read_cache("cache/mineru/000001.json"),
}
payload["input"]["yolo"] = {
    "1": {
        "0": read_cache("cache/yolo/000001-0.json"),
        "5": read_cache("cache/yolo/000001-5.json"),
    },
}
```

- MinerU 使用标准化页 JSON，包含 `image_sha256`、`image_size`、`lines` 和 `skipped_lines`。现有的 `table_blocks` 等附加字段一并保留。
- YOLO 每页支持 `"0"`（括号）和 `"5"`（短横线）。仅 `question_card_images` 非空时可增加 `"6"`（整组填涂选项，对应 `answer_sheet_option`）。例如 `input.yolo["1"]["6"]` 的 `key.category` 为数字 `6`，框坐标对应第一张答题卡。每项使用原缓存的 `key` 和 `boxes`，其中 `key` 包含 `schema: 1`、`image_sha256`、`size` 和数值型 `category`。
- `image_sha256` 对应上传前的定位图字节，尺寸和坐标使用 EXIF 方向校正后的定位图坐标系。Python 工具优先使用通过校验的缓存，空行和空框也可以命中。缺失或无效的页或类别按已配置的辅助接口补采。

宿主按 6 位定位图序保存预置文件。例如第 1 张定位图的缓存为 `input/mineru/000001.json` 和 `input/yolo/000001-0.json`、`000001-5.json`，答题卡模式还可有 `000001-6.json`。复用历史任务时，从 `work/mineru/` 取标准化页 JSON，跳过原始响应 `*.middle.json`，从 `work/yolo/` 取对应类别的缓存。

图片和缓存均计入同一个 64 MiB 请求体上限。

## 目录

```text
src/
  server.ts
  config.ts
  agent/                会话执行、工作目录、结果与日志
  tools/                paper-analysis 适配与 Python MCP 桥
skills/paper-analysis/  试卷分析规则、参考样例和 Python 工具
tests/                 HTTP、Pi、逐轮记录与 Python 几何测试
data/runs/<task_id>/<run_id>/
  input/image/         按页序写入本轮定位图（试卷或答题卡）
  input/paper/         仅答题卡模式，保存供补全语义的试卷
  input/answer/        可选答案卷，独立编号
  input/mineru/        HTTP 请求预置的 MinerU 页缓存
  input/yolo/          HTTP 请求预置的 YOLO 页和类别缓存
  work/                草稿、证据及按图片角色分目录的方向校正副本
  work/answer_sources.json  导出时记录每个非作文作答项的来源、匹配状态及依据
  delivery/            正式导出的 result.json 与 report.html
  trace/run.json       运行总计、模型参数、逐轮时间和用量、工具摘要、状态及 Skill 哈希
  trace/reasoning.jsonl  可选，逐轮记录模型服务返回的思考文本，仅调试时开启
```

进度日志记录元数据和错误码。模型负载、工具原始参数、工具返回、Python 原始 stderr 和认证信息留在进度日志之外。使用 `npm test` 执行集成测试，测试只调用本机 SSE 模型替身，使用真实的 Pi、Python 裁图和导出工具。安装 requirements.txt 后，用 `python -m unittest discover -s tests` 单独验证纸面几何测量。

### 逐轮记录

无论是否启用进度日志，任务结束时都会在 `trace/run.json` 保存 `turns`。HTTP 响应和原有 `usage`、`model_requests`、`tools` 汇总保持原口径。每项对应 Pi 的一轮助理回复和该轮调用的工具。上下文压缩等独立请求不计入助理轮次。

- `started_ms`、`request_ms`、`first_output_ms`、`model_end_ms`、`ended_ms` 依次是本轮开始、发起请求、首次收到非空思考或正文或工具调用、模型回复结束、工具执行结束的时间点，均相对任务开始。未观察到的时间点为 `null`。同一请求的 HTTP 响应码按顺序保存在 `http_statuses`，Pi 自动重试的轮次带 `retry_attempt`。
- `model_duration_ms` 从请求开始计到模型回复结束。`duration_ms` 包含本轮工具耗时。多个工具可能并行，不能把各工具时长相加当作整轮耗时。
- 每轮 `usage.input` 已扣除 `cacheRead` 和 `cacheWrite`。`usage.output` 已包含 `reasoning`。思考用量未上报时为 `null`，明确为零时保留 `0`。没有可用用量时 `usage_reported=false` 且 `usage=null`。
- `turns[].tools[]` 按调用关联起止时间和状态，`args` 与 `result` 只记录白名单摘要，如参考资料名、页码、裁片、检测类别和候选数量、写入字节数、校验问题数。缺少 SDK 执行耗时时省略工具的 `duration_ms`。记录不保存原始参数、返回正文、图片、思考内容或文件路径。

#### 调试时保留模型返回的思考文本

在 `.env` 设置 `RUN_REASONING_LOG=true` 后重启服务。Docker 部署需用新镜像和更新后的环境文件重新创建容器。默认值为 `false`，与 `RUN_PROGRESS_LOG` 无关。每轮工具执行结束后按顺序追加一行 JSON 到本次运行的 `trace/reasoning.jsonl`，按 `turn` 对应 `run.json` 的 `turns[].index`。普通日志、HTTP 响应和交付文件不增加该调试内容。

| 字段 | 含义 |
|---|---|
| `status` | `text` 收到正文，`tokens_only` 仅有正数用量，`zero` 用量明确为零且无正文，`unknown` 未收到正文且缺少有效思考用量。 |
| `reasoning_text`、`reasoning_chars` | 按流式片段顺序拼接的文本和 Unicode 码点数。每个片段只取 `reasoning_content`、`reasoning`、`reasoning_text` 中首个非空字符串。没有正文时分别为 `null` 和 0。 |
| `reasoning_tokens` | 服务端报告的思考 token 数，未知为 `null`。仅有用量时无法还原正文。 |
| `reasoning_start_ms`、`reasoning_end_ms` | 首、末段正文到达时距任务开始的毫秒数。未收到时为 `null`。两者之差无法代表服务端完整推理耗时。 |
| `tools`、`stop_reason`、`retry_attempt` | 本轮工具名和参数白名单摘要、停止原因、Pi 自动重试序号。工具返回内容在后续轮次才可用。 |
| `interrupted` | 模型报错、取消或缺少轮次结束事件时为 `true`，已收到的文本可能不完整。 |

服务正常退出任务时会等待写入完成。进程被强制终止时，仍在内存中的片段可能丢失。写入失败只记录 `agent reasoning log write failed`，不终止业务任务。

文本可能含试题、答案或个人信息。Linux 下以 `0600` 创建文件，挂载目录也应限制访问。建议调试数据保留 7 天，由运行目录的归档策略负责清理。关闭开关只停止新记录，不删除已有文件。

#### 图片处理记录

| 字段 | 计时与统计范围 |
|---|---|
| `startup.workspace_ms`、`prepare_ms`、`session_ms` | 依次记录工作目录和 Skill 哈希、输入准备和 Python 工具启动、Pi 会话创建与绑定的耗时。 |
| `startup.images` | 首轮附件从 Pi 的 `before_agent_start` 到 `agent_start` 的处理区间。 |
| `turns[].tools[].images` | 带图工具从 `tool_result` 到 `tool_execution_end` 的处理区间，包括 Pi 的图片处理及事件调度。 |
| `startup.images.preview_ms`、`turns[].tools[].images.preview_ms` | 启用预缩放时，记录 Python 生成首轮或 `mark_and_compare_image` 整批展示附件的毫秒数。分属 `startup.prepare_ms` 和工具自身的 `duration_ms`，不含后续 Pi 处理。 |
| `turns[].tools[].images.reference_ms` | 仅参考图。`crop` 包含解码、方向校正和裁切，`resize` 是裁片缩放，`encode` 包括图片编码、格式选择和 Base64 编码。三项均在工具自身的 `duration_ms` 内，单位为毫秒。 |
| `turns[].request_images` | 方舟请求体中内嵌图片的 `count` 和 `base64_bytes`，包括再次携带的历史图片。只统计图片数据段，无法由此推算网络流量或模型 token。 |

每批图片的 `started_ms` 相对任务开始，`duration_ms` 为整批处理时间。由 `before` 和 `after` 查看各附件的 MIME、像素尺寸 `size` 和 Base64 字节数。只读有限长度的图片头，无法确定尺寸时省略 `size`。处理前后数量不同时不要按下标配对。中断时未观察到的字段可能缺失。工具完整耗时取 `ended_ms - started_ms`，其中已包含图片处理区间。

#### 模型展示图缩放

启用 Pi 1.8.0 默认图片处理时，首轮附件、`read_reference_image` 和 `mark_and_compare_image` 中长边超过 2000 像素的展示图，由 Python 按 Pi 先限宽再限高的顺序计算尺寸，使用 Lanczos 一次缩放。比较 PNG 和 JPEG（质量 85、4:4:4、优化编码），选择字节更少的附件。原始文件、取证与绘图分辨率、`read_image`、`detect_image`、草稿和导出坐标保持原样。各阶段独立生成展示图。

- 首轮从方向校正后的页面生成展示图，按请求顺序将尺寸换算说明附在提示词末尾。若大图存在透明通道且有透明像素、目标尺寸无效、预览生成失败，或仍有附件的 Base64 达到 4.5 MiB，则整批交回 Pi，避免混合图片的说明错序。
- 复核先按原图生成完整叠图并应用原有附件数量及字节限制，仅对已选中的附件尝试预缩放。工具回复中尺寸说明紧跟对应图片，不改变证据文件、附件顺序及题区坐标。无法预处理的单张图片由 Pi 处理。
- 参考图的 `result.image_size` 保留按请求倍率和像素预算计算的尺寸。若无法得到有效尺寸、附件超过工具限制或 Base64 长度达到 4.5 MiB，则沿用原工具和 Pi 的限制处理。

`images.before` 为提交 Pi 时的附件。比较首轮开销应合看 `startup.prepare_ms` 和 `startup.images.duration_ms`，复核工具完整耗时取 `ended_ms - started_ms`。不要重复加上 `preview_ms`。自定义模型缩放参数或停用自动缩放时不提前缩图。升级 Pi 时需复核这些默认值和尺寸说明。

任务结束后可从运行目录查看 `trace/run.json`。需要实时查看时，在 `.env` 设置 `RUN_PROGRESS_LOG=true`，用包含此功能的镜像重新创建容器，再运行 `docker logs --follow edu-agent`。日志按 `task_id` 和 `run_id` 标识每轮，记录模型请求和累计用量、工具开始与结束，以及每 30 秒一次的运行状态。默认只输出整轮开始、结束和异常。

读取文件失败时，日志和 `trace/run.json` 会记录 `error_code`，例如 `READ_NOT_FOUND` 或 `READ_PATH_DENIED`。

## Skill 运行方式

| 文件或能力 | 用途 |
| --- | --- |
| `SKILL.md` | 使用 Pi `DefaultResourceLoader` 显式加载单个 Skill。Pi 在系统提示中登记名称、描述和文档位置，模型按需使用受限的原生读工具打开正文。 |
| `references/`、`agents/openai.yaml` | `references/` 提供分析规则和样图。`agents/openai.yaml` 定义展示名称和默认提示。Pi 通过 `SKILL.md` 的 front matter 发现 Skill。 |
| `runtime/paper_reset_mcp.py`、`runtime/paper_mcp.py` | Python JSON-RPC stdio 服务可独立启动。除 9 个基础工具外，有参考图时提供 `read_reference_image` 查看语义试卷或答案卷。参考图裁片不登记为定位证据。 |
| 服务执行与记录 | 服务直接调用 Python MCP，通过 Pi 事件记录本轮运行元数据。 |
| `tools/` 和运行目录 | Python 用 Pillow、NumPy 读取 `input/image/`、统一 EXIF 方向并进行取证。服务保存原文件，对有 EXIF 旋转的图提供方向一致的模型输入。Agent 可以读 Skill 资料和本轮文件，写入范围限于本轮 `work/`。 |
| [草稿语法修复](skills/paper-analysis/references/tools.md#edit) | Pi 宿主提供受限的 `edit`，仅修复本轮 `work/draft.json` 无法解析时的结构标点。原文须精确且唯一匹配，整批修改通过语法校验后才写回。题目归属、作答字段等仍由 `validate_draft` 校验。 |
| [草稿字段修订](skills/paper-analysis/references/tools.md#patch_draft) | `patch_draft` 按题目 ID 和作答索引修订已有作答项。校验报 `missing_essay_type` 时，还可单独补写作文主问题缺失的 `type`。整份草稿通过校验后原子写回。 |
| `detect_image` | 有效类别含 `frame` 时，结合线对和 OpenCV 轮廓测量定位图上的矩形框。只需矩形时传 `"kinds":["frame"]`，逐格测量用 `cell`。普通试卷和答题卡使用同一算法，作答归属由模型依据原图判断。 |
| MinerU / YOLO | HTTP 入参支持预置缓存，工具可通过 `PAPER_ANALYSIS_MINERU_URL` 和 `PAPER_ANALYSIS_YOLO_URL` 按需补采。 |
| 独立解题、验收与渲染 | 主 Session 自主取证、解题和复核。Python 的 `reset_result.py` 与 `shared_answer_regions.py` 负责草稿校验和共享区域拆分。服务用 `export_final_result` 的 `ready` 回执、交付策略、摘要和实际文件判定本轮是否交付。 |

商业模型整卷分析、实际 MinerU 和 YOLO 服务及部署环境隔离仍需验证。

[Pi 1.8.0 SDK 文档](https://github.com/earendil-works/pi/blob/v1.8.0/packages/coding-agent/docs/sdk.md) · [火山方舟端点与认证](https://docs.volcengine.com/docs/ark/base-url-and-authentication?lang=zh)
