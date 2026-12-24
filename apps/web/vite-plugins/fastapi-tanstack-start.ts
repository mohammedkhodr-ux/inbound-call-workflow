import { fileURLToPath } from "node:url";

import { loadEnv } from "vite-plus";
import type { Plugin } from "vite-plus";

/** `apps/web`, where Vite reads `.env` files. */
const WEB_ROOT = fileURLToPath(new URL("../", import.meta.url));

/** Where `apps/api/src/api/dev.py` listens when nothing sets its `PORT`. */
const DEFAULT_API_PORT = "3000";

/**
 * Sends the dev server's `/api` requests to the FastAPI app, so the web app can call the API
 * same-origin under `vp dev`. The generated client's paths already start with `/api`. The target is
 * `127.0.0.1`, where the API listens, on `BACKEND_PORT`: `mistral dev` sets it to the port it gave
 * the API, which moves off `:3000` when that port is taken.
 *
 * Also defines `import.meta.env.SKIP_ENV_VALIDATION`, which `src/env.ts` reads. Both settings come
 * from the shell or `apps/web/.env` (the shell wins); SKIP_ENV_VALIDATION is read at build time, so
 * the server and browser bundles get the same value. Vite exposes only `VITE_`-prefixed variables
 * to `import.meta.env` on its own.
 */
const fastapiTanstackStart: Plugin = {
  name: "fastapi-tanstack-start",
  config: (_config, { mode }) => {
    const env = loadEnv(mode, WEB_ROOT, [
      "SKIP_ENV_VALIDATION",
      "BACKEND_PORT",
    ]);

    return {
      define: {
        "import.meta.env.SKIP_ENV_VALIDATION": JSON.stringify(
          env.SKIP_ENV_VALIDATION ?? ""
        ),
      },
      server: {
        proxy: {
          "/api": {
            target: `http://127.0.0.1:${env.BACKEND_PORT ?? DEFAULT_API_PORT}`,
            changeOrigin: true,
          },
        },
      },
    };
  },
  // Nitro's dev middleware runs before Vite's proxy and renders every path no middleware is mounted
  // on, `/api` included. A pass-through mounted on `/api` makes Nitro step aside.
  configureServer: (server) => {
    server.middlewares.use("/api", (_req, _res, next) => {
      next();
    });
  },
};

export default fastapiTanstackStart;
