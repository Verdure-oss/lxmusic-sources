#!/usr/bin/env node
/**
 * Run every LX Music source in an isolated, browser-like VM and check whether
 * its musicUrl can actually be read for the standard 128k fixture and the six
 * quality tiers (lossless flac plus five high-quality tiers, three fixed tracks per platform).
 *
 * This is deliberately dependency-free: the workflow only needs Node.js.
 */

import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import crypto from "node:crypto";
import zlib from "node:zlib";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const FIXTURE_PATH = path.join(__dirname, "health_fixtures.json");

const PLATFORMS = [
  { id: "tx", name: "QQ音乐" },
  { id: "wy", name: "网易云音乐" },
  { id: "kg", name: "酷狗音乐" },
  { id: "kw", name: "酷我音乐" },
  { id: "mg", name: "咪咕音乐" },
];
const PLATFORM_IDS = PLATFORMS.map((p) => p.id);
const PLATFORM_SET = new Set(PLATFORM_IDS);
const SOURCE_QUALITY = ["128k", "320k", "flac", "flac24bit", "hires", "atmos", "atmos_plus", "master"];
const SOURCE_ACTION = ["musicUrl"];
const QUALITY = "128k";
const HIGH_QUALITIES = ["flac", "flac24bit", "hires", "atmos", "atmos_plus", "master"];
const HIGH_TRACK_COUNT = 3;

const TIMEOUTS = {
  evaluate: envMs("HEALTH_EVAL_TIMEOUT_MS", 5000),
  init: envMs("HEALTH_INIT_TIMEOUT_MS", 9000),
  request: envMs("HEALTH_REQUEST_TIMEOUT_MS", 20000),
  audio: envMs("HEALTH_AUDIO_TIMEOUT_MS", 15000),
};
const CONCURRENCY = Math.max(1, Math.min(12, Number(process.env.HEALTH_CONCURRENCY) || 6));
const BROWSER_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const DEBUG = process.env.HEALTH_DEBUG === "1";

function envMs(name, fallback) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

function debug(...args) {
  if (DEBUG) console.error("[health:debug]", ...args);
}

function log(...args) {
  console.log("[health]", ...args);
}

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (!arg.startsWith("--")) throw new Error(`unexpected argument: ${arg}`);
    const key = arg.slice(2);
    const value = argv[++i];
    if (value === undefined) throw new Error(`missing value for --${key}`);
    out[key] = value;
  }
  return out;
}

function beijingDate(iso) {
  const ms = new Date(iso).getTime();
  if (!Number.isFinite(ms)) throw new Error("invalid --now timestamp");
  return new Date(ms + 8 * 3600 * 1000).toISOString().slice(0, 10);
}

function truncate(text, max = 140) {
  const clean = String(text ?? "").replace(/\s+/g, " ").trim();
  return clean.length > max ? clean.slice(0, max - 1) + "…" : clean;
}

function sanitizeMessage(message) {
  return truncate(
    String(message ?? "")
      .replace(/https?:\/\/[^\s"'`<>]+/gi, "<url>")
      .replace(/(?:token|sign|key|auth|session)=([^&\s]+)/gi, "$1=<redacted>"),
    160,
  );
}

function reasonOf(err) {
  if (err == null) return "未知错误";
  const name = String(err.name || "");
  const message = String(err.message || err);
  if (name === "TimeoutError" || name === "AbortError" || /timeout|timed out|aborted|超时/i.test(message)) {
    return "超时";
  }
  const code = err.code || err.cause?.code;
  if (code && /^[A-Z][A-Z0-9_]+$/.test(String(code))) return `网络请求失败 (${code})`;
  if (/fetch failed/i.test(message)) return "网络请求失败";
  return sanitizeMessage(message) || "未知错误";
}

function withTimeout(promise, ms, label) {
  let timer;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${label}超时`)), ms);
    if (typeof timer.unref === "function") timer.unref();
  });
  return Promise.race([Promise.resolve(promise), guard]).finally(() => clearTimeout(timer));
}

function createStorage() {
  const map = new Map();
  const storage = {
    getItem(key) {
      key = String(key);
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(String(key), String(value));
    },
    removeItem(key) {
      map.delete(String(key));
    },
    clear() {
      map.clear();
    },
    key(index) {
      return [...map.keys()][index] ?? null;
    },
  };
  Object.defineProperty(storage, "length", { get: () => map.size });
  return storage;
}

function makeConsole() {
  const output = (...args) => debug("source console:", ...args.map((a) => String(a)));
  return {
    log: output,
    info: output,
    warn: output,
    error: output,
    debug: output,
    trace: output,
    table: output,
  };
}

/**
 * Mirrors the parts of lx-music-desktop's preload.js surface that custom
 * sources are allowed to use. Everything else stays outside the VM.
 */
function createHarness(label) {
  let isInited = false;
  let initedPayload = null;
  let initedResolve;
  const initedPromise = new Promise((resolve) => {
    initedResolve = resolve;
  });
  let showUpdateAlert = false;
  let requestHandler = null;
  const timers = new Set();
  const intervals = new Set();
  const aborts = new Set();

  const sandbox = {
    console: makeConsole(),
    navigator: {
      userAgent: BROWSER_UA,
      language: "zh-CN",
      languages: ["zh-CN", "zh"],
      platform: "Win32",
    },
    location: { href: "https://music.163.com/", protocol: "https:", host: "music.163.com" },
    localStorage: createStorage(),
    sessionStorage: createStorage(),
    URL,
    URLSearchParams,
    TextEncoder,
    TextDecoder,
    atob,
    btoa,
    AbortController,
    AbortSignal,
    Headers,
    Request,
    Response,
    FormData,
    Blob,
    structuredClone: (value) => structuredClone(value),
    crypto: globalThis.crypto,
    performance: { now: () => performance.now() },
    fetch: (input, init) => globalThis.fetch(input, init),
    queueMicrotask: (fn) => queueMicrotask(fn),
  };

  function addTimer(fn, ms, ...args) {
    const handle = setTimeout(() => {
      timers.delete(handle);
      try {
        fn(...args);
      } catch (err) {
        debug(`${label} timer callback failed:`, err);
      }
    }, Math.max(0, Number(ms) || 0));
    timers.add(handle);
    return handle;
  }
  function addInterval(fn, ms, ...args) {
    const handle = setInterval(() => {
      try {
        fn(...args);
      } catch (err) {
        debug(`${label} interval callback failed:`, err);
      }
    }, Math.max(1, Number(ms) || 1));
    intervals.add(handle);
    return handle;
  }
  sandbox.setTimeout = addTimer;
  sandbox.clearTimeout = (handle) => {
    timers.delete(handle);
    clearTimeout(handle);
  };
  sandbox.setInterval = addInterval;
  sandbox.clearInterval = (handle) => {
    intervals.delete(handle);
    clearInterval(handle);
  };

  function serializeBody(value) {
    if (value == null) return undefined;
    if (typeof value === "string") return value;
    if (Buffer.isBuffer(value) || value instanceof Uint8Array || value instanceof ArrayBuffer) return value;
    return JSON.stringify(value);
  }

  sandbox.lx = {
    EVENT_NAMES: { request: "request", inited: "inited", updateAlert: "updateAlert" },
    version: "2.0.0",
    env: "desktop",
    currentScriptInfo: { name: label, description: "", version: "", author: "", homepage: "", rawScript: "" },
    send(eventName, data) {
      if (eventName === "inited") {
        if (isInited) return Promise.reject(new Error("Script is inited"));
        isInited = true;
        initedPayload = data;
        initedResolve(data);
        return Promise.resolve();
      }
      if (eventName === "updateAlert") {
        if (showUpdateAlert) return Promise.reject(new Error("The update alert can only be called once."));
        showUpdateAlert = true;
        return Promise.resolve();
      }
      return Promise.reject(new Error("The event is not supported: " + eventName));
    },
    on(eventName, handler) {
      if (eventName === "request") {
        requestHandler = handler;
        return Promise.resolve();
      }
      return Promise.reject(new Error("The event is not supported: " + eventName));
    },
    request(url, options, callback) {
      if (typeof options === "function") {
        callback = options;
        options = {};
      }
      options = options || {};
      const method = String(options.method || "get").toUpperCase();
      const headers = { ...(options.headers || {}) };
      let payload;
      if (options.body) {
        payload = serializeBody(options.body);
        if (typeof options.body === "object" && !Buffer.isBuffer(options.body) && !(options.body instanceof Uint8Array)) {
          if (!Object.keys(headers).some((key) => key.toLowerCase() === "content-type")) headers["Content-Type"] = "application/json";
        }
      } else if (options.form) {
        if (typeof options.form === "string") payload = options.form;
        else if (typeof options.form.entries === "function") payload = new URLSearchParams(options.form.entries()).toString();
        else payload = new URLSearchParams(options.form).toString();
        if (!Object.keys(headers).some((key) => key.toLowerCase() === "content-type")) {
          headers["Content-Type"] = "application/x-www-form-urlencoded";
        }
      } else if (options.formData) {
        if (typeof options.formData.getBoundary === "function") payload = options.formData;
        else if (typeof options.formData.entries === "function") payload = new URLSearchParams(options.formData.entries()).toString();
        else payload = new URLSearchParams(options.formData).toString();
      }
      const controller = new AbortController();
      aborts.add(controller);
      const ms = Math.min(Math.max(Number(options.timeout) || 60000, 1), 60000);
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(ms)]);
      let finished = false;
      const done = () => {
        finished = true;
        aborts.delete(controller);
      };
      (async () => {
        let raw;
        let response;
        try {
          response = await fetch(url, {
            method,
            headers,
            body: method === "GET" || method === "HEAD" ? undefined : payload,
            signal,
          });
          raw = Buffer.from(await response.arrayBuffer());
        } catch (err) {
          if (finished) return;
          done();
          debug(`${label} lx.request failed:`, err);
          try {
            if (typeof callback === "function") callback.call(globalThis, err, null, null);
          } catch (callbackError) {
            debug(`${label} lx.request error callback threw:`, callbackError);
          }
          return;
        }
        if (finished) return;
        done();
        let body = raw.toString();
        const parsed = body;
        try {
          body = JSON.parse(parsed);
        } catch {}
        const resp = {
          statusCode: response.status,
          statusMessage: response.statusText,
          headers: Object.fromEntries(response.headers.entries()),
          bytes: raw.length,
          raw,
          body,
        };
        try {
          if (typeof callback === "function") callback.call(globalThis, null, resp, body);
        } catch (callbackError) {
          debug(`${label} lx.request callback threw:`, callbackError);
        }
      })().catch((err) => debug(`${label} lx.request task failed:`, err));
      return () => {
        if (!finished) controller.abort();
      };
    },
    utils: {
      crypto: {
        aesEncrypt(buffer, mode, key, iv) {
          const cipher = crypto.createCipheriv(mode, key, iv);
          return Buffer.concat([cipher.update(buffer), cipher.final()]);
        },
        rsaEncrypt(buffer, key) {
          buffer = Buffer.concat([Buffer.alloc(128 - buffer.length), buffer]);
          return crypto.publicEncrypt({ key, padding: crypto.constants.RSA_NO_PADDING }, buffer);
        },
        randomBytes(size) {
          return crypto.randomBytes(size);
        },
        md5(str) {
          return crypto.createHash("md5").update(str).digest("hex");
        },
      },
      buffer: {
        from(...args) {
          return Buffer.from(...args);
        },
        bufToString(buf, format) {
          return Buffer.from(buf, "binary").toString(format);
        },
      },
      zlib: {
        inflate(buf) {
          return new Promise((resolve, reject) => {
            zlib.inflate(buf, (err, data) => (err ? reject(err) : resolve(data)));
          });
        },
        deflate(data) {
          return new Promise((resolve, reject) => {
            zlib.deflate(data, (err, buf) => (err ? reject(err) : resolve(buf)));
          });
        },
      },
    },
  };

  vm.createContext(sandbox, {
    name: label,
    codeGeneration: { strings: true, wasm: false },
  });
  vm.runInContext(
    [
      "globalThis.window = globalThis;",
      "globalThis.self = globalThis;",
      "globalThis.globalThis = globalThis;",
      "globalThis.localStorage = localStorage;",
      "globalThis.sessionStorage = sessionStorage;",
    ].join("\n"),
    sandbox,
  );

  return {
    sandbox,
    initedPromise,
    get inited() {
      return isInited;
    },
    get initedPayload() {
      return initedPayload;
    },
    get requestHandler() {
      return requestHandler;
    },
    filterSources(info) {
      // Same filtering as preload.js handleInit().
      if (!info) throw new Error("未调用 lx.send(inited) 或未传初始化数据");
      if (!info.sources || typeof info.sources !== "object") throw new Error("初始化数据缺少 sources");
      const result = {};
      for (const platform of PLATFORM_IDS) {
        const userSource = info.sources[platform];
        if (!userSource || userSource.type !== "music") continue;
        if (!Array.isArray(userSource.actions) || !Array.isArray(userSource.qualitys)) {
          throw new Error(`音源 ${platform} 的 actions/qualitys 格式无效`);
        }
        result[platform] = {
          type: "music",
          actions: SOURCE_ACTION.filter((a) => userSource.actions.includes(a)),
          qualitys: SOURCE_QUALITY.filter((q) => userSource.qualitys.includes(q)),
        };
      }
      return result;
    },
    cleanup() {
      for (const handle of timers) clearTimeout(handle);
      for (const handle of intervals) clearInterval(handle);
      for (const controller of aborts) {
        try {
          controller.abort();
        } catch {}
      }
      timers.clear();
      intervals.clear();
      aborts.clear();
    },
  };
}

function looksLikeAudio(head, contentType) {
  const text = head.subarray(0, 300).toString("utf8").trimStart().toLowerCase();
  if (text.startsWith("<!doctype") || text.startsWith("<html") || text.startsWith("{")) return false;
  if (head.length === 0) return false;
  if (head.subarray(0, 3).toString("ascii") === "ID3") return true;
  if (head.subarray(0, 4).toString("ascii") === "fLaC") return true;
  if (head.subarray(0, 4).toString("ascii") === "OggS") return true;
  if (head.subarray(0, 8).toString("ascii") === "RIFF" && head.subarray(8, 12).toString("ascii") === "WAVE") return true;
  if (head.length >= 12 && head.subarray(4, 8).toString("ascii") === "ftyp") return true;
  if (head.subarray(0, 4).toString("ascii") === "MAC ") return true;
  if (head.subarray(0, 4).toString("ascii") === "ADIF") return true;
  if (head.length >= 2 && head[0] === 0xff && (head[1] & 0xe0) === 0xe0) return true;
  const ct = String(contentType || "").toLowerCase();
  if (ct.startsWith("audio/") || ct.includes("application/ogg") || ct.includes("audio/")) return true;
  return false;
}

async function verifyAudio(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    throw new Error("链接无法解析");
  }
  if (!["http:", "https:"].includes(parsed.protocol)) throw new Error("链接不是 http(s) URL");
  const controller = new AbortController();
  const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(TIMEOUTS.audio)]);
  let response;
  try {
    response = await fetch(parsed, {
      method: "GET",
      redirect: "follow",
      headers: { Range: "bytes=0-65535", "User-Agent": BROWSER_UA, Accept: "*/*" },
      signal,
    });
    if (response.status !== 200 && response.status !== 206) {
      try {
        await response.body?.cancel();
      } catch {}
      throw new Error(`音频地址 HTTP ${response.status}`);
    }
    const reader = response.body?.getReader();
    if (!reader) throw new Error("音频响应没有正文");
    const chunks = [];
    let total = 0;
    while (total < 65536) {
      const { done, value } = await reader.read();
      if (done) break;
      const chunk = Buffer.from(value);
      chunks.push(chunk);
      total += chunk.length;
      if (total >= 65536) break;
    }
    try {
      await reader.cancel();
    } catch {}
    const head = Buffer.concat(chunks);
    if (head.length === 0) throw new Error("音频为空");
    if (!looksLikeAudio(head, response.headers.get("content-type"))) throw new Error("返回内容不是音频");
  } catch (err) {
    if (err?.name === "TimeoutError" || err?.name === "AbortError") throw new Error("读取音频超时");
    throw err;
  }
}

async function runSource(job, previous, fixture, nowIso, today) {
  const started = performance.now();
  let harness;
  let initError = null;
  let results = {};
  let initedPayload = null;
  let high = null;

  try {
    harness = createHarness(job.name || job.id);
    const code = fs.readFileSync(job.file, "utf8").replace(/^\uFEFF/, "");
    try {
      const script = new vm.Script(code, { filename: `${job.id}.js` });
      script.runInContext(harness.sandbox, { timeout: TIMEOUTS.evaluate });
    } catch (err) {
      initError = `脚本执行失败：${reasonOf(err)}`;
      debug(`${job.id} evaluate failed`, err);
    }
    if (!initError) {
      if (harness.inited) initedPayload = harness.initedPayload;
      else {
        try {
          initedPayload = await withTimeout(harness.initedPromise, TIMEOUTS.init, "初始化");
        } catch (err) {
          initError = reasonOf(err);
        }
      }
    }
    let definitions = {};
    if (!initError) {
      try {
        definitions = harness.filterSources(initedPayload);
      } catch (err) {
        initError = reasonOf(err);
      }
    }

    if (initError) {
      for (const platform of PLATFORMS) {
        results[platform.id] = { status: "fail", error: `初始化失败：${sanitizeMessage(initError)}` };
      }
    } else {
      for (const platform of PLATFORMS) {
        const definition = definitions[platform.id];
        if (!definition) {
          results[platform.id] = { status: "untested" };
          continue;
        }
        if (!definition.actions.includes("musicUrl") || !definition.qualitys.includes(QUALITY)) {
          results[platform.id] = { status: "untested" };
          continue;
        }
        const start = performance.now();
        try {
          if (typeof harness.requestHandler !== "function") throw new Error("未注册 request 处理器");
          const returned = harness.requestHandler.call(harness.sandbox, {
            source: platform.id,
            action: "musicUrl",
            info: { type: QUALITY, musicInfo: structuredClone(fixture.platforms[platform.id]) },
          });
          const response = await withTimeout(Promise.resolve(returned), TIMEOUTS.request, "请求");
          if (typeof response !== "string") throw new Error("未返回链接");
          if (response.length === 0) throw new Error("返回空链接");
          if (response.length > 2048) throw new Error("链接超过 2048 字符");
          if (!/^https?:/.test(response)) throw new Error("链接不是 http(s) URL");
          debug(`${job.id} ${platform.id} url:`, response.replace(/([?&](?:token|sign|key|auth)=)[^&]+/gi, "$1=<redacted>"));
          await verifyAudio(response);
          results[platform.id] = {
            status: "pass",
            latencyMs: Math.max(1, Math.round(performance.now() - start)),
          };
        } catch (err) {
          debug(`${job.id} ${platform.id} failed:`, err);
          results[platform.id] = {
            status: "fail",
            latencyMs: Math.max(1, Math.round(performance.now() - start)),
            error: reasonOf(err),
          };
        }
      }

      // Strict quality pass: for each declared high-quality tier, try three
      // fixed platform-specific tracks. A tier is only credited when the URL
      // is returned and the audio bytes are readable, just like 128k above.
      high = { tiers: {} };
      for (const tier of HIGH_QUALITIES) high.tiers[tier] = { byPlatform: {} };
      for (const platform of PLATFORMS) {
        const definition = definitions[platform.id];
        const tracks = (fixture.high?.platforms?.[platform.id] || []).slice(0, HIGH_TRACK_COUNT);
        for (const tier of HIGH_QUALITIES) {
          const out = high.tiers[tier].byPlatform;
          if (!definition || !definition.actions.includes("musicUrl") || !definition.qualitys.includes(tier) || tracks.length === 0) {
            out[platform.id] = { status: "untested", passed: 0, failed: 0, total: HIGH_TRACK_COUNT, latencySumMs: 0, tracks: [] };
            continue;
          }
          let passed = 0;
          let failed = 0;
          let latencySumMs = 0;
          const trackResults = [];
          for (const track of tracks) {
            const start = performance.now();
            try {
              if (typeof harness.requestHandler !== "function") throw new Error("未注册 request 处理器");
              const returned = harness.requestHandler.call(harness.sandbox, {
                source: platform.id,
                action: "musicUrl",
                info: { type: tier, musicInfo: structuredClone(track) },
              });
              const response = await withTimeout(Promise.resolve(returned), TIMEOUTS.request, "请求");
              if (typeof response !== "string") throw new Error("未返回链接");
              if (response.length === 0) throw new Error("返回空链接");
              if (response.length > 2048) throw new Error("链接超过 2048 字符");
              if (!/^https?:/.test(response)) throw new Error("链接不是 http(s) URL");
              await verifyAudio(response);
              const latencyMs = Math.max(1, Math.round(performance.now() - start));
              passed++;
              latencySumMs += latencyMs;
              trackResults.push({ name: track.name || "", status: "pass", latencyMs });
            } catch (err) {
              failed++;
              trackResults.push({ name: track.name || "", status: "fail", latencyMs: Math.max(1, Math.round(performance.now() - start)), error: reasonOf(err) });
            }
          }
          out[platform.id] = {
            status: passed === tracks.length ? "pass" : (passed > 0 ? "partial" : "fail"),
            passed,
            failed,
            total: tracks.length,
            latencySumMs,
            tracks: trackResults,
          };
        }
      }
    }
  } catch (err) {
    debug(`${job.id} harness failure`, err);
    initError = `检测器错误：${reasonOf(err)}`;
    results = {};
    for (const platform of PLATFORMS) {
      results[platform.id] = { status: "fail", error: initError };
    }
  } finally {
    if (harness) harness.cleanup();
  }

  const platforms = {};
  let pass = 0;
  let fail = 0;
  let untested = 0;
  for (const platform of PLATFORMS) {
    const id = platform.id;
    const r = results[id] || { status: "untested" };
    const prevPlatform = previous?.platforms?.[id];
    if (r.status === "pass") {
      pass++;
      platforms[id] = {
        status: "pass",
        latencyMs: r.latencyMs,
        consecutiveFailures: 0,
      };
    } else if (r.status === "fail") {
      fail++;
      let consecutiveFailures = 1;
      if (
        prevPlatform?.status === "fail" &&
        Number.isFinite(prevPlatform.consecutiveFailures) &&
        prevPlatform.consecutiveFailures > 0
      ) {
        consecutiveFailures =
          prevPlatform.lastFailureDate === today ? prevPlatform.consecutiveFailures : prevPlatform.consecutiveFailures + 1;
      }
      platforms[id] = {
        status: "fail",
        latencyMs: r.latencyMs ?? null,
        consecutiveFailures,
        lastFailureDate: today,
        error: sanitizeMessage(r.error || "失败"),
      };
    } else {
      untested++;
      platforms[id] = { status: "untested" };
    }
  }

  let consecutiveFailures = 0;
  if (pass === 0 && fail > 0) {
    const previousStreak = Number(previous?.consecutiveFailures) || 0;
    if (previous && previous.passedPlatforms === 0 && previousStreak > 0) {
      consecutiveFailures = previous.lastFailureDate === today ? previousStreak : previousStreak + 1;
    } else {
      consecutiveFailures = 1;
    }
  }

  return {
    sha256: job.sha256,
    checkedAt: nowIso,
    durationMs: Math.max(1, Math.round(performance.now() - started)),
    passedPlatforms: pass,
    failedPlatforms: fail,
    untestedPlatforms: untested,
    consecutiveFailures,
    lastFailureDate: consecutiveFailures > 0 ? today : null,
    suspectedDead: consecutiveFailures >= 2,
    initError: initError ? sanitizeMessage(initError) : null,
    platforms,
    high,
  };
}

async function runPool(items, concurrency, worker) {
  let next = 0;
  const runners = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (true) {
      const index = next++;
      if (index >= items.length) return;
      await worker(items[index], index);
    }
  });
  await Promise.all(runners);
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.jobs || !args.state) throw new Error("usage: health_test.mjs --jobs <file> --state <file> [--only id,id] [--now ISO]");
  const jobsInput = JSON.parse(fs.readFileSync(args.jobs, "utf8"));
  let jobs = Array.isArray(jobsInput) ? jobsInput : jobsInput.jobs;
  if (!Array.isArray(jobs)) throw new Error("jobs file must contain an array");
  if (args.only) {
    const wanted = new Set(String(args.only).split(",").map((s) => s.trim()).filter(Boolean));
    jobs = jobs.filter((job) => wanted.has(job.id) || wanted.has(job.name));
  }
  for (const job of jobs) {
    if (!job.id || !job.file || !fs.existsSync(job.file)) throw new Error(`invalid job: ${JSON.stringify(job)}`);
  }

  const fixture = JSON.parse(fs.readFileSync(FIXTURE_PATH, "utf8"));
  for (const platform of PLATFORMS) {
    if (!fixture.platforms?.[platform.id]) throw new Error(`fixture missing platform: ${platform.id}`);
  }
  const nowIso = args.now ? new Date(args.now).toISOString() : new Date().toISOString();
  const today = beijingDate(nowIso);

  let previous = null;
  if (fs.existsSync(args.state)) {
    try {
      const parsed = JSON.parse(fs.readFileSync(args.state, "utf8"));
      if ((parsed?.version === 1 || parsed?.version === 2) && parsed.sources && typeof parsed.sources === "object") previous = parsed;
    } catch (err) {
      debug("ignoring unreadable previous state:", err);
    }
  }

  const sources = {};
  let completed = 0;
  await runPool(jobs, CONCURRENCY, async (job) => {
    const record = await runSource(job, previous?.sources?.[job.id], fixture, nowIso, today);
    sources[job.id] = record;
    completed++;
    log(
      `${completed}/${jobs.length} ${job.id} ${truncate(job.name || "", 32)} — ${record.passedPlatforms}/5 通过` +
        (record.suspectedDead ? " · 连续失败，疑似失效" : "") +
        (record.initError ? " · 初始化失败" : ""),
    );
  });

  // Keep the state in the same order as the jobs file for deterministic diffs.
  const orderedSources = {};
  for (const job of jobs) orderedSources[job.id] = sources[job.id];

  const summary = {
    total: jobs.length,
    withAnyPass: 0,
    suspectedDead: 0,
    byPlatform: {},
  };
  for (const platform of PLATFORMS) {
    summary.byPlatform[platform.id] = { pass: 0, fail: 0, untested: 0, suspected: 0 };
  }
  for (const record of Object.values(orderedSources)) {
    if (record.passedPlatforms > 0) summary.withAnyPass++;
    if (record.suspectedDead) summary.suspectedDead++;
    for (const platform of PLATFORMS) {
      const status = record.platforms[platform.id].status;
      summary.byPlatform[platform.id][status]++;
      const platformRecord = record.platforms[platform.id];
      if (platformRecord.status === "fail" && platformRecord.consecutiveFailures >= 2) {
        summary.byPlatform[platform.id].suspected++;
      }
    }
  }

  const state = {
    version: 2,
    testedAt: nowIso,
    testDate: today,
    quality: QUALITY,
    highQualities: HIGH_QUALITIES,
    fixture: fixture.song,
    platforms: PLATFORMS,
    summary,
    sources: orderedSources,
  };
  fs.writeFileSync(args.state, JSON.stringify(state, null, 2) + "\n", "utf8");
  log(`summary: ${summary.withAnyPass}/${jobs.length} sources with any passing platform; ${summary.suspectedDead} suspected dead`);
}

process.on("unhandledRejection", (reason) => {
  debug("unhandled rejection from a source:", reason);
});

main().catch((err) => {
  console.error("[health] FATAL:", err?.stack || err);
  process.exitCode = 1;
});
