import { mkdirSync, copyFileSync } from "node:fs";
import { build } from "esbuild";

const out = "extension/generated/shared.js";
mkdirSync("extension/generated", { recursive: true });
mkdirSync("benchmark-extension/generated", { recursive: true });

await build({
  entryPoints: ["shared/dom_state.js"],
  outfile: out,
  bundle: true,
  format: "iife",
  globalName: "EEUM_SHARED",
  target: ["chrome120"],
  minify: false,
  legalComments: "none",
});

copyFileSync(out, "benchmark-extension/generated/shared.js");
