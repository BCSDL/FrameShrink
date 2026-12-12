import {cp, mkdir, readdir, readFile, writeFile} from "node:fs/promises";
import {createHash} from "node:crypto";
import path from "node:path";
import {fileURLToPath} from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const downloadEngine = process.argv.includes("--public");
const out = path.resolve(root, downloadEngine ? "../dist/mobile-web-public" : "../dist/mobile-local");
await mkdir(out, {recursive: true});
await cp(path.join(root, "public"), out, {recursive: true});
await mkdir(path.join(out, "licenses"), {recursive: true});
await cp(path.join(root, "licenses"), path.join(out, "licenses"), {recursive: true});
await cp(path.join(root, "../LICENSE"), path.join(out, "licenses/FrameShrink-MIT.txt"));
await cp(path.join(root, "../THIRD_PARTY.md"), path.join(out, "licenses/THIRD_PARTY.txt"));
await mkdir(path.join(out, "vendor"), {recursive: true});
const runtime = path.join(root, "node_modules/@ffmpeg/ffmpeg/dist/esm");
const modules = (await readdir(runtime)).filter(name => name.endsWith(".js"));
for (const name of modules) {
  await cp(path.join(runtime, name), path.join(out, "vendor", name));
}
const coreFiles = ["ffmpeg-core.js", "ffmpeg-core.wasm"];
for (const name of downloadEngine ? [] : coreFiles) {
  await cp(path.join(root, "node_modules/@ffmpeg/core/dist/esm", name), path.join(out, "vendor", name));
}
const notices = (await readdir(path.join(out, "licenses"))).map(name => "licenses/" + name);
const assets = [...await readdir(path.join(root, "public")), ...notices, ...[...modules, ...coreFiles].map(name => "vendor/" + name)].sort();
const external = {};
if (downloadEngine) {
  for (const name of coreFiles) {
    const contents = await readFile(path.join(root, "node_modules/@ffmpeg/core/dist/esm", name));
    external["vendor/" + name] = {
      urls: ["https://cdn.jsdelivr.net/npm/","https://unpkg.com/"].map(cdn => cdn + "@ffmpeg/core@0.12.10/dist/esm/" + name),
      sha256: createHash("sha256").update(contents).digest("hex"),
      type: name.endsWith(".wasm") ? "application/wasm" : "text/javascript"
    };
  }
  const index = path.join(out, "index.html");
  const html = await readFile(index, "utf8");
  await writeFile(index, html.replace("</head>", '<script defer src="./install-engine.js"></script></head>'));
  await cp(path.join(root, "install-engine.js"), path.join(out, "install-engine.js"));
  assets.push("install-engine.js");
}
const hash = createHash("sha256");
for (const asset of assets) hash.update(external[asset] ? JSON.stringify(external[asset]) : await readFile(path.join(out, asset)));
const template = await readFile(path.join(root, "sw-template.js"), "utf8");
hash.update(template);
await writeFile(path.join(out, "sw.js"), template.replace("__BUILD__", hash.digest("hex").slice(0, 16)).replace("__ASSETS__", JSON.stringify(assets)).replace("__EXTERNAL__", JSON.stringify(external)));
console.log(out);
