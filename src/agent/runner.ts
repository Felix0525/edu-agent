import { createAgentSession, DefaultResourceLoader, SessionManager, SettingsManager } from "@earendil-works/pi-coding-agent";
import { mkdir, realpath, writeFile } from "node:fs/promises";
import { dirname, join, relative } from "node:path";
import { randomUUID } from "node:crypto";
import { projectRoot, type Config, type createModel } from "../config.js";
import { paperSkill, preparePaper, type PaperInput } from "../tools/paper.js";
import { RunError } from "./errors.js";
import { skillVersion, within } from "./workspace.js";

export const skills = {
  "paper-analysis": {
    root: paperSkill,
    prepare: preparePaper,
  },
};

export interface RunRequest {
  task_id: string;
  skill: keyof typeof skills;
  input: PaperInput;
}

export async function resolveRunRoot(root: string) {
  const skillsRoot = await realpath(join(projectRoot, "skills"));
  let parent = root;
  while (true) {
    if (within(skillsRoot, parent)) throw new Error("RUN_ROOT must be outside skills/");
    const actual = await realpath(parent).catch((error: NodeJS.ErrnoException) => {
      if (error.code !== "ENOENT") throw error;
    });
    if (actual) {
      if (within(skillsRoot, actual)) throw new Error("RUN_ROOT must be outside skills/");
      break;
    }
    parent = dirname(parent);
  }
  await mkdir(root, { recursive: true });
  return realpath(root);
}

type Model = NonNullable<Awaited<ReturnType<typeof createModel>>>;

export async function runAgent(
  request: RunRequest, config: Config, model: Model, signal: AbortSignal,
  log: (fields: object, message: string) => void,
) {
  const runId = randomUUID();
  const skill = skills[request.skill];
  const identity = { task_id: request.task_id, run_id: runId, skill: request.skill };
  const trace = {
    ...identity, skill_version: "",
    model: {
      provider: model.model.provider, id: model.model.id, thinking: model.thinking,
      max_tokens: model.model.maxTokens, context_window: model.model.contextWindow,
    },
    started_at: new Date().toISOString(), ended_at: "",
    model_requests: 0, usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 },
    tools: [] as Array<{ tool: string; duration_ms?: number; is_error: boolean }>,
    status: "running", stage: "workspace", error: undefined as string | undefined,
  };
  let session: Awaited<ReturnType<typeof createAgentSession>>["session"] | undefined;
  let prepared: Awaited<ReturnType<typeof skill.prepare>> | undefined;
  let unsubscribe: (() => void) | undefined;
  let workspace: string | undefined;
  let abortSession: Promise<void> | undefined;
  const stopSession = () => { if (session) abortSession ??= session.abort(); };

  try {
    const taskDir = join(config.runRoot, request.task_id);
    await mkdir(taskDir, { recursive: true });
    const actualTaskDir = await realpath(taskDir);
    if (relative(taskDir, actualTaskDir) !== "") {
      throw new RunError(500, "WORKSPACE_FAILED", "Invalid task directory");
    }
    const dir = join(actualTaskDir, runId);
    await mkdir(dir);
    await mkdir(join(dir, "trace"));
    workspace = dir;
    await mkdir(join(dir, "work"));
    const skillRoot = await realpath(skill.root);
    trace.skill_version = await skillVersion(skillRoot);
    log({ ...identity, model: trace.model, skill_version: trace.skill_version }, "agent run started");

    trace.stage = "prepare";
    prepared = await skill.prepare(config.python, dir, skillRoot, request.input, signal);
    trace.stage = "session";
    const settings = SettingsManager.inMemory();
    const agentDir = join(dir, "pi");
    const loader = new DefaultResourceLoader({
      cwd: dir, agentDir, settingsManager: settings,
      noSkills: true, additionalSkillPaths: [join(skillRoot, "SKILL.md")],
      noExtensions: true, noContextFiles: true, noPromptTemplates: true, noThemes: true,
      extensionFactories: [(pi) => {
        pi.on("before_provider_request", async () => { trace.model_requests += 1; });
      }],
    });
    await loader.reload();
    const { skills: loaded } = loader.getSkills();
    if (loaded.length !== 1 || loaded[0].name !== request.skill) {
      throw new RunError(500, "SKILL_LOAD_FAILED", "Pi did not load the requested skill");
    }

    signal.throwIfAborted();
    ({ session } = await createAgentSession({
      cwd: dir, agentDir, resourceLoader: loader, settingsManager: settings,
      sessionManager: SessionManager.inMemory(dir), modelRuntime: model.runtime,
      model: model.model, thinkingLevel: model.thinking,
      tools: prepared.tools.map(({ name }) => name), customTools: prepared.tools,
    }));
    unsubscribe = session.subscribe((event) => {
      if (event.type === "tool_execution_end") {
        trace.tools.push({ tool: event.toolName, duration_ms: event.durationMs, is_error: event.isError });
      }
      if (event.type === "message_end" && event.message.role === "assistant") {
        const usage = event.message.usage;
        for (const key of Object.keys(trace.usage) as Array<keyof typeof trace.usage>) trace.usage[key] += usage[key];
      }
    });
    await session.bindExtensions({});
    signal.addEventListener("abort", stopSession, { once: true });
    signal.throwIfAborted();
    trace.stage = "prompt";
    await session.prompt(prepared.prompt, { images: prepared.images, expandPromptTemplates: false });
    signal.throwIfAborted();

    const last = session.messages.findLast((message) => message.role === "assistant");
    if (!last || last.stopReason === "error" || last.stopReason === "aborted") {
      throw new RunError(502, "MODEL_FAILED", "The model request did not complete");
    }
    trace.stage = "delivery";
    const delivery = await prepared.accept();
    signal.throwIfAborted();
    trace.status = "succeeded";
    return { ...identity, status: trace.status, ...delivery, model_requests: trace.model_requests, usage: trace.usage };
  } catch (error) {
    const cause: unknown = signal.aborted ? signal.reason : error;
    const failure = cause instanceof RunError ? cause : new RunError(500, "RUN_FAILED", "Agent execution failed");
    trace.error = failure.code;
    trace.status = failure.status === 504 ? "timed_out" : failure.status === 499 ? "cancelled" : "failed";
    return { ...identity, status: trace.status, failure, model_requests: trace.model_requests, usage: trace.usage };
  } finally {
    signal.removeEventListener("abort", stopSession);
    const cleanup = await Promise.allSettled([abortSession, prepared?.close()]);
    unsubscribe?.();
    session?.dispose();
    trace.ended_at = new Date().toISOString();
    if (workspace) {
      await writeFile(join(workspace, "trace", "run.json"), JSON.stringify(trace, null, 2)).catch(() => {
        log(identity, "agent trace write failed");
      });
    }
    if (cleanup.some(({ status }) => status === "rejected")) log(identity, "agent cleanup failed");
    log({ ...identity, status: trace.status, stage: trace.stage, error: trace.error }, "agent run ended");
  }
}
