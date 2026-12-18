import { mkdir, readFile, realpath, stat, writeFile } from "node:fs/promises";
import { join } from "node:path";
import type { ImageContent, TextContent } from "@earendil-works/pi-ai";
import { formatDimensionNote, type ResizedImage, type ToolDefinition } from "@earendil-works/pi-coding-agent";
import { projectRoot } from "../config.js";
import { PythonMcp } from "./python-mcp.js";
import { RunError } from "../agent/errors.js";
import { fileTools, within } from "../agent/workspace.js";

export const paperSkill = join(projectRoot, "skills/paper-analysis");

type Evidence = Record<string, unknown>;
type PaperImage = { data: string; mime_type: "image/jpeg" | "image/png" };

export interface PaperInput {
  paper_images: PaperImage[];
  question_card_images?: PaperImage[];
  answer_images?: PaperImage[];
  mineru?: Record<string, Evidence>;
  yolo?: Record<string, Partial<Record<"0" | "5" | "6", Evidence>>>;
  instruction?: string;
  delivery_mode?: "low" | "advanced";
  question_boxes?: boolean;
  material_boxes?: boolean;
}

const imageListSchema = {
  type: "array", maxItems: 24,
  items: {
    type: "object", additionalProperties: false, required: ["data", "mime_type"],
    properties: {
      data: { type: "string", minLength: 1, maxLength: 10 * 1024 * 1024 },
      mime_type: { enum: ["image/jpeg", "image/png"] },
    },
  },
} as const;

export const paperInputSchema = {
  type: "object",
  additionalProperties: false,
  required: ["paper_images"],
  // 只有非空答题卡图组才能提供填涂选项组候选，空数组与省略均为普通试卷。
  if: { required: ["question_card_images"], properties: { question_card_images: { type: "array", minItems: 1 } } },
  else: {
    properties: {
      yolo: { type: "object", additionalProperties: { type: "object", propertyNames: { not: { const: "6" } } } },
    },
  },
  properties: {
    paper_images: { ...imageListSchema, minItems: 1 },
    question_card_images: imageListSchema,
    answer_images: imageListSchema,
    mineru: {
      type: "object",
      propertyNames: { pattern: "^[1-9][0-9]?$" },
      additionalProperties: { type: "object" },
    },
    yolo: {
      type: "object",
      propertyNames: { pattern: "^[1-9][0-9]?$" },
      additionalProperties: {
        type: "object", additionalProperties: false,
        properties: { "0": { type: "object" }, "5": { type: "object" }, "6": { type: "object" } },
      },
    },
    instruction: { type: "string", maxLength: 16000 },
    delivery_mode: { enum: ["low", "advanced"] },
    question_boxes: { type: "boolean" },
    material_boxes: { type: "boolean" },
  },
} as const;

type Descriptor = { name: string; description: string; inputSchema: ToolDefinition["parameters"] };
type Reply = {
  content: Array<TextContent | ImageContent>;
  isError?: boolean;
  _meta?: {
    reference_ms?: unknown;
    preview?: Pick<ResizedImage, "originalWidth" | "originalHeight" | "width" | "height">;
  };
};
type Delivery = { status: string; json: string; html: string; digest: string; delivery_policy: unknown };

export async function preparePaper(
  python: string, run: string, skill: string, input: PaperInput, signal: AbortSignal, defaultResize: boolean,
) {
  const cards = input.question_card_images ?? [];
  const answers = input.answer_images ?? [];
  const locating = cards.length ? cards : input.paper_images;
  const mineruPages = Object.keys(input.mineru ?? {});
  const yoloPages = Object.keys(input.yolo ?? {});
  if ([...mineruPages, ...yoloPages].some((page) => Number(page) > locating.length)) {
    throw new RunError(400, "INVALID_EVIDENCE_PAGE", "Evidence page must refer to a localization image");
  }

  const policy = {
    delivery_mode: input.delivery_mode ?? "advanced",
    question_boxes: input.question_boxes ?? true,
    material_boxes: input.material_boxes ?? true,
  };
  const flags = ["--delivery-mode", policy.delivery_mode];
  if (!policy.question_boxes) flags.push("--no-question-boxes");
  if (!policy.material_boxes) flags.push("--no-material-boxes");
  // Pi 1.8.0 defaults. Keep custom resize profiles and all localization images on Pi's own path.
  if (defaultResize && (cards.length || answers.length)) {
    flags.push("--reference-preview-limits", "2000", String(4.5 * 1024 * 1024));
  }

  const groups = [
    { label: "试卷 paper_images", dir: cards.length ? "paper" : "image", pages: input.paper_images },
    { label: "答题卡 question_card_images", dir: "image", pages: cards },
    { label: "答案卷 answer_images", dir: "answer", pages: answers },
  ];
  const files: Array<{ path: string; image: PaperImage }> = [];
  const segments: string[] = [];
  for (const { label, dir, pages } of groups) {
    if (!pages.length) continue;
    const start = files.length + 1;
    const range = pages.length === 1 ? start : `${start}–${files.length + pages.length}`;
    segments.push(`附件第 ${range} 张为${label}，共 ${pages.length} 张，目录 input/${dir}/。`);
    await mkdir(join(run, "input", dir), { recursive: true });
    for (const [index, image] of pages.entries()) {
      signal.throwIfAborted();
      const bytes = Buffer.from(image.data, "base64");
      if (!bytes.length || bytes.toString("base64") !== image.data) {
        throw new RunError(400, "INVALID_IMAGE", "Each image must use standard padded base64");
      }
      const stem = String(index + 1).padStart(6, "0");
      const path = join(dir, `${stem}.${image.mime_type === "image/jpeg" ? "jpg" : "png"}`);
      await writeFile(join(run, "input", path), bytes, { signal, flag: "wx" });
      files.push({ path, image });
    }
  }
  const mineruDir = join(run, "input", "mineru");
  const yoloDir = join(run, "input", "yolo");
  if (mineruPages.length) await mkdir(mineruDir);
  if (yoloPages.length) await mkdir(yoloDir);
  for (let page = 1; page <= locating.length; page++) {
    const stem = String(page).padStart(6, "0");
    const mineru = input.mineru?.[page];
    if (mineru) {
      await writeFile(join(mineruDir, `${stem}.json`), JSON.stringify(mineru), { signal, flag: "wx" });
    }
    for (const [category, cache] of Object.entries(input.yolo?.[page] ?? {})) {
      await writeFile(join(yoloDir, `${stem}-${category}.json`), JSON.stringify(cache), { signal, flag: "wx" });
    }
  }

  signal.throwIfAborted();
  const mcp = new PythonMcp(python, [
    "-B", join(projectRoot, "src", "tools", "paper_host.py"), skill, run, ...flags,
  ], run, signal);
  try {
    await mcp.request("initialize", {
      protocolVersion: "2024-11-05", capabilities: {}, clientInfo: { name: "edu-agent", version: "0.1.0" },
    });
    const { tools: descriptors } = await mcp.request<{ tools: Descriptor[] }>("tools/list");
    let delivery: Delivery | undefined;
    const tools: ToolDefinition[] = [
      ...fileTools(run, skill),
      ...descriptors.map((descriptor): ToolDefinition => ({
        name: descriptor.name,
        label: descriptor.name,
        description: descriptor.description,
        parameters: descriptor.inputSchema,
        executionMode: "sequential",
        async execute(_id, args) {
          const reply = await mcp.request<Reply>("tools/call", { name: descriptor.name, arguments: args });
          if (reply.isError) {
            throw new Error(reply.content[0]?.type === "text" ? reply.content[0].text : "Python tool failed");
          }
          // A pre-sized attachment bypasses Pi's dimension note. Preserve the same
          // nominal crop coordinates and note as the original tool + Pi would emit.
          const preview = reply._meta?.preview;
          const image = reply.content[1];
          if (descriptor.name === "read_reference_image" && preview && image?.type === "image") {
            const note = formatDimensionNote({ ...image, ...preview, wasResized: true });
            if (note) reply.content.push({ type: "text", text: note });
          }
          if (descriptor.name === "export_final_result" && reply.content[0]?.type === "text") {
            const candidate = JSON.parse(reply.content[0].text) as Delivery;
            if (candidate.status === "ready") delivery = candidate;
          }
          return { content: reply.content, details: reply._meta?.reference_ms };
        },
      })),
    ];
    const images: ImageContent[] = [];
    for (const { path, image } of files) {
      const corrected = await readFile(join(run, "work", "prompt", path), { signal }).catch((error: NodeJS.ErrnoException) => {
        if (error.code !== "ENOENT") throw error;
      });
      images.push({
        type: "image",
        mimeType: image.mime_type,
        data: corrected?.toString("base64") ?? image.data,
      });
    }

    const prompt = [
      "使用 paper-analysis 分析本轮试卷。各组按请求顺序独立从 1 编号，组间不要求逐页对应。",
      ...segments,
      cards.length
        ? "答题卡模式。先读 references/question-card.md。按卡上的任务建题并定位，结合试卷确认题意与作答项。"
          + "唯一定位图为答题卡，试卷独有的题干、材料和题图的框填 []。每个 answer 填 answer_position_type、option_codes 和 answer_location_desc。"
          + "位置描述须能凭卡上可见的栏目、题号或印刷文字及作答形式独立找到对应位置，与 answer_stem 分开。"
        : "普通模式。唯一定位图为试卷。",
      "input_images、input_image_index、正式坐标及辅助证据只对应 input/image/ 的定位图，按组内图序填写。"
        + "试卷和答题卡上的手写、填涂及其 OCR 文字只辅助定位，绝不作为答案或解题依据。",
      answers.length
        ? "先读 references/answer-images.md。逐作答项匹配答案卷，明确对应时忠实采用，不纠错。"
          + "明确缺答才自主求解，模糊或冲突经局部复核仍不确定时留空。草稿每个非作文 answer 填临时 answer_source 对象。"
        : "本轮没有答案卷，依据题面自主求解。",
      "依据最终采用的答案和题意生成解析、易错点与适用的评阅规则，不编造依据。",
      cards.length || answers.length ? "可用 read_reference_image 查阅参考图或局部裁片。" : "",
      mineruPages.length || yoloPages.length ? "本轮附有辅助证据缓存，需要时可调用 collect_input_aux_evidence。" : "",
      `交付参数为 ${JSON.stringify(policy)}。草稿保存到 work/draft.json，使用单个紧凑 JSON 对象，`
        + "每道题和每个作答项另起一行，保留全部应填字段及原文。正式交付请调用 export_final_result。",
      input.instruction ? `\n${input.instruction}` : "",
    ].filter(Boolean).join("\n");
    return {
      prompt,
      images, tools, close: () => mcp.close(),
      async accept() {
        const output = join(run, "delivery");
        if (delivery && /^[a-f0-9]{64}$/.test(delivery.digest)
          && JSON.stringify(delivery.delivery_policy) === JSON.stringify(policy)) {
          const expectedJson = join(output, "result.json");
          const expectedHtml = join(output, "report.html");
          const [json, html] = await Promise.all([realpath(delivery.json), realpath(delivery.html)]).catch(() => []);
          if (json === expectedJson && html === expectedHtml && within(run, json)) {
            const [jsonFile, htmlFile] = await Promise.all([stat(json), stat(html)]);
            if (jsonFile.isFile() && htmlFile.isFile() && htmlFile.size > 0) {
              const result = JSON.parse(await readFile(json, { encoding: "utf8", signal })) as unknown;
              return { result, artifacts: { json, html }, digest: delivery.digest, delivery_policy: policy };
            }
          }
        }
        throw new RunError(422, "NO_DELIVERY", "The skill did not produce an accepted delivery");
      },
    };
  } catch (error) {
    await mcp.close();
    throw error;
  }
}
