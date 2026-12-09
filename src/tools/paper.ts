import { mkdir, readFile, realpath, stat, writeFile } from "node:fs/promises";
import { join } from "node:path";
import type { ImageContent, TextContent } from "@earendil-works/pi-ai";
import type { ToolDefinition } from "@earendil-works/pi-coding-agent";
import { projectRoot } from "../config.js";
import { PythonMcp } from "./python-mcp.js";
import { RunError } from "../agent/errors.js";
import { fileTools, within } from "../agent/workspace.js";

export const paperSkill = join(projectRoot, "skills/paper-analysis");

type Evidence = Record<string, unknown>;

export interface PaperInput {
  images: Array<{ data: string; mime_type: "image/jpeg" | "image/png" }>;
  mineru?: Record<string, Evidence>;
  yolo?: Record<string, Partial<Record<"0" | "5", Evidence>>>;
  instruction?: string;
  delivery_mode?: "low" | "advanced";
  question_boxes?: boolean;
  material_boxes?: boolean;
}

export const paperInputSchema = {
  type: "object",
  additionalProperties: false,
  required: ["images"],
  properties: {
    images: {
      type: "array", minItems: 1, maxItems: 24,
      items: {
        type: "object", additionalProperties: false, required: ["data", "mime_type"],
        properties: {
          data: { type: "string", minLength: 1, maxLength: 10 * 1024 * 1024 },
          mime_type: { enum: ["image/jpeg", "image/png"] },
        },
      },
    },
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
        properties: { "0": { type: "object" }, "5": { type: "object" } },
      },
    },
    instruction: { type: "string", maxLength: 16000 },
    delivery_mode: { enum: ["low", "advanced"] },
    question_boxes: { type: "boolean" },
    material_boxes: { type: "boolean" },
  },
} as const;

type Descriptor = { name: string; description: string; inputSchema: ToolDefinition["parameters"] };
type Reply = { content: Array<TextContent | ImageContent>; isError?: boolean };
type Delivery = { status: string; json: string; html: string; digest: string; delivery_policy: unknown };

export async function preparePaper(python: string, run: string, skill: string, input: PaperInput, signal: AbortSignal) {
  const mineruPages = Object.keys(input.mineru ?? {});
  const yoloPages = Object.keys(input.yolo ?? {});
  if ([...mineruPages, ...yoloPages].some((page) => Number(page) > input.images.length)) {
    throw new RunError(400, "INVALID_EVIDENCE_PAGE", "Evidence page must refer to an image in this request");
  }

  const policy = {
    delivery_mode: input.delivery_mode ?? "advanced",
    question_boxes: input.question_boxes ?? true,
    material_boxes: input.material_boxes ?? true,
  };
  const flags = ["--delivery-mode", policy.delivery_mode];
  if (!policy.question_boxes) flags.push("--no-question-boxes");
  if (!policy.material_boxes) flags.push("--no-material-boxes");

  const imageDir = join(run, "input", "image");
  const mineruDir = join(run, "input", "mineru");
  const yoloDir = join(run, "input", "yolo");
  await mkdir(imageDir, { recursive: true });
  if (mineruPages.length) await mkdir(mineruDir);
  if (yoloPages.length) await mkdir(yoloDir);
  const files: string[] = [];
  for (const [index, image] of input.images.entries()) {
    signal.throwIfAborted();
    const bytes = Buffer.from(image.data, "base64");
    if (!bytes.length || bytes.toString("base64") !== image.data) {
      throw new RunError(400, "INVALID_IMAGE", "Each image must use standard padded base64");
    }
    const page = index + 1;
    const stem = String(page).padStart(6, "0");
    const file = `${stem}.${image.mime_type === "image/jpeg" ? "jpg" : "png"}`;
    files.push(file);
    await writeFile(join(imageDir, file), bytes, { signal, flag: "wx" });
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
          if (descriptor.name === "export_final_result" && reply.content[0]?.type === "text") {
            const candidate = JSON.parse(reply.content[0].text) as Delivery;
            if (candidate.status === "ready") delivery = candidate;
          }
          return { content: reply.content, details: undefined };
        },
      })),
    ];
    const images: ImageContent[] = [];
    for (const [index, file] of files.entries()) {
      const corrected = await readFile(join(run, "work", file), { signal }).catch((error: NodeJS.ErrnoException) => {
        if (error.code !== "ENOENT") throw error;
      });
      images.push({
        type: "image",
        mimeType: input.images[index].mime_type,
        data: corrected?.toString("base64") ?? input.images[index].data,
      });
    }

    return {
      prompt: `使用 paper-analysis 分析本轮所附试卷。原图按请求顺序编号，从 1 开始，目录为 input/image/。`
        + `交付参数为 ${JSON.stringify(policy)}。草稿保存到 work/draft.json，正式交付请调用 export_final_result。`
        + (mineruPages.length || yoloPages.length ? "本轮附有辅助证据缓存，需要时可调用 collect_input_aux_evidence。" : "")
        + (input.instruction ? `\n\n${input.instruction}` : ""),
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
