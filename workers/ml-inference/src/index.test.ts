import { describe, it, expect, vi, beforeEach } from "vitest";
import workerExport from "./index";

// ── Minimal KV stub ──────────────────────────────────────────────────────────
function makeKv(store: Record<string, string> = {}) {
  return {
    async get(key: string, type?: string) {
      const v = store[key];
      if (v === undefined) return null;
      if (type === "json") return JSON.parse(v);
      return v;
    },
    async put(key: string, value: string, _opts?: unknown) {
      store[key] = value;
    },
    async delete(key: string) { delete store[key]; },
    async list() { return { keys: [], list_complete: true, cursor: "" }; },
    async getWithMetadata(key: string) { return { value: null, metadata: null }; },
  };
}

// ── Minimal ExecutionContext stub ─────────────────────────────────────────────
function makeCtx() {
  return {
    waitUntil: vi.fn(),
    passThroughOnException: vi.fn(),
  };
}

// ── Helper ───────────────────────────────────────────────────────────────────
function makeReq(path: string, method = "GET") {
  return new Request(`https://worker.example.com${path}`, { method });
}

const ORIGIN = "https://api.example.com";
const AAPL_PREDICTION = { symbol: "AAPL", horizon: 1, direction: "up", confidence: 0.72 };

// ── Tests ────────────────────────────────────────────────────────────────────

describe("OPTIONS (CORS preflight)", () => {
  it("returns 204", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/predict", "OPTIONS"), env as any, makeCtx() as any);
    expect(resp.status).toBe(204);
  });
});

describe("GET /predict — validation", () => {
  it("400 when symbol missing", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/predict?horizon=1"), env as any, makeCtx() as any);
    expect(resp.status).toBe(400);
    const body = await resp.json() as any;
    expect(body.error).toMatch(/symbol/i);
  });

  it("400 when horizon missing", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL"), env as any, makeCtx() as any);
    expect(resp.status).toBe(400);
  });

  it("400 when horizon invalid (5)", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=5"), env as any, makeCtx() as any);
    expect(resp.status).toBe(400);
  });
});

const POINTER_V2 = { version: "v2", status: "governed", avg_da: 0.56, avg_ic: 0.06 };
const pointerKey = (h: number) => `model:lstm_h${h}:production`;
const cacheKeyFor = (sym: string, h: number, version: string) =>
  `prediction:${sym}:${h}:${new Date().toISOString().slice(0, 10)}:${version}`;

function stubOrigin(body: unknown, status = 200) {
  const f = vi.fn().mockResolvedValue(
    new Response(typeof body === "string" ? body : JSON.stringify(body), {
      status, headers: { "Content-Type": "application/json" },
    })
  );
  vi.stubGlobal("fetch", f);
  return f;
}

describe("GET /predict — cache hit", () => {
  beforeEach(() => { vi.unstubAllGlobals(); });

  it("returns cached:true when the cache entry is for the live version", async () => {
    const kv = makeKv({
      [pointerKey(1)]: JSON.stringify(POINTER_V2),
      [cacheKeyFor("AAPL", 1, "v2")]: JSON.stringify({ ...AAPL_PREDICTION, served_version_id: "v2" }),
    });
    const f = stubOrigin({});
    const env = { ML_META: kv, ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/predict?symbol=aapl&horizon=1"), env as any, makeCtx() as any);
    const body = await resp.json() as any;
    expect(body.cached).toBe(true);
    expect(body.symbol).toBe("AAPL");
    expect(f).not.toHaveBeenCalled();
  });

  it("a rollback (pointer key rewritten) stops the old version's cached answers", async () => {
    const kv = makeKv({
      [pointerKey(1)]: JSON.stringify({ ...POINTER_V2, version: "v1" }),                 // rolled back to v1
      [cacheKeyFor("AAPL", 1, "v2")]: JSON.stringify({ ...AAPL_PREDICTION, served_version_id: "v2" }),
    });
    stubOrigin({ ...AAPL_PREDICTION, served_version_id: "v1" });
    const env = { ML_META: kv, ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=1"), env as any, makeCtx() as any);
    const body = await resp.json() as any;
    expect(body.cached).toBe(false);
    expect(body.model_version).toBe("v1");
    expect(body.edge).toEqual({ kv_version: "v1", served_version: "v1", consistent: true });
  });
});

describe("GET /predict — cache miss (origin fetch)", () => {
  beforeEach(() => { vi.unstubAllGlobals(); });

  it("serves the origin's governed version and caches it when KV agrees", async () => {
    const store: Record<string, string> = { [pointerKey(1)]: JSON.stringify(POINTER_V2) };
    const kv = makeKv(store);
    const ctx = makeCtx();
    ctx.waitUntil.mockImplementation((p: Promise<unknown>) => p);
    stubOrigin({ ...AAPL_PREDICTION, served_version_id: "v2", model_version: "v2" });
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=1"), { ML_META: kv, ORIGIN_URL: ORIGIN } as any, ctx as any);
    const body = await resp.json() as any;
    expect(body.cached).toBe(false);
    expect(body.model_version).toBe("v2");
    expect(body.avg_da).toBe(0.56);
    expect(body.edge.consistent).toBe(true);
    await Promise.all(ctx.waitUntil.mock.calls.map((c: unknown[]) => c[0]));
    expect(store[cacheKeyFor("AAPL", 1, "v2")]).toBeDefined();
  });

  it("KV pointer stale after a failed edge write: the origin's version wins, is flagged, and is not cached", async () => {
    const store: Record<string, string> = { [pointerKey(1)]: JSON.stringify(POINTER_V2) };
    const ctx = makeCtx();
    stubOrigin({ ...AAPL_PREDICTION, served_version_id: "v3" });
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=1"), { ML_META: makeKv(store), ORIGIN_URL: ORIGIN } as any, ctx as any);
    const body = await resp.json() as any;
    expect(body.model_version).toBe("v3");                    // never the KV value, never "unknown"
    expect(body.edge).toEqual({ kv_version: "v2", served_version: "v3", consistent: false });
    expect(body.avg_da).toBeUndefined();                      // v2's metrics are not shown for v3
    expect(ctx.waitUntil).not.toHaveBeenCalled();
    expect(Object.keys(store)).toEqual([pointerKey(1)]);
  });

  it("not_ready from the origin is passed through and never cached, even with a KV pointer", async () => {
    const store: Record<string, string> = { [pointerKey(7)]: JSON.stringify(POINTER_V2) };
    const ctx = makeCtx();
    stubOrigin({ symbol: "AAPL", horizon: 7, status: "not_ready", served_version_id: null,
                 governance: { status: "artifact_hash_mismatch", governed: false } });
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=7"), { ML_META: makeKv(store), ORIGIN_URL: ORIGIN } as any, ctx as any);
    const body = await resp.json() as any;
    expect(body.status).toBe("not_ready");
    expect(body.model_version).toBeUndefined();
    expect(body.edge).toEqual({ kv_version: "v2", served_version: null, consistent: false });
    expect(ctx.waitUntil).not.toHaveBeenCalled();
  });

  it("no pointer and no governed model: consistent, not cached", async () => {
    const ctx = makeCtx();
    stubOrigin({ symbol: "AAPL", horizon: 1, status: "not_ready", served_version_id: null });
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=1"), { ML_META: makeKv(), ORIGIN_URL: ORIGIN } as any, ctx as any);
    const body = await resp.json() as any;
    expect(body.cached).toBe(false);
    expect(body.edge).toEqual({ kv_version: null, served_version: null, consistent: true });
    expect(ctx.waitUntil).not.toHaveBeenCalled();
  });

  it("a tombstone pointer (version null) is treated as no governed model", async () => {
    const kv = makeKv({ [pointerKey(1)]: JSON.stringify({ version: null, status: "no_governed_model" }) });
    stubOrigin({ symbol: "AAPL", horizon: 1, status: "not_ready", served_version_id: null });
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=1"), { ML_META: kv, ORIGIN_URL: ORIGIN } as any, makeCtx() as any);
    expect(((await resp.json()) as any).edge.consistent).toBe(true);
  });

  it("returns 502 when origin returns non-2xx (not 404)", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    stubOrigin("error", 503);
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=7"), env as any, makeCtx() as any);
    expect(resp.status).toBe(502);
  });

  it("returns 404 when origin returns 404", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    stubOrigin("not found", 404);
    const resp = await workerExport.fetch(makeReq("/predict?symbol=AAPL&horizon=30"), env as any, makeCtx() as any);
    expect(resp.status).toBe(404);
  });
});

describe("GET /health", () => {
  it("returns 200 with status ok", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/health"), env as any, makeCtx() as any);
    expect(resp.status).toBe(200);
    const body = await resp.json() as any;
    expect(body.status).toBe("ok");
  });
});

describe("Unknown routes", () => {
  it("returns 404 for unknown path", async () => {
    const env = { ML_META: makeKv(), ORIGIN_URL: ORIGIN };
    const resp = await workerExport.fetch(makeReq("/unknown"), env as any, makeCtx() as any);
    expect(resp.status).toBe(404);
  });
});
