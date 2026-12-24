import { createHash } from "node:crypto";
import { readFileSync, readdirSync, statSync, watch } from "node:fs";
import type { FSWatcher } from "node:fs";
import path from "node:path";

import type { Plugin } from "vite-plus";
import { z } from "zod";

const manifestSchema = z.looseObject({
  dependencies: z.record(z.string(), z.string()).optional(),
  devDependencies: z.record(z.string(), z.string()).optional(),
});

const vanishedSchema = z.object({ code: z.literal("ENOENT") });

/**
 * What `read` returns, or `fallback` when the path it reads is gone: an install that rewrites a
 * package removes and recreates its files while the server restarts.
 */
const unlessVanished = <T>(read: () => T, fallback: T): T => {
  try {
    return read();
  } catch (error) {
    if (vanishedSchema.safeParse(error).success) {
      return fallback;
    }

    throw error;
  }
};

/** True for `target` itself, or a file under it when it names a directory (ends with a separator). */
const isWithin = (file: string, target: string): boolean =>
  file === target || (target.endsWith(path.sep) && file.startsWith(target));

/** How long a burst of file events (an install, a save) settles before the server restarts. */
const SETTLE_MS = 300;

/**
 * The installed copies of what the app's root `package.json` takes from a directory (`file:`):
 * the capability packages the `mistral` CLI vendors. bun copies them into `node_modules`, and their
 * entry in `bun.lock` names the directory, not its content. A manifest read halfway through a
 * write throws: the restart fails, the running server keeps its watchers, and the write that
 * completes the manifest restarts it again.
 */
const vendoredPackageDirs = (appRoot: string): string[] => {
  const manifest = manifestSchema.parse(
    JSON.parse(readFileSync(path.join(appRoot, "package.json"), "utf-8"))
  );

  return Object.entries({
    ...manifest.dependencies,
    ...manifest.devDependencies,
  })
    .filter(([, spec]) => spec.startsWith("file:"))
    .map(([name]) => path.join(appRoot, "node_modules", name));
};

const isOwnFile = (file: string): boolean =>
  !file.split(path.sep).includes("node_modules");

const filesUnder = (dir: string): string[] =>
  unlessVanished(() => readdirSync(dir, { withFileTypes: true }), []).flatMap(
    (entry) => {
      const entryPath = path.join(dir, entry.name);

      if (entry.isDirectory()) {
        return entry.name === "node_modules" ? [] : filesUnder(entryPath);
      }

      return entry.isFile() ? [entryPath] : [];
    }
  );

/** Changes whenever a file of one of `dirs` is added, removed or rewritten. */
const fingerprint = (dirs: readonly string[]): string => {
  const hash = createHash("sha256");

  for (const file of dirs.flatMap(filesUnder).toSorted()) {
    const stats = statSync(file, { throwIfNoEntry: false });

    if (stats !== undefined) {
      hash.update(`${file}\0${String(stats.size)}\0${String(stats.mtimeMs)}\n`);
    }
  }

  return hash.digest("hex").slice(0, 12);
};

/**
 * Keeps the dev server in step with what changes under it, so it never needs a manual restart or a
 * cleared cache:
 *
 * - Vite pre-bundles the vendored capability packages and reuses that bundle until `bun.lock` or
 *   this config changes, and a capability update that rewrites a package's code changes neither:
 *   the browser would keep the old code while the server renders the new. Their fingerprint is part
 *   of this plugin's name, which Vite hashes into the pre-bundle's key, so a changed package is
 *   bundled again.
 * - A vendored package rewritten while the server runs, or a change to a path in `watched` (the
 *   `vite-plugins/` directory, the app-root `.env`, `package.json`, `bun.lock`), restarts the server, which reads
 *   them only when it starts: a changed `bun.lock` bundles the dependencies again.
 */
export const devServerFollowsInstalls = ({
  appRoot,
  watched,
}: {
  appRoot: string;
  watched: readonly string[];
}): Plugin => {
  const packageDirs = vendoredPackageDirs(appRoot);
  const packageWatchers: FSWatcher[] = [];
  let pending: ReturnType<typeof setTimeout> | undefined;

  return {
    name: `web:dev-server-follows-installs:${fingerprint(packageDirs)}`,
    configureServer(server) {
      const restart = (changed: string) => {
        clearTimeout(pending);
        pending = setTimeout(() => {
          server.config.logger.info(
            `${path.relative(appRoot, changed)} changed, restarting the server`,
            { timestamp: true }
          );
          void server.restart();
        }, SETTLE_MS);
      };

      for (const dir of packageDirs) {
        const watcher = unlessVanished(
          () =>
            watch(dir, { recursive: true }, (_, file) => {
              if (file === null || isOwnFile(file)) {
                restart(dir);
              }
            }),
          undefined
        );

        watcher?.on("error", () => {
          restart(dir);
        });

        if (watcher !== undefined) {
          packageWatchers.push(watcher);
        }
      }

      server.watcher.add([...watched]);
      server.watcher.on("all", (_, file) => {
        if (watched.some((target) => isWithin(file, target))) {
          restart(file);
        }
      });
    },
    closeBundle() {
      clearTimeout(pending);

      for (const watcher of packageWatchers.splice(0)) {
        watcher.close();
      }
    },
  };
};
