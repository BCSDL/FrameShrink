import {cp, mkdir, readdir, readFile, writeFile} from "node:fs/promises";
import {createHash} from "node:crypto";
import path from "node:path";
import {fileURLToPath} from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const out = path.resolve(root, "../dist/mobile-local");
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
for (const name of ["ffmpeg-core.js", "ffmpeg-core.wasm"]) {
  await cp(path.join(root, "node_modules/@ffmpeg/core/dist/esm", name), path.join(out, "vendor", name));
}
const notices = (await readdir(path.join(out, "licenses"))).map(name => "licenses/" + name);
const assets = [...await readdir(path.join(root, "public")), ...notices, ...[...modules, "ffmpeg-core.js", "ffmpeg-core.wasm"].map(name => "vendor/" + name)].sort();
const hash = createHash("sha256");
for (const asset of assets) hash.update(await readFile(path.join(out, asset)));
const template = await readFile(path.join(root, "sw-template.js"), "utf8");
hash.update(template);
await writeFile(path.join(out, "sw.js"), template.replace("__BUILD__", hash.digest("hex").slice(0, 16)).replace("__ASSETS__", JSON.stringify(assets)));
console.log(out);
