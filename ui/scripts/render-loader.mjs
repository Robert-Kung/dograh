// `node --import ./scripts/render-loader.mjs scripts/<name>.test.tsx`
import { register } from "node:module";

register("./render-hooks.mjs", import.meta.url);
