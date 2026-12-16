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

`GET /health` 启动后即可访问。运行任务前，在 `.env` 中填写 `ARK_API_KEY` 和 `ARK_MODEL_ID`。模型配置沿用已验证的 Pi 1.8.0 实验中 DeepSeek Flash 1017 的接口兼容参数，默认使用火山方舟兼容端点、`high` 思考、64K 输出上限。部署时用当前账号可用的接入点 ID。可通过 `PYTHON` 指定虚拟环境中的 Python 可执行文件。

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
    images = @(
      @{
        mime_type = "image/jpeg"
        data = [Convert]::ToBase64String([IO.File]::ReadAllBytes("D:\exam\page-01.jpg"))
      }
    )
    instruction = "按原图顺序分析试卷"
    delivery_mode = "low"
    question_boxes = $false
    material_boxes = $false
  }
} | ConvertTo-Json -Depth 6

Invoke-RestMethod http://127.0.0.1:3000/api/v1/paper-analysis/run -Method Post `
  -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
  -TimeoutSec 1805
```

`images` 为按页序排列的 JPEG 或 PNG，使用标准 Base64，直接传编码正文。每轮 1–24 张，单张图片的 Base64 正文上限 10 MiB，整个 HTTP JSON 请求体上限 64 MiB。单张上限 3,200 万像素，整轮上限 1 亿像素。`instruction` 可省略。交付默认沿用现有 Python 工具配置，为 `advanced`，开启题干框和材料框。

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

可在 `input` 中同时或分别传入 `mineru` 和 `yolo`。二者以 `images` 中从 1 开始的图序字符串为键，支持只传部分页面。传入的是已有缓存文件解析后的 JSON 对象。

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
- YOLO 每页以 `"0"`（括号）和 `"5"`（短横线）为类别键。每项使用原缓存的 `key` 和 `boxes`，其中 `key` 包含 `schema: 1`、`image_sha256`、`size` 和数值型 `category`。
- `image_sha256` 对应上传前的原图字节，尺寸和坐标使用 EXIF 方向校正后的原图坐标系。原 Python 工具优先使用通过校验的缓存，空行和空框也可以命中。缺失或无效的页或类别按已配置的辅助接口补采。

图片和缓存均计入同一个 64 MiB 请求体上限。

## 目录

```text
src/
  server.ts
  config.ts
  agent/                会话执行、工作目录、结果与日志
  tools/                paper-analysis 适配与 Python MCP 桥
skills/paper-analysis/  已验证的 Skill 完整目录
tests/server.test.ts   本地 HTTP、Pi 和 Python 集成测试
data/runs/<task_id>/<run_id>/
  input/image/         按页序写入原始图片
  input/mineru/        HTTP 请求预置的 MinerU 页缓存
  input/yolo/          HTTP 请求预置的 YOLO 页和类别缓存
  work/                草稿、证据及需要方向校正的模型图片
  delivery/            原 Skill 正式导出时生成 result.json 与 report.html
  trace/run.json       ID、Skill 内容哈希、模型参数、时间、工具耗时、请求数、用量和状态
```

日志记录元数据和错误码。模型负载、工具参数、工具返回、Python 原始 stderr 和认证信息留在日志之外。使用 `npm test` 执行集成测试，测试只调用本机 SSE 模型替身，使用真实的 Pi、Python 裁图和导出工具。

任务结束后可从运行目录查看 `trace/run.json`。需要实时查看时，在 `.env` 设置 `RUN_PROGRESS_LOG=true`，用包含此功能的镜像重新创建容器，再运行 `docker logs --follow edu-agent`。日志按 `task_id` 和 `run_id` 标识每轮，记录模型请求和累计用量、工具开始与结束，以及每 30 秒一次的运行状态。默认只输出整轮开始、结束和异常。

读取文件失败时，日志和 `trace/run.json` 会记录 `error_code`，例如 `READ_NOT_FOUND` 或 `READ_PATH_DENIED`。

## Skill 兼容性

| 文件或能力 | 调查和接入结果 |
| --- | --- |
| `SKILL.md` | 使用 Pi `DefaultResourceLoader` 显式加载单个 Skill。Pi 在系统提示中登记名称、描述和文档位置，模型按需使用受限的原生读工具打开正文。 |
| `references/`、`agents/openai.yaml` | 参考文档、样图和相对路径原样保留。`agents/openai.yaml` 是原宿主的展示及默认提示元数据，Pi 通过 `SKILL.md` 的 front matter 发现 Skill。 |
| `runtime/paper_reset_mcp.py`、`runtime/paper_mcp.py` | Python JSON-RPC stdio 服务可独立启动。`tools/list` 提供 9 个现有工具的 Schema，`tools/call` 返回文本和可选 Base64 图片。适配层向 Pi 注册相同工具名，并保留文本和图片块。 |
| `runtime/run_paper_headless.py`、`runtime/record.cjs` | 原入口依赖 `dsh.cmd`、`DSH_HOME`、DSH MCP 插件及录制钩子。服务直接接入 Python MCP，并通过 Pi 事件记录本轮运行元数据。 |
| `tools/` 和运行目录 | Python 用 Pillow、NumPy 读取 `input/image/`、统一 EXIF 方向并进行取证。服务保存原文件，对有 EXIF 旋转的图提供方向一致的模型输入。Agent 可以读 Skill 资料和本轮文件，写入范围限于本轮 `work/`。 |
| MinerU / YOLO | HTTP 入参支持预置缓存，原有工具可通过 `PAPER_ANALYSIS_MINERU_URL` 和 `PAPER_ANALYSIS_YOLO_URL` 按需补采。 |
| 独立解题、验收与渲染 | 主 Session 自主取证、解题和复核。Python 的 `reset_result.py` 与 `shared_answer_regions.py` 负责草稿校验和共享区域拆分。服务用 `export_final_result` 的 `ready` 回执、交付策略、摘要和实际文件判定本轮是否交付。 |

商业模型整卷、实际 MinerU 和 YOLO 服务、旧宿主与新服务的解析一致性及部署环境隔离属于后续验收。

[Pi 1.8.0 SDK 文档](https://github.com/earendil-works/pi/blob/v1.8.0/packages/coding-agent/docs/sdk.md) · [火山方舟端点与认证](https://docs.volcengine.com/docs/ark/base-url-and-authentication?lang=zh)
