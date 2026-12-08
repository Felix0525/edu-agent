// 仅在显式启用时记录与指定端点严格匹配的 DSH HTTP 请求。
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { performance } = require('node:perf_hooks');

const root = process.env.DSH_TRACE_DIR;
const endpoint = process.env.DSH_TRACE_ENDPOINT;
if (root && endpoint) install();

function install() {
  const requested = path.resolve(root);
  const target = new URL(endpoint);
  if (target.username || target.password || target.search || target.hash) {
    throw new Error('DSH_TRACE_ENDPOINT must not contain credentials, query or fragment');
  }
  const workspace = fs.realpathSync(process.cwd());
  function assertOutside(dest) {
    const relative = path.relative(workspace, dest);
    if (relative === '' || (!relative.startsWith('..' + path.sep) && relative !== '..' && !path.isAbsolute(relative))) {
      throw new Error('Trace directory must be outside the DSH working directory');
    }
  }
  assertOutside(requested);
  fs.mkdirSync(requested, { recursive: true, mode: 0o700 });
  const dest = fs.realpathSync(requested);
  assertOutside(dest);
  const run = path.join(dest, `${Date.now()}-${process.pid}`);
  fs.mkdirSync(run, { mode: 0o700 });
  const secrets = new Set(Object.entries(process.env)
    .filter(([key, value]) => /(?:API.?KEY|TOKEN|PASSWORD|SECRET)/i.test(key) && value.length >= 8)
    .map(([, value]) => value));
  const redact = input => {
    let result = input;
    for (const secret of secrets) result = result.split(secret).join('[REDACTED]');
    return result;
  };
  function save(file, data) {
    const temp = file + '.tmp';
    fs.writeFileSync(temp, data, { mode: 0o600 });
    fs.renameSync(temp, file);
  }
  const saveJson = (file, data) => save(file, JSON.stringify(data, null, 2));
  const digest = data => crypto.createHash('sha256').update(data).digest('hex');
  let tags = { session_id: null, turn: null, step: null };
  let tail = '';
  const write = process.stdout.write;
  process.stdout.write = function (chunk, ...args) {
    tail += String(chunk);
    const lines = tail.split('\n');
    tail = lines.pop().slice(-65536);
    for (const line of lines) {
      try {
        const event = JSON.parse(line);
        if (event.type === 'session') tags = { session_id: event.sessionId, turn: null, step: null };
        if (event.type === 'status' && event.phase === 'step_start') tags = { ...tags, turn: event.turn, step: event.step };
        if (event.type === 'status' && event.phase === 'turn_end') tags = { ...tags, step: null };
      } catch { /* stdout may also carry non-event diagnostics. */ }
    }
    return write.call(this, chunk, ...args);
  };
  let seq = 0;
  const delegate = globalThis.fetch;
  globalThis.fetch = async function (input, init) {
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url);
    if (url.href !== target.href || (init?.method ?? input.method ?? 'GET').toUpperCase() !== 'POST') {
      return delegate(input, init);
    }
    const observed = { ...tags };
    const id = ++seq;
    const body = typeof init?.body === 'string' ? init.body : await new Request(input, init).clone().text();
    const parsed = JSON.parse(body);
    const headers = new Headers(init?.headers ?? input.headers);
    // 鉴权通过实时环境提供。只保存影响请求解释的少数非认证头。
    for (const name of ['authorization', 'api-key', 'x-api-key', 'proxy-authorization']) {
      const value = headers.get(name)?.replace(/^Bearer\s+/i, '');
      if (value?.length >= 8) secrets.add(value);
    }
    const sanitized = redact(body);
    const folder = path.join(run, String(id).padStart(5, '0'));
    fs.mkdirSync(folder, { mode: 0o700 });
    const metadata = { ...observed, seq: id, endpoint: target.href, model: parsed.model, working_directory: workspace,
      lane: Array.isArray(parsed.tools) && parsed.tools.length ? 'agent' : 'no_tools',
      request_sha256: digest(sanitized), request_redacted: sanitized !== body,
      request_headers: Object.fromEntries(['accept', 'content-type', 'anthropic-version', 'openai-beta']
        .filter(name => headers.has(name)).map(name => [name, headers.get(name)])),
      started_at: new Date().toISOString() };
    saveJson(path.join(folder, 'request-meta.json'), metadata);
    save(path.join(folder, 'request.json'), sanitized);
    if (process.env.DSH_TRACE_SNAPSHOT === '1' && metadata.lane === 'agent') {
      // 不跟随链接。不把已知密钥文件和其他运行环境的状态复制进快照。
      fs.cpSync(workspace, path.join(folder, 'workspace'), { recursive: true, filter: source => {
        if (source === workspace) return true;
        if (/^(?:\.git|\.env(?:\..*)?|node_modules|\.solver-key|.*(?:credential|secret|api.?key).*|.*\.pem)$/i.test(path.basename(source))) return false;
        return !fs.lstatSync(source).isSymbolicLink();
      } });
    }
    const start = performance.now();
    let response;
    try {
      response = await delegate(input, init);
    } catch (error) {
      saveJson(path.join(folder, 'response-meta.json'), { elapsed_ms: performance.now() - start,
        error: redact(String(error)), complete: false });
      throw error;
    }
    const headersMs = performance.now() - start;
    const clone = response.clone();
    const chunks = [];
    let first = null;
    let error = null;
    const stream = clone.body?.getReader();
    async function drain() {
      try {
        if (stream) for (;;) {
          const read = await stream.read();
          if (read.done) break;
          if (first === null) first = performance.now() - start;
          chunks.push(Buffer.from(read.value));
        }
      } catch (failure) { error = redact(String(failure)); }
      const raw = Buffer.concat(chunks).toString('utf8');
      const safe = redact(raw);
      save(path.join(folder, 'response.raw'), safe);
      saveJson(path.join(folder, 'response-meta.json'), { status: response.status,
        content_type: response.headers.get('content-type'), request_id: response.headers.get('x-request-id'),
        headers_ms: headersMs, first_body_ms: first, elapsed_ms: performance.now() - start,
        complete: error === null, error, response_redacted: safe !== raw });
    }
    drain().catch(failure => process.stderr.write('DSH trace write failed: ' + redact(String(failure)) + '\n'));
    return response;
  };
}
