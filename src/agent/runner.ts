import { createAgentSession, DefaultResourceLoader, SessionManager, SettingsManager } from "@earendil-works/pi-coding-agent";
import { mkdir, realpath, writeFile } from "node:fs/promises";
import { dirname, join, relative } from "node:path";
import { randomUUID } from "node:crypto";
import { projectRoot, type Config, type createModel } from "../config.js";
import { paperSkill, preparePaper, type PaperInput } from "../tools/paper.js";
import { paperArgs } from "../tools/paper-trace.js";
import { RunError } from "./errors.js";
import { imageEnd, imageStart, type ImageBatch } from "./image-trace.js";
import { ReasoningLog } from "./reasoning-log.js";
import { TurnRecorder, type ToolRecord } from "./turn-trace.js";
import { readErrorCode, skillVersion, within } from "./workspace.js";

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
  const started = performance.now();
  const elapsed = () => Math.round(performance.now() - started);
  const reasoningLog = config.reasoningLog ? new ReasoningLog(
    join(config.runRoot, request.task_id, runId, "trace", "reasoning.jsonl"),
    () => log(identity, "agent reasoning log write failed"),
  ) : undefined;
  const recorder = new TurnRecorder(elapsed, reasoningLog);
  const startup: { workspace_ms?: number; prepare_ms?: number; session_ms?: number; images?: ImageBatch } = {};
  let agentStart: number | undefined;
  const documents = new Set<string>();
  const trace = {
    ...identity, skill_version: "",
    model: {
      provider: model.model.provider, id: model.model.id, thinking: model.thinking,
      max_tokens: model.model.maxTokens, context_window: model.model.contextWindow,
    },
    started_at: new Date().toISOString(), ended_at: "",
    model_requests: 0, usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 },
    tools: [] as ToolRecord[], turns: recorder.turns, startup,
    status: "running", stage: "workspace", error: undefined as string | undefined,
  };
  let session: Awaited<ReturnType<typeof createAgentSession>>["session"] | undefined;
  let prepared: Awaited<ReturnType<typeof skill.prepare>> | undefined;
  let unsubscribe: (() => void) | undefined;
  let workspace: string | undefined;
  let abortSession: Promise<void> | undefined;
  const stopSession = () => { if (session) abortSession ??= session.abort(); };
  const progress = (fields: object, message: string) => {
    if (config.progressLog) log({ ...identity, ...fields }, message);
  };
  const heartbeat = config.progressLog ? setInterval(() => {
    progress({
      stage: trace.stage,
      elapsed_ms: Math.round(performance.now() - started),
      model_requests: trace.model_requests,
      tools_finished: trace.tools.length,
    }, "agent run still running");
  }, 30_000) : undefined;
  heartbeat?.unref();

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
    trace.skill_version = await skillVersion(skillRoot, documents);
    log({ ...identity, model: trace.model, skill_version: trace.skill_version }, "agent run started");

    trace.stage = "prepare";
    startup.workspace_ms = elapsed();
    const settings = SettingsManager.inMemory();
    const defaultResize = settings.getImageAutoResize() && !model.model.inputLimits?.images?.resize;
    prepared = await skill.prepare(config.python, dir, skillRoot, request.input, signal, defaultResize);
    const sessionStart = elapsed();
    startup.prepare_ms = sessionStart - startup.workspace_ms;
    trace.stage = "session";
    const agentDir = join(dir, "pi");
    const loader = new DefaultResourceLoader({
      cwd: dir, agentDir, settingsManager: settings,
      noSkills: true, additionalSkillPaths: [join(skillRoot, "SKILL.md")],
      noExtensions: true, noContextFiles: true, noPromptTemplates: true, noThemes: true,
      extensionFactories: [(pi) => {
        pi.on("before_agent_start", event => {
          if (event.messageType === "user" && !startup.images) {
            startup.images = imageStart(event.images, elapsed(), { preview: prepared?.previewMs });
          }
        });
        pi.on("tool_result", event => recorder.toolResult(event.toolCallId, event.content, event.details));
        pi.on("before_provider_request", event => {
          recorder.request(event.payload);
          trace.model_requests += 1;
          progress({ model_requests: trace.model_requests }, "agent model request started");
        });
        pi.on("after_provider_response", event => recorder.response(event.status));
        pi.on("provider_stream_event", event => recorder.chunk(event.data));
      }],
    });
    await loader.reload();
    const { skills: loaded } = loader.getSkills();
    if (loaded.length !== 1 || loaded[0].name !== request.skill) {
      throw new RunError(500, "SKILL_LOAD_FAILED", "Pi did not load the requested skill");
    }

    signal.throwIfAborted();
    const toolNames = prepared.tools.map(({ name }) => name);
    ({ session } = await createAgentSession({
      cwd: dir, agentDir, resourceLoader: loader, settingsManager: settings,
      sessionManager: SessionManager.inMemory(dir), modelRuntime: model.runtime,
      model: model.model, thinkingLevel: model.thinking,
      tools: toolNames, customTools: prepared.tools,
    }));
    unsubscribe = session.subscribe((event) => {
      // Pi normalizes the initial attachments before agent_start. The resulting
      // user blocks arrive just after turn_start, so stop the clock separately.
      if (event.type === "agent_start") agentStart ??= elapsed();
      if (event.type === "message_start" && event.message.role === "user" && agentStart !== undefined) {
        imageEnd(startup.images, event.message.content, agentStart);
      }
      if (event.type === "auto_retry_start") recorder.retry(event.attempt);
      if (event.type === "turn_start") recorder.start();
      if (event.type === "turn_end") recorder.end();
      if (event.type === "tool_execution_start") {
        const tool = toolNames.includes(event.toolName) ? event.toolName : "unknown";
        recorder.toolStart(event.toolCallId, tool, paperArgs(tool, event.args, dir, documents));
        progress({ tool }, "agent tool started");
      }
      if (event.type === "tool_execution_end") {
        const tool = toolNames.includes(event.toolName) ? event.toolName : "unknown";
        const record = {
          tool, duration_ms: event.durationMs, is_error: event.isError,
          ...(tool === "read" && event.isError ? { error_code: readErrorCode(event.result) } : {}),
        };
        recorder.toolEnd(event.toolCallId, record, event.result);
        trace.tools.push(record);
        progress(record, "agent tool ended");
      }
      if (event.type === "message_end" && event.message.role === "assistant") {
        const usage = recorder.assistant(event.message);
        if (usage) {
          for (const key of Object.keys(trace.usage) as Array<keyof typeof trace.usage>) trace.usage[key] += usage[key];
        }
        progress({
          model_requests: trace.model_requests,
          stop_reason: event.message.stopReason,
          usage: { ...trace.usage },
        }, "agent model turn ended");
      }
    });
    await session.bindExtensions({});
    signal.addEventListener("abort", stopSession, { once: true });
    signal.throwIfAborted();
    trace.stage = "prompt";
    startup.session_ms = elapsed() - sessionStart;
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
    clearInterval(heartbeat);
    signal.removeEventListener("abort", stopSession);
    const cleanup = await Promise.allSettled([abortSession, prepared?.close()]);
    unsubscribe?.();
    session?.dispose();
    await recorder.close();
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
