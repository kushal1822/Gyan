// Registers a synchronous Node 22 module resolve hook so unit tests can import
// Next.js TypeScript modules using standard `@/` aliases and extensionless paths
// without modifying tsconfig.json or package.json.

import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";

const WEB_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const SRC_ROOT = path.join(WEB_ROOT, "src");

let installed = false;

/**
 * Try resolving a filesystem path without extension to .ts, .tsx, .js, or /index.ts.
 * @param {string} basePath
 * @returns {string | null}
 */
function resolveFilePath(basePath) {
  const candidates = [
    basePath,
    `${basePath}.ts`,
    `${basePath}.tsx`,
    `${basePath}.js`,
    `${basePath}.mjs`,
    path.join(basePath, "index.ts"),
    path.join(basePath, "index.tsx"),
  ];
  for (const candidate of candidates) {
    if (existsSync(candidate) && !candidate.endsWith(path.sep)) {
      return pathToFileURL(candidate).href;
    }
  }
  return null;
}

export function registerTsHook() {
  if (installed) return;
  installed = true;

  registerHooks({
    resolve(specifier, context, nextResolve) {
      if (specifier.startsWith("@/")) {
        const target = path.join(SRC_ROOT, specifier.slice(2));
        const resolved = resolveFilePath(target);
        if (resolved) {
          return { url: resolved, shortCircuit: true };
        }
      }
      if (
        (specifier.startsWith("./") || specifier.startsWith("../")) &&
        context.parentURL &&
        context.parentURL.startsWith("file:")
      ) {
        const parentDir = path.dirname(fileURLToPath(context.parentURL));
        const target = path.resolve(parentDir, specifier);
        const ext = path.extname(specifier);
        if (!ext) {
          const resolved = resolveFilePath(target);
          if (resolved) {
            return { url: resolved, shortCircuit: true };
          }
        }
      }
      return nextResolve(specifier, context);
    },
  });
}
