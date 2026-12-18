import { InMemoryCredentialStore, InMemoryModelsStore } from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { resolve } from "node:path";

export const projectRoot = resolve(import.meta.dirname, "../..");

function integer(env: NodeJS.ProcessEnv, name: string, fallback: number, max: number) {
  const raw = env[name] ?? String(fallback);
  const value = Number(raw);
  if (!/^\d+$/.test(raw) || !Number.isSafeInteger(value) || value < 1 || value > max) {
    throw new Error(`Invalid ${name}`);
  }
  return value;
}

function flag(env: NodeJS.ProcessEnv, name: string) {
  const value = env[name] ?? "false";
  if (value !== "true" && value !== "false") throw new Error(`Invalid ${name}`);
  return value === "true";
}

export function loadConfig(env = process.env) {
  const thinking = env.MODEL_THINKING ?? "high";
  if (thinking !== "off" && thinking !== "low" && thinking !== "medium" && thinking !== "high") {
    throw new Error("Invalid MODEL_THINKING");
  }
  return {
    host: env.HOST ?? "127.0.0.1",
    port: integer(env, "PORT", 3000, 65535),
    runRoot: resolve(env.RUN_ROOT ?? resolve(projectRoot, "data/runs")),
    timeout: integer(env, "RUN_TIMEOUT_MS", 1800000, 2_147_483_647),
    progressLog: flag(env, "RUN_PROGRESS_LOG"),
    reasoningLog: flag(env, "RUN_REASONING_LOG"),
    concurrency: integer(env, "MAX_CONCURRENT_RUNS", 2, 100),
    python: env.PYTHON || "python",
    key: env.ARK_API_KEY?.trim(),
    modelId: env.ARK_MODEL_ID?.trim(),
    baseUrl: env.ARK_BASE_URL || "https://ark.cn-beijing.volces.com/api/v3",
    contextWindow: integer(env, "MODEL_CONTEXT_WINDOW", 1048576, 10_000_000),
    maxTokens: integer(env, "MODEL_MAX_TOKENS", 65536, 1_000_000),
    thinking: thinking as "off" | "low" | "medium" | "high",
  };
}

export type Config = ReturnType<typeof loadConfig>;

export async function createModel(config: Config) {
  if (!config.key || !config.modelId) return undefined;
  const url = new URL(config.baseUrl);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error("Invalid ARK_BASE_URL");
  }
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(),
    modelsStore: new InMemoryModelsStore(),
    modelsPath: null,
    refreshOnCreate: false,
  });
  runtime.registerProvider("ark", {
    api: "openai-completions",
    baseUrl: url.href.replace(/\/$/, ""),
    models: [{
      id: config.modelId,
      name: config.modelId,
      input: ["text", "image"],
      reasoning: true,
      contextWindow: config.contextWindow,
      maxTokens: config.maxTokens,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      compat: {
        supportsStore: false,
        supportsDeveloperRole: false,
        supportsReasoningEffort: true,
        maxTokensField: "max_tokens",
        thinkingFormat: "deepseek",
        requiresReasoningContentOnAssistantMessages: true,
      },
    }],
  });
  await runtime.setRuntimeApiKey("ark", config.key);
  const model = runtime.getModel("ark", config.modelId);
  if (!model) throw new Error("Pi did not register the Ark model");
  return { runtime, model, thinking: config.thinking };
}
