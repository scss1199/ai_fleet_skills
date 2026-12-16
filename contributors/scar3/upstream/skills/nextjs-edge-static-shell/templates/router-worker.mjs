import { WorkerEntrypoint } from "cloudflare:workers";

function createHeaderAwareAssetsBinding(assets) {
  return {
    async fetch(input, init) {
      const request = input instanceof Request ? input : new Request(input, init);
      if (request.headers.get("rsc") !== "1") return assets.fetch(request);

      const url = new URL(request.url);
      const pathname = url.pathname.replace(/\/$/, "") || "/index";
      if (!pathname.endsWith(".rsc")) url.pathname = `${pathname}.rsc`;

      const response = await assets.fetch(new Request(url, request));
      if (response.status === 404) return response;

      const headers = new Headers(response.headers);
      headers.set("Content-Type", "text/x-component");
      headers.set(
        "Vary",
        "RSC, Next-Router-State-Tree, Next-Router-Prefetch, Next-Router-Segment-Prefetch, Next-Url",
      );
      return new Response(response.body, {
        status: response.status,
        statusText: response.statusText,
        headers,
      });
    },
  };
}

function markBoundary(response, boundary) {
  const headers = new Headers(response.headers);
  headers.set("X-Worker-Boundary", boundary);
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

export default class extends WorkerEntrypoint {
  async fetch(request) {
    const url = new URL(request.url);
    const canBeStatic = (request.method === "GET" || request.method === "HEAD")
      && !url.pathname.startsWith("/api/");
    if (canBeStatic && this.env.ASSETS) {
      const assets = createHeaderAwareAssetsBinding(this.env.ASSETS);
      const response = await assets.fetch(request);
      if (response.status !== 404) return markBoundary(response, "router");
    }

    if (!this.env.DEFAULT_WORKER) {
      return new Response("worker_route_unbound", { status: 503 });
    }

    const routed = new Request(request);
    if (this.env.SERVER_VERSION_ID && this.env.SERVER_SERVICE_NAME) {
      routed.headers.set(
        "Cloudflare-Workers-Version-Overrides",
        `${this.env.SERVER_SERVICE_NAME}="${this.env.SERVER_VERSION_ID}"`,
      );
    }
    const response = await this.env.DEFAULT_WORKER.fetch(routed, {
      redirect: "manual",
      cf: { cacheEverything: false },
    });
    return markBoundary(response, "server");
  }
}
