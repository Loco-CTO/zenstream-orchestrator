// Package the Next standalone tree without pnpm junctions, as in Desktop.
import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";

const [web, backend, expected] = process.argv.slice(2);
const revision = execFileSync("git", ["rev-parse", "HEAD"], {
  cwd: web,
  encoding: "utf8",
}).trim();
if (revision !== expected) throw Error("Unexpected Web source revision");
const version = JSON.parse(
  fs.readFileSync(path.join(web, "package.json")),
).version;
const server = JSON.parse(fs.readFileSync("launcher/package.json")).version;
if (
  version !== server &&
  (!/^\d+\.\d+\.\d+$/.test(version) ||
    version.split(".").slice(0, 2).join(".") !==
      server.split(".").slice(0, 2).join("."))
)
  throw Error("Incompatible player " + version + " for " + server);
const source = path.join(web, ".next", "standalone");
const target = path.join(backend, "player");
const store = path.join(source, "node_modules", ".pnpm");
function copy(from, to) {
  fs.cpSync(from, to, {
    recursive: true,
    filter: (file) =>
      file !== store &&
      !path.basename(file).startsWith(".env") &&
      !fs.lstatSync(file).isSymbolicLink(),
  });
}
copy(source, target);
function hoist(folder, scope = "") {
  for (const entry of fs.readdirSync(folder, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const from = path.join(folder, entry.name);
    if (entry.name.startsWith("@")) {
      hoist(from, entry.name);
      continue;
    }
    const to = path.join(target, "node_modules", scope, entry.name);
    if (fs.existsSync(to))
      throw Error("Duplicate standalone dependency " + entry.name);
    copy(from, to);
  }
}
if (fs.existsSync(store))
  for (const entry of fs.readdirSync(store)) {
    const folder = path.join(store, entry, "node_modules");
    if (fs.existsSync(folder)) hoist(folder);
  }
for (const asset of ["public", ".next/static", "LICENSE"])
  copy(path.join(web, asset), path.join(target, asset));
fs.writeFileSync(
  path.join(target, "player.json"),
  JSON.stringify({ version, revision }),
);
fs.copyFileSync(process.execPath, path.join(backend, "node.exe"));
const license = path.join(path.dirname(process.execPath), "LICENSE");
if (fs.existsSync(license))
  fs.copyFileSync(license, path.join(backend, "node-license.txt"));
fs.copyFileSync("scripts/parent.cjs", path.join(backend, "parent.cjs"));
