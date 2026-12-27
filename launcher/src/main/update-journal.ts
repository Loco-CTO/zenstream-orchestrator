import { createHash, randomUUID } from "node:crypto";
import { createReadStream } from "node:fs";
import { lstat, mkdir, open, rename } from "node:fs/promises";
import path from "node:path";
import type { Distribution } from "./update-download";

const MAX_ARTIFACT = 1024 * 1024 * 1024;
const MAX_JOURNAL = 8192;
const VERSION =
  /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.(0|[1-9]\d*))?$/;
const DIRECTORY = /^zenstream-update-[A-Za-z0-9]{6}$/;
export interface StagedUpdate {
  version: string;
  distribution: Distribution;
  file: string;
}
interface Journal {
  version: string;
  distribution: Distribution;
  directory: string;
  size: number;
  sha256: string;
}
export interface VerifiedStagedUpdate extends StagedUpdate {
  sha256: string;
}

/** Only this launcher-owned root is used; a redirected root is never followed. */
export async function ensureStagingRoot(root: string): Promise<void> {
  await mkdir(root, { recursive: true, mode: 0o700 });
  const info = await lstat(root);
  if (!info.isDirectory() || info.isSymbolicLink())
    throw new Error("Update staging directory is unavailable.");
}

function filename(version: string, distribution: Distribution): string {
  return `ZenStream-Orchestrator-${distribution === "setup" ? "Setup" : "Portable"}-${version}-x64.exe`;
}
function valid(record: Journal): boolean {
  return (
    typeof record?.version === "string" &&
    VERSION.test(record.version) &&
    (record.distribution === "setup" || record.distribution === "portable") &&
    typeof record.directory === "string" &&
    DIRECTORY.test(record.directory) &&
    Number.isSafeInteger(record.size) &&
    record.size > 0 &&
    record.size <= MAX_ARTIFACT &&
    typeof record.sha256 === "string" &&
    /^[a-f0-9]{64}$/.test(record.sha256)
  );
}
async function inspect(
  root: string,
  record: Journal,
  signal?: AbortSignal,
): Promise<VerifiedStagedUpdate | null> {
  if (!valid(record)) return null;
  const folder = path.join(root, record.directory);
  const folderInfo = await lstat(folder);
  if (!folderInfo.isDirectory() || folderInfo.isSymbolicLink()) return null;
  const file = path.join(folder, filename(record.version, record.distribution));
  const fileInfo = await lstat(file);
  if (
    !fileInfo.isFile() ||
    fileInfo.isSymbolicLink() ||
    fileInfo.size !== record.size
  )
    return null;
  const hash = createHash("sha256");
  let count = 0;
  for await (const chunk of createReadStream(file)) {
    signal?.throwIfAborted();
    count += chunk.length;
    if (count > record.size) return null;
    hash.update(chunk);
  }
  if (count !== record.size || hash.digest("hex") !== record.sha256)
    return null;
  return {
    version: record.version,
    distribution: record.distribution,
    file,
    sha256: record.sha256,
  };
}

/** A single atomically replaced pointer records a completed, checksum-checked staging operation. */
export async function recordStagedUpdate(
  root: string,
  update: StagedUpdate,
  verifiedSha256: string,
  signal?: AbortSignal,
): Promise<void> {
  await ensureStagingRoot(root);
  const directory = path.basename(path.dirname(update.file));
  if (
    !VERSION.test(update.version) ||
    (update.distribution !== "setup" && update.distribution !== "portable") ||
    !DIRECTORY.test(directory) ||
    !/^[a-f0-9]{64}$/.test(verifiedSha256)
  )
    throw new Error("Invalid staged update metadata.");
  if (
    path.resolve(update.file) !==
    path.resolve(root, directory, filename(update.version, update.distribution))
  )
    throw new Error("Invalid staged update path.");
  const folderInfo = await lstat(path.dirname(update.file));
  if (!folderInfo.isDirectory() || folderInfo.isSymbolicLink())
    throw new Error("Invalid staged update directory.");
  const info = await lstat(update.file);
  if (
    !info.isFile() ||
    info.isSymbolicLink() ||
    info.size <= 0 ||
    info.size > MAX_ARTIFACT
  )
    throw new Error("Invalid staged update file.");
  const hash = createHash("sha256");
  let count = 0;
  for await (const chunk of createReadStream(update.file)) {
    signal?.throwIfAborted();
    count += chunk.length;
    if (count > MAX_ARTIFACT) throw new Error("Update is too large.");
    hash.update(chunk);
  }
  const currentHash = hash.digest("hex");
  const record: Journal = {
    version: update.version,
    distribution: update.distribution,
    directory,
    size: count,
    sha256: verifiedSha256,
  };
  if (
    !valid(record) ||
    currentHash !== verifiedSha256 ||
    count !== info.size ||
    !(await inspect(root, record, signal))
  )
    throw new Error("Staged update changed while recording it.");
  signal?.throwIfAborted();
  const temporary = path.join(root, `journal-${randomUUID()}.tmp`);
  const handle = await open(temporary, "wx", 0o600);
  try {
    await handle.writeFile(JSON.stringify(record), "utf8");
    await handle.sync();
  } finally {
    await handle.close();
  }
  signal?.throwIfAborted();
  await rename(temporary, path.join(root, "latest.json"));
}

/** Invalid, interrupted or tampered records are ignored; no file is deleted. */
export async function recoverStagedUpdate(
  root: string,
): Promise<StagedUpdate | null> {
  const update = await recoverVerifiedStagedUpdate(root);
  if (!update) return null;
  const { version, distribution, file } = update;
  return { version, distribution, file };
}

export async function recoverVerifiedStagedUpdate(
  root: string,
): Promise<VerifiedStagedUpdate | null> {
  try {
    const rootInfo = await lstat(root);
    if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink()) return null;
    const pointer = path.join(root, "latest.json");
    const pointerInfo = await lstat(pointer);
    if (
      !pointerInfo.isFile() ||
      pointerInfo.isSymbolicLink() ||
      pointerInfo.size > MAX_JOURNAL
    )
      return null;
    const handle = await open(pointer, "r");
    const buffer = Buffer.alloc(MAX_JOURNAL + 1);
    let length: number;
    try {
      ({ bytesRead: length } = await handle.read(buffer, 0, buffer.length, 0));
    } finally {
      await handle.close();
    }
    if (length > MAX_JOURNAL) return null;
    return await inspect(
      root,
      JSON.parse(buffer.subarray(0, length).toString("utf8")),
    );
  } catch {
    return null;
  }
}

/** Recheck the exact artifact before exposing it to the user. */
export async function verifyStagedUpdate(
  root: string,
  expected: StagedUpdate,
): Promise<boolean> {
  const actual = await recoverStagedUpdate(root);
  return (
    actual !== null &&
    actual.file === expected.file &&
    actual.version === expected.version &&
    actual.distribution === expected.distribution
  );
}
