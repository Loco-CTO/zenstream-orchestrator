import { spawn } from "node:child_process";
import { cp, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const root = path.resolve(import.meta.dirname, "..");
const { version: expectedVersion } = JSON.parse(
  await readFile(path.join(root, "launcher", "package.json"), "utf8"),
);
const port = "19088";
const origin = `http://127.0.0.1:${port}`;
const backend = process.argv[2]
  ? path.resolve(process.argv[2])
  : path.join(root, "dist", "backend");
const source = path.join(backend, "source");
const pythonBase = path.join(backend, "python-base");
const metadata = await mkdtemp(
  path.join(tmpdir(), "zenstream-launcher-smoke-"),
);
const runtime = await mkdtemp(path.join(tmpdir(), "zenstream-launcher-venv-"));
await cp(path.join(backend, "venv-template"), runtime, { recursive: true });
const version = (
  await readFile(path.join(backend, "runtime-version.txt"), "utf8")
).trim();
const baseExecutable = path.join(pythonBase, "python.exe");
await writeFile(
  path.join(runtime, "pyvenv.cfg"),
  `home = ${pythonBase}\ninclude-system-site-packages = false\nversion = ${version}\nexecutable = ${baseExecutable}\n`,
);

const executable = path.join(runtime, "Scripts", "python.exe");
const output = [];
const child = spawn(
  executable,
  [path.join(source, "orchestrator", "launcher_entry.py"), "--unified"],
  {
    cwd: source,
    env: {
      ...process.env,
      SECRET_KEY: "launcher-smoke-secret-key-with-more-than-32-characters",
      METADATA_PATH: metadata,
      ORCHESTRATOR_HOST: "127.0.0.1",
      ORCHESTRATOR_PORT: port,
      PYTHONUNBUFFERED: "1",
    },
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  },
);
child.stdout.on("data", (chunk) => output.push(chunk.toString()));
child.stderr.on("data", (chunk) => output.push(chunk.toString()));

/** Read the embedded version once the API and dashboard both respond successfully. */
async function probeBackend() {
  const checks = await Promise.all(
    [
      "/",
      "/api/version",
      "/web/login/",
      "/admin/",
      "/zenstream-web.json",
      "/runtime-config.js",
    ].map((route) => fetch(new URL(route, origin))),
  );
  if (checks.some((response) => !response.ok)) return null;
  const [home, versionResponse, , , web, config] = checks;
  if (
    !(await home.text()).includes("/_next/") ||
    !(await config.text()).includes("window.location.origin") ||
    (await web.json()).apiVersion !== 2
  )
    throw Error("Invalid unified player");
  return versionResponse.json();
}

/** Retry startup probes while the packaged backend process is running. */
async function waitForBackend() {
  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline && child.exitCode === null) {
    const response = await probeBackend().catch(() => null);
    if (response !== null) return response;
    await delay(500);
  }
  throw new Error(`Backend did not become ready.\n${output.join("")}`);
}

try {
  const { version: backendVersion } = await waitForBackend();
  if (backendVersion !== expectedVersion) {
    throw new Error(
      `Packaged backend reports ${backendVersion}; expected ${expectedVersion}.`,
    );
  }
  child.stdin.end("shutdown\n");
  const exitCode = await Promise.race([
    new Promise((resolve) => child.once("exit", resolve)),
    delay(30_000, undefined, { ref: false }).then(() => {
      throw new Error("Graceful shutdown timed out.");
    }),
  ]);
  if (exitCode !== 0)
    throw new Error(`Backend exited with ${exitCode}.\n${output.join("")}`);
  console.log("Windows source/venv backend smoke test passed.");
} finally {
  if (child.exitCode === null) child.kill();
  await rm(metadata, { recursive: true, force: true });
  await rm(runtime, { recursive: true, force: true });
}
