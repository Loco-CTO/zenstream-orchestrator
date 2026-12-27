import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  mkdtemp,
  mkdir,
  readFile,
  readdir,
  rm,
  writeFile,
} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  recordStagedUpdate,
  recoverStagedUpdate,
  verifyStagedUpdate,
} from "./update-journal";

async function fixture() {
  const root = await mkdtemp(path.join(os.tmpdir(), "update-journal-test-"));
  const dir = path.join(root, "zenstream-update-ABC123");
  await mkdir(dir);
  const file = path.join(
    dir,
    "ZenStream-Orchestrator-Portable-1.13.0-rc.2-x64.exe",
  );
  await writeFile(file, "complete artifact");
  return {
    root,
    file,
    version: "1.13.0-rc.2",
    distribution: "portable" as const,
  };
}

describe("staged update restart journal", () => {
  it("revalidates the exact recovered artifact before use", async () => {
    const f = await fixture();
    try {
      await recordStagedUpdate(
        f.root,
        f,
        createHash("sha256").update("complete artifact").digest("hex"),
      );
      expect(await verifyStagedUpdate(f.root, f)).toBe(true);
      expect(
        await verifyStagedUpdate(f.root, { ...f, version: "1.13.0" }),
      ).toBe(false);
      expect(
        await verifyStagedUpdate(f.root, { ...f, file: f.file + ".other" }),
      ).toBe(false);
      expect(
        await verifyStagedUpdate(f.root, { ...f, distribution: "setup" }),
      ).toBe(false);
      await writeFile(f.file, "replaced artifact");
      expect(await verifyStagedUpdate(f.root, f)).toBe(false);
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });

  it("recovers a completed staged update and detects same-size tampering", async () => {
    const f = await fixture();
    try {
      await recordStagedUpdate(
        f.root,
        f,
        createHash("sha256").update("complete artifact").digest("hex"),
      );
      expect(await recoverStagedUpdate(f.root)).toEqual({
        version: f.version,
        distribution: f.distribution,
        file: f.file,
      });
      await writeFile(f.file, "replaced artifact");
      expect(await recoverStagedUpdate(f.root)).toBeNull();
      expect(await readFile(f.file, "utf8")).toBe("replaced artifact");
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });
  it("atomically points to a newer completed artifact while retaining the old one", async () => {
    const f = await fixture();
    try {
      const hash = createHash("sha256")
        .update("complete artifact")
        .digest("hex");
      await recordStagedUpdate(f.root, f, hash);
      const dir = path.join(f.root, "zenstream-update-DEF456");
      await mkdir(dir);
      const file = path.join(
        dir,
        "ZenStream-Orchestrator-Portable-1.13.0-x64.exe",
      );
      await writeFile(file, "complete artifact");
      const newer = {
        version: "1.13.0",
        distribution: "portable" as const,
        file,
      };
      await recordStagedUpdate(f.root, newer, hash);
      expect(await recoverStagedUpdate(f.root)).toEqual(newer);
      expect(await readFile(f.file, "utf8")).toBe("complete artifact");
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });
  it("does not publish when staged bytes differ from the verified release checksum", async () => {
    const f = await fixture();
    try {
      await expect(
        recordStagedUpdate(f.root, f, "0".repeat(64)),
      ).rejects.toThrow();
      expect(await recoverStagedUpdate(f.root)).toBeNull();
      expect(await readFile(f.file, "utf8")).toBe("complete artifact");
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });
  it("does not publish a journal if cancellation occurs before publication", async () => {
    const f = await fixture();
    const controller = new AbortController();
    controller.abort();
    try {
      await expect(
        recordStagedUpdate(
          f.root,
          f,
          createHash("sha256").update("complete artifact").digest("hex"),
          controller.signal,
        ),
      ).rejects.toBeDefined();
      expect(await recoverStagedUpdate(f.root)).toBeNull();
      expect(await readFile(f.file, "utf8")).toBe("complete artifact");
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });
  it("ignores a crash before journal publication and never deletes partial files", async () => {
    const f = await fixture();
    try {
      const child = spawnSync(process.execPath, [
        "-e",
        `require("node:fs").writeFileSync(process.argv[1], "{"); process.exit(23)`,
        path.join(f.root, "journal-interrupted.tmp"),
      ]);
      expect(child.status).toBe(23);
      expect(await recoverStagedUpdate(f.root)).toBeNull();
      expect(await readdir(path.dirname(f.file))).toHaveLength(1);
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });
  it("rejects invalid or path escaping records without deleting them", async () => {
    const f = await fixture();
    try {
      await writeFile(
        path.join(f.root, "latest.json"),
        JSON.stringify({
          version: f.version,
          distribution: f.distribution,
          directory: "../outside",
          size: 1,
          sha256: "0".repeat(64),
        }),
      );
      expect(await recoverStagedUpdate(f.root)).toBeNull();
      expect(await readFile(f.file, "utf8")).toBe("complete artifact");
    } finally {
      await rm(f.root, { recursive: true, force: true });
    }
  });
});
