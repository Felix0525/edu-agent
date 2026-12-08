import Fastify, { LogController, type FastifyServerOptions } from "fastify";
import { createModel, loadConfig, type Config } from "./config.js";
import { runAgent, resolveRunRoot, type RunRequest } from "./agent/runner.js";
import { paperInputSchema } from "./tools/paper.js";
import { RunError } from "./agent/errors.js";

export async function createServer(config: Config = loadConfig(), logger: FastifyServerOptions["logger"] = false) {
  config = { ...config, runRoot: await resolveRunRoot(config.runRoot) };
  const model = await createModel(config);
  const app = Fastify({
    logger, logController: new LogController({ disableRequestLogging: true }), bodyLimit: 16 * 1024 * 1024,
    ajv: { customOptions: { coerceTypes: false, removeAdditional: false, useDefaults: false } },
  });
  const active = new Set<AbortController>();

  app.addHook("preClose", async () => {
    for (const run of active) run.abort(new RunError(499, "CANCELLED", "Server is shutting down"));
  });
  app.setErrorHandler((error, _request, reply) => {
    const status = error instanceof Error && "statusCode" in error && typeof error.statusCode === "number"
      ? error.statusCode : 500;
    const code = status === 413 ? "BODY_TOO_LARGE" : status < 500 ? "INVALID_REQUEST" : "INTERNAL_ERROR";
    return reply.code(status).send({ error: { code, message: status < 500 ? "Invalid request body" : "Internal error" } });
  });
  app.get("/health", async () => ({ status: "ok", model_configured: Boolean(model) }));

  app.post<{ Body: RunRequest }>("/api/v1/paper-analysis/run", {
    schema: {
      body: {
        type: "object", additionalProperties: false, required: ["task_id", "skill", "input"],
        properties: {
          task_id: { type: "string", pattern: "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$" },
          skill: { const: "paper-analysis" },
          input: paperInputSchema,
        },
      },
    },
  }, async (request, reply) => {
    if (/^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])$/i.test(request.body.task_id)) {
      return reply.code(400).send({ error: { code: "INVALID_TASK_ID", message: "Reserved task ID" } });
    }
    if (!model) return reply.code(503).send({ error: { code: "MODEL_NOT_CONFIGURED", message: "Set ARK_API_KEY and ARK_MODEL_ID" } });
    if (active.size >= config.concurrency) {
      return reply.code(429).send({ error: { code: "RUN_LIMIT_REACHED", message: "Concurrent run limit reached" } });
    }

    const controller = new AbortController();
    active.add(controller);
    const onClose = () => {
      if (!reply.raw.writableFinished) controller.abort(new RunError(499, "CANCELLED", "Client disconnected"));
    };
    reply.raw.once("close", onClose);
    if (reply.raw.destroyed) onClose();
    const timer = setTimeout(() => {
      controller.abort(new RunError(504, "RUN_TIMEOUT", "Agent execution exceeded its time limit"));
    }, config.timeout);
    timer.unref();
    try {
      const result = await runAgent(request.body, config, model, controller.signal,
        (fields, message) => request.log.info(fields, message));
      if ("failure" in result) {
        const { failure, ...body } = result;
        return reply.code(failure.status).send({ ...body, error: { code: failure.code, message: failure.message } });
      }
      return result;
    } finally {
      clearTimeout(timer);
      reply.raw.off("close", onClose);
      active.delete(controller);
    }
  });
  return app;
}

if (import.meta.main) {
  const config = loadConfig();
  const app = await createServer(config, true);
  for (const signal of ["SIGINT", "SIGTERM"] as const) process.once(signal, () => { void app.close(); });
  await app.listen({ host: config.host, port: config.port });
}
