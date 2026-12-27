import { createHash } from "node:crypto";
import { mkdtemp, open, rm } from "node:fs/promises";
import path from "node:path";

const MAX_CHECKSUM_BYTES = 2 * 1024 * 1024;
const MAX_INSTALLER_BYTES = 1024 * 1024 * 1024;
export type Distribution = "setup" | "portable";
export interface DownloadProgress {
  received: number;
  total: number | null;
}

/** Stages one release artifact; the checksum is integrity evidence, not a signature. */
export async function downloadUpdate(options: {
  version: string;
  distribution: Distribution;
  tempRoot: string;
  signal: AbortSignal;
  progress: (value: DownloadProgress) => void;
  fetcher?: typeof fetch;
}): Promise<{ file: string; sha256: string }> {
  const { version, distribution, tempRoot, signal, progress } = options;
  if (
    !/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.(0|[1-9]\d*))?$/.test(
      version,
    )
  )
    throw new Error("Invalid release version.");
  if (distribution !== "setup" && distribution !== "portable")
    throw new Error("Invalid distribution.");
  const filename = `ZenStream-Orchestrator-${distribution === "setup" ? "Setup" : "Portable"}-${version}-x64.exe`;
  const releaseUrl = `https://github.com/Loco-CTO/zenstream-orchestrator/releases/download/v${version}`;
  const fetcher = options.fetcher ?? fetch;
  const combinedSignal = AbortSignal.any([
    signal,
    AbortSignal.timeout(30 * 60 * 1000),
  ]);
  async function get(name: string): Promise<Response> {
    let url = new URL(`${releaseUrl}/${name}`);
    for (let redirects = 0; redirects <= 5; redirects++) {
      if (
        url.protocol !== "https:" ||
        ![
          "github.com",
          "release-assets.githubusercontent.com",
          "objects.githubusercontent.com",
        ].includes(url.hostname) ||
        url.username ||
        url.password ||
        url.port
      )
        throw new Error("Update download redirected to an untrusted location.");
      const response = await fetcher(url.href, {
        signal: combinedSignal,
        redirect: "manual",
      });
      if (response.status >= 300 && response.status < 400) {
        const location = response.headers.get("location");
        if (!location) throw new Error("Update download redirect is invalid.");
        url = new URL(location, url);
        continue;
      }
      if (!response.ok || !response.body)
        throw new Error(`Download failed (HTTP ${response.status}).`);
      return response;
    }
    throw new Error("Too many update download redirects.");
  }
  const checksums = await get("SHA256SUMS.txt");
  const parts: Uint8Array[] = [];
  let size = 0;
  for await (const chunk of checksums.body!) {
    size += chunk.byteLength;
    if (size > MAX_CHECKSUM_BYTES)
      throw new Error("Checksum list is too large.");
    parts.push(chunk);
  }
  combinedSignal.throwIfAborted();
  const lines = Buffer.concat(parts).toString("utf8").split(/\r?\n/);
  const matches = lines
    .map((line) => /^([a-fA-F0-9]{64})  (.+)$/.exec(line))
    .filter((match) => match?.[2] === filename);
  if (matches.length !== 1)
    throw new Error("Release checksum is missing or ambiguous.");
  const expected = matches[0]![1].toLowerCase();
  const directory = await mkdtemp(path.join(tempRoot, "zenstream-update-"));
  const destination = path.join(directory, filename);
  try {
    const response = await get(filename);
    const declared = response.headers.get("content-length");
    const parsed =
      declared !== null && /^\d+$/.test(declared) ? Number(declared) : null;
    const total =
      parsed !== null && Number.isSafeInteger(parsed) ? parsed : null;
    if (total !== null && (total <= 0 || total > MAX_INSTALLER_BYTES))
      throw new Error("Invalid update download size.");
    const file = await open(destination, "wx");
    const hash = createHash("sha256");
    let received = 0;
    try {
      for await (const chunk of response.body!) {
        combinedSignal.throwIfAborted();
        received += chunk.byteLength;
        if (received > MAX_INSTALLER_BYTES)
          throw new Error("Update download is too large.");
        hash.update(chunk);
        await file.writeFile(chunk);
        progress({ received, total });
      }
      combinedSignal.throwIfAborted();
    } finally {
      await file.close();
    }
    if (
      !received ||
      (total !== null && total !== received) ||
      hash.digest("hex") !== expected
    )
      throw new Error("Update verification failed. Please retry.");
    return { file: destination, sha256: expected };
  } catch (error) {
    await rm(directory, { recursive: true, force: true });
    throw error;
  }
}
