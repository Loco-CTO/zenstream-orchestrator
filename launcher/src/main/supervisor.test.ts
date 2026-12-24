import { describe, expect, it } from "vitest";
import {
  buildBackendEnvironment,
  crashRetryDelay,
  dashboardUrlFor,
  launcherLogLine,
} from "./supervisor";

describe("backend supervisor helpers", () => {
  it("opens wildcard hosts through loopback", () => {
    expect(
      dashboardUrlFor({
        ORCHESTRATOR_HOST: "0.0.0.0",
        ORCHESTRATOR_PORT: "9088",
      }),
    ).toBe("http://127.0.0.1:9088/admin/");
  });

  it("removes inherited managed values before applying saved configuration", () => {
    const environment = buildBackendEnvironment(
      {
        SECRET_KEY: "old",
        FFMPEG_PATH: "old.exe",
        CONTROL_WORKERS: "old",
        AUTH_WORKERS: "old",
        CONTROL_QUEUE: "old",
        AUTH_QUEUE: "old",
        ZENSTREAM_NETEASE_LYRICS: "1",
        PATH: "system",
      },
      {
        SECRET_KEY: "new",
        FFMPEG_PATH: "",
        CONTROL_WORKERS: "",
        AUTH_WORKERS: "",
        CONTROL_QUEUE: "",
        AUTH_QUEUE: "",
        ZENSTREAM_NETEASE_LYRICS: "0",
      },
    );
    expect(environment.SECRET_KEY).toBe("new");
    expect(environment.FFMPEG_PATH).toBeUndefined();
    expect(environment.CONTROL_WORKERS).toBeUndefined();
    expect(environment.AUTH_WORKERS).toBeUndefined();
    expect(environment.CONTROL_QUEUE).toBeUndefined();
    expect(environment.AUTH_QUEUE).toBeUndefined();
    expect(environment.ZENSTREAM_NETEASE_LYRICS).toBe("0");
    expect(environment.PATH).toBe("system");
    expect(environment.PYTHONUNBUFFERED).toBe("1");
  });

  it("uses three bounded crash retries", () => {
    expect([0, 1, 2, 3].map(crashRetryDelay)).toEqual([
      1_000,
      3_000,
      10_000,
      null,
    ]);
  });

  it("keeps one-time bootstrap credentials out of launcher logs", () => {
    expect(
      launcherLogLine("GET /api/ws/catalog?ticket=private&x=y HTTP/1.1"),
    ).toBe("GET /api/ws/catalog?<redacted> HTTP/1.1");
    expect(launcherLogLine("Username: root-admin")).toBe(
      "Username: <redacted>",
    );
    expect(launcherLogLine("Password: one-time-secret")).toBe(
      "Password: <redacted>",
    );
  });
});
