export interface Env {
  ML_META: KVNamespace;
  ORIGIN_URL: string;
}

/** Mirror of the registry's production pointer (written by the backend only). */
interface EdgePointer {
  version: string | null;
  status?: string;
  artifact_sha256?: string | null;
  pointer_revision?: number;
  avg_da?: number | null;
  avg_ic?: number | null;
  promoted_at?: string;
}

interface OriginPrediction {
  served_version_id?: string | null;
  status?: string;
  [k: string]: unknown;
}

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
} as const;

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...CORS_HEADERS },
  });
}

/** Seconds until 21:00 UTC (US market close). Min 60s. Skips to next weekday if past close. */
function ttlUntilMarketClose(): number {
  const now = new Date();
  const closeToday = new Date(now);
  closeToday.setUTCHours(21, 0, 0, 0);

  let ttl = Math.floor((closeToday.getTime() - now.getTime()) / 1000);
  if (ttl < 60) {
    closeToday.setUTCDate(closeToday.getUTCDate() + 1);
    const day = closeToday.getUTCDay();
    if (day === 0) closeToday.setUTCDate(closeToday.getUTCDate() + 1); // Sun → Mon
    if (day === 6) closeToday.setUTCDate(closeToday.getUTCDate() + 2); // Sat → Mon
    ttl = Math.floor((closeToday.getTime() - now.getTime()) / 1000);
  }
  return Math.max(60, ttl);
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    ctx.passThroughOnException();

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    const url = new URL(request.url);

    if (url.pathname === "/predict" && request.method === "GET") {
      const symbol = url.searchParams.get("symbol")?.toUpperCase();
      const horizonParam = url.searchParams.get("horizon");

      if (!symbol || !horizonParam) {
        return jsonResponse({ error: "symbol and horizon are required" }, 400);
      }

      const horizon = parseInt(horizonParam, 10);
      if (![1, 7, 30].includes(horizon)) {
        return jsonResponse({ error: "horizon must be 1, 7, or 30" }, 400);
      }

      // The governed production pointer lives in the backend registry. KV holds a
      // mirror of it, written by the backend with every promotion and rollback
      // (backend/ml/governance/edge.py). The origin's answer says which version it
      // actually served; when the two disagree the origin wins and nothing is cached.
      const pointer = await env.ML_META.get<EdgePointer>(`model:lstm_h${horizon}:production`, "json");
      const kvVersion = pointer?.version ?? null;

      // Cache lookup. The live version is part of the key, so a promotion or a
      // rollback (which rewrites the pointer key) stops yesterday's answers at once.
      const today = new Date().toISOString().slice(0, 10);
      const cacheKey = `prediction:${symbol}:${horizon}:${today}:${kvVersion ?? "none"}`;
      const cached = kvVersion !== null ? await env.ML_META.get(cacheKey, "json") : null;
      if (cached !== null) {
        return jsonResponse({ ...(cached as object), cached: true });
      }

      // Fetch from origin
      const originUrl = `${env.ORIGIN_URL}/api/v1/predictions/${encodeURIComponent(symbol)}?horizon=${horizon}`;
      const originResp = await fetch(originUrl, {
        headers: { "User-Agent": "quanttrade-ml-inference-worker/1.0" },
      });

      if (!originResp.ok) {
        return jsonResponse(
          { error: "prediction unavailable", symbol, horizon },
          originResp.status === 404 ? 404 : 502
        );
      }

      const prediction = await originResp.json() as OriginPrediction;
      const servedVersion = prediction.served_version_id ?? null;
      const consistent = servedVersion === kvVersion;
      const edge = { kv_version: kvVersion, served_version: servedVersion, consistent };

      if (servedVersion === null) {
        // No governed model answered (status: "not_ready", or an origin that predates
        // governance). Pass it through unchanged and never cache it.
        return jsonResponse({ ...prediction, cached: false, edge });
      }

      const result = {
        ...prediction,
        model_version: servedVersion,
        // Gate metrics come from the pointer mirror; shown only when it describes the served version.
        avg_da: consistent ? pointer?.avg_da : undefined,
        avg_ic: consistent ? pointer?.avg_ic : undefined,
        cached: false,
        edge,
      };

      if (consistent) {
        // Cache with TTL until market close
        const ttl = ttlUntilMarketClose();
        ctx.waitUntil(
          env.ML_META.put(cacheKey, JSON.stringify(result), { expirationTtl: ttl })
        );
      } else {
        console.error(
          `edge pointer mismatch for lstm_h${horizon}: KV ${kvVersion}, origin served ${servedVersion}`
        );
      }

      return jsonResponse(result);
    }

    if (url.pathname === "/health") {
      return jsonResponse({ status: "ok", worker: "quanttrade-ml-inference" });
    }

    return jsonResponse({ error: "not found" }, 404);
  },
};
