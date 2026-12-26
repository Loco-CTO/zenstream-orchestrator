import { createHash } from "node:crypto";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { describe, expect, it, vi } from "vitest";
import { downloadUpdate } from "./update-download";

const bytes = Buffer.from("sample update");
const hash = createHash("sha256").update(bytes).digest("hex");
const filename = "ZenStream-Orchestrator-Portable-1.13.0-rc.2-x64.exe";
function fetches(checksum = hash) {
  return vi
    .fn()
    .mockResolvedValueOnce(new Response(`${checksum}  ${filename}\n`))
    .mockResolvedValueOnce(
      new Response(bytes, {
        headers: { "Content-Length": String(bytes.length) },
      }),
    );
}

describe("update download staging", () => {
  it("verifies and stages only the requested distribution and reports progress", async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), "launcher-test-"));
    try {
      const fetcher = fetches();
      const progress = vi.fn();
      const file = await downloadUpdate({
        version: "1.13.0-rc.2",
        distribution: "portable",
        tempRoot: root,
        signal: new AbortController().signal,
        progress,
        fetcher,
      });
      expect(await readFile(file.file)).toEqual(bytes);
      expect(file.sha256).toBe(hash);
      expect(fetcher.mock.calls[1][0]).toContain(filename);
      expect(progress).toHaveBeenLastCalledWith({
        received: bytes.length,
        total: bytes.length,
      });
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
  it("removes staged bytes on checksum failure", async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), "launcher-test-"));
    try {
      await expect(
        downloadUpdate({
          version: "1.13.0-rc.2",
          distribution: "portable",
          tempRoot: root,
          signal: new AbortController().signal,
          progress: vi.fn(),
          fetcher: fetches("0".repeat(64)),
        }),
      ).rejects.toThrow("verification failed");
      expect(await readdir(root)).toEqual([]);
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
  it("removes partial bytes when cancellation occurs during download", async () => {
    const root = await mkdtemp(path.join(os.tmpdir(), "launcher-test-"));
    const controller = new AbortController();
    try {
      await expect(
        downloadUpdate({
          version: "1.13.0-rc.2",
          distribution: "portable",
          tempRoot: root,
          signal: controller.signal,
          progress: () => controller.abort(),
          fetcher: fetches(),
        }),
      ).rejects.toBeDefined();
      expect(await readdir(root)).toEqual([]);
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
  it("rejects a redirect to an untrusted host before fetching it", async () => {
    const fetcher = vi.fn().mockResolvedValue(
      new Response(null, {
        status: 302,
        headers: { location: "https://attacker.example/file" },
      }),
    );
    await expect(
      downloadUpdate({
        version: "1.13.0-rc.2",
        distribution: "portable",
        tempRoot: os.tmpdir(),
        signal: new AbortController().signal,
        progress: vi.fn(),
        fetcher,
      }),
    ).rejects.toThrow("untrusted location");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it("rejects ambiguous checksum entries and an aborted operation", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValue(
        new Response(`${hash}  ${filename}\n${hash}  ${filename}\n`),
      );
    await expect(
      downloadUpdate({
        version: "1.13.0-rc.2",
        distribution: "portable",
        tempRoot: os.tmpdir(),
        signal: new AbortController().signal,
        progress: vi.fn(),
        fetcher,
      }),
    ).rejects.toThrow("ambiguous");
    const controller = new AbortController();
    controller.abort();
    await expect(
      downloadUpdate({
        version: "1.13.0-rc.2",
        distribution: "portable",
        tempRoot: os.tmpdir(),
        signal: controller.signal,
        progress: vi.fn(),
        fetcher,
      }),
    ).rejects.toBeDefined();
  });
});
