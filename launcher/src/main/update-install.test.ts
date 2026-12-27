import { mkdtemp, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { afterEach, expect, it } from "vitest";
import { installInProgress, readInstallResult } from "./update-install";

const temporary: string[] = [];
afterEach(async () => {
  for (const directory of temporary.splice(0))
    await rm(directory, { recursive: true, force: true });
});

it("recognizes a pending installation only while its helper is live", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "launcher-install-"));
  temporary.push(directory);
  const journal = path.join(directory, "launcher-install-result.json");
  expect(await readInstallResult(directory)).toBeNull();
  const pending = {
    version: "1.13.0-rc.4",
    status: "pending",
    helperPid: process.pid,
  };
  await writeFile(journal, JSON.stringify(pending));
  const result = await readInstallResult(directory);
  expect(result).toEqual(pending);
  expect(result && installInProgress(result)).toBe(true);
  const failed = { ...pending, status: "failed" };
  await writeFile(journal, JSON.stringify(failed));
  const recovery = await readInstallResult(directory);
  expect(recovery).toEqual(failed);
  expect(recovery && installInProgress(recovery)).toBe(false);
});

it("ignores interrupted or malformed installation journals", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "launcher-install-"));
  temporary.push(directory);
  const journal = path.join(directory, "launcher-install-result.json");
  for (const text of [
    "{",
    '{"version":["1.13.0"],"status":"pending","helperPid":1}',
    '{"version":"1.13.0","status":"pending","helperPid":-1}',
  ]) {
    await writeFile(journal, text);
    expect(await readInstallResult(directory)).toBeNull();
  }
});
