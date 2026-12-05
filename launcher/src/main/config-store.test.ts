import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConfigStore } from "./config-store";
import { getFirstRunOrigin } from "./first-run-admin";

const paths = vi.hoisted(() => ({ userData: "" }));
vi.mock("electron", () => ({
  app: { getPath: () => paths.userData },
  safeStorage: {
    isEncryptionAvailable: () => true,
    encryptString: (value: string) =>
      Buffer.from([...value].reverse().join(""), "utf8"),
    decryptString: (encrypted: Buffer) =>
      [...encrypted.toString("utf8")].reverse().join(""),
  },
}));

let fixture = "";

beforeEach(async () => {
  fixture = await mkdtemp(path.join(os.tmpdir(), "zenstream-first-run-"));
  paths.userData = fixture;
});

afterEach(async () => {
  await rm(fixture, { recursive: true, force: true });
});

const credentials = {
  username: "fixture-admin",
  password: "disposable-bootstrap-secret",
};

describe("Windows first-run profile", () => {
  it("starts fresh profiles in setup and persists completion across relaunch", async () => {
    const initial = new ConfigStore();
    await initial.load();
    expect(initial.firstRunPending()).toBe(true);

    const restarted = new ConfigStore();
    await restarted.load();
    expect(restarted.firstRunPending()).toBe(true);
    await restarted.completeFirstRun();

    const completed = new ConfigStore();
    await completed.load();
    expect(completed.firstRunPending()).toBe(false);
  });

  it("treats existing launcher configurations as already set up", async () => {
    const file = path.join(fixture, "launcher-config.json");
    await writeFile(
      file,
      JSON.stringify({
        schemaVersion: 1,
        environment: { ORCHESTRATOR_PORT: "9191" },
        encryptedSecret: "bGVnYWN5LXNlY3JldA==",
        startWithWindows: true,
      }),
    );

    const existing = new ConfigStore();
    const config = await existing.load();
    expect(existing.firstRunPending()).toBe(false);
    expect(config.environment.ORCHESTRATOR_PORT).toBe("9191");
    expect(config.startWithWindows).toBe(true);
  });

  it("preserves encrypted bootstrap credentials on interruption and removes them after copying", async () => {
    const initial = new ConfigStore();
    await initial.load();
    const config = initial.view();
    await Promise.all([
      initial.rememberBootstrapCredentials(credentials),
      initial.save({
        environment: { ...config.environment, ORCHESTRATOR_PORT: "9191" },
        secret: { mode: "keep" },
        startWithWindows: false,
        restart: false,
      }),
    ]);
    const file = path.join(fixture, "launcher-config.json");
    expect(await readFile(file, "utf8")).not.toContain(credentials.password);

    const resumed = new ConfigStore();
    await resumed.load();
    expect(resumed.bootstrapCredentials()).toEqual(credentials);
    expect(resumed.view().environment.ORCHESTRATOR_PORT).toBe("9191");
    await resumed.acknowledgeBootstrapCredentials();
    expect(await readFile(file, "utf8")).not.toContain("encryptedBootstrap");
  });

  it("does not reuse credentials from a different metadata folder", async () => {
    const store = new ConfigStore();
    await store.load();
    await store.rememberBootstrapCredentials(credentials);
    const config = store.view();
    await store.save({
      environment: {
        ...config.environment,
        METADATA_PATH: path.join(fixture, "other"),
      },
      secret: { mode: "keep" },
      startWithWindows: false,
      restart: false,
    });
    expect(store.bootstrapCredentials()).toBeNull();
  });
});

describe("first-run administrator destination", () => {
  it("uses the local Orchestrator origin", () => {
    expect(getFirstRunOrigin("http://127.0.0.1:9088/web/")).toBe(
      "http://127.0.0.1:9088",
    );
    expect(getFirstRunOrigin("http://[::1]:9088/web/")).toBe(
      "http://[::1]:9088",
    );
  });

  it("keeps administrator credentials on loopback", () => {
    expect(() => getFirstRunOrigin("http://example.com:9088/web/")).toThrow();
    expect(() =>
      getFirstRunOrigin("http://someone@127.0.0.1:9088/web/"),
    ).toThrow();
  });
});
