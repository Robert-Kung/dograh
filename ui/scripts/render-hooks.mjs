// Node module hooks for the render tests (scripts/*.test.tsx): resolve the
// `@/` alias and extensionless imports under src/, and compile .ts/.tsx with
// the project's own TypeScript (JSX → react-jsx). No extra dependency.
// Loaded by scripts/render-loader.mjs.

import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, resolve as resolvePath } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import ts from "typescript";

const SRC = resolvePath(dirname(fileURLToPath(import.meta.url)), "../src");
const SUFFIXES = ["", ".tsx", ".ts", "/index.tsx", "/index.ts"];

function probe(base) {
    for (const suffix of SUFFIXES) {
        const file = base + suffix;
        if (existsSync(file) && statSync(file).isFile()) return file;
    }
    return null;
}

const ours = (url) => url?.startsWith("file:") && !url.includes("/node_modules/");

export async function resolve(specifier, context, next) {
    let base = null;
    if (specifier.startsWith("@/")) {
        base = resolvePath(SRC, specifier.slice(2));
    } else if (/^\.\.?\//.test(specifier) && ours(context.parentURL)) {
        base = resolvePath(dirname(fileURLToPath(context.parentURL)), specifier);
    }
    const file = base && probe(base);
    if (file) return { url: pathToFileURL(file).href, shortCircuit: true };
    try {
        return await next(specifier, context);
    } catch (error) {
        // CommonJS packages without an exports map (next/link, …) need the
        // file extension under ESM resolution; the bundler adds it for us.
        if (error?.code !== "ERR_MODULE_NOT_FOUND" || /^[./]/.test(specifier)) throw error;
        return next(`${specifier}.js`, context);
    }
}

export async function load(url, context, next) {
    if (ours(url) && /\.tsx?$/.test(url)) {
        const fileName = fileURLToPath(url);
        const { outputText } = ts.transpileModule(readFileSync(fileName, "utf8"), {
            fileName,
            compilerOptions: {
                module: ts.ModuleKind.ESNext,
                target: ts.ScriptTarget.ES2022,
                jsx: ts.JsxEmit.ReactJSX,
            },
        });
        return { format: "module", source: outputText, shortCircuit: true };
    }
    return next(url, context);
}
