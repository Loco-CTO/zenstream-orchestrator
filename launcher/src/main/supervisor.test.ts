import { describe, expect, it, vi } from "vitest";
import {
  BackendSupervisor,
  buildBackendEnvironment,
  crashRetryDelay,
  dashboardUrlFor,
  launcherLogLine,
} from "./supervisor";

describe("backend supervisor helpers", () => {
  it("reports running only after readiness and version both succeed", async () => {
    const fetchMock = vi.fn(async (input: string | URL) => {
      return new URL(input.toString()).pathname === "/health/ready"
        ? Response.json({ status: "ok" })
        : Response.json({ version: "1.2.3", main: 4 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const supervisor = new BackendSupervisor({
      resolveCommand: () => ({
        command: process.execPath,
        args: [
          "-e",
          "process.stdin.resume();process.stdin.on('data',()=>process.exit(0))",
        ],
        cwd: process.cwd(),
      }),
      getEnvironment: () => ({}),
    });
    try {
      await supervisor.start();
      await vi.waitFor(() =>
        expect(supervisor.snapshot().status).toBe("running"),
      );
      expect(supervisor.snapshot().backendVersion).toBe("1.2.3+main.4");
      expect(
        fetchMock.mock.calls.map(
          ([input]) => new URL(input.toString()).pathname,
        ),
      ).toEqual(["/health/ready", "/api/version"]);
    } finally {
      await supervisor.stop();
      vi.unstubAllGlobals();
    }
  });

  it("ignores a delayed readiness response after the child stops", async () => {
    let releaseVersion!: (response: Response) => void;
    const pendingVersion = new Promise<Response>((resolve) => {
      releaseVersion = resolve;
    });
    const fetchMock = vi.fn(async (input: string | URL) => {
      if (new URL(input.toString()).pathname === "/health/ready")
        return Response.json({ status: "ok" });
      return pendingVersion;
    });
    vi.stubGlobal("fetch", fetchMock);
    const supervisor = new BackendSupervisor({
      resolveCommand: () => ({
        command: process.execPath,
        args: [
          "-e",
          "process.stdin.resume();process.stdin.on('data',()=>process.exit(0))",
        ],
        cwd: process.cwd(),
      }),
      getEnvironment: () => ({}),
    });
    try {
      await supervisor.start();
      await vi.waitFor(() =>
        expect(
          fetchMock.mock.calls.some(
            ([input]) => new URL(input.toString()).pathname === "/api/version",
          ),
        ).toBe(true),
      );
      await supervisor.stop();
      releaseVersion(Response.json({ version: "1.2.3" }));
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(supervisor.snapshot().status).toBe("stopped");
    } finally {
      releaseVersion(Response.json({ version: "1.2.3" }));
      await supervisor.stop();
      vi.unstubAllGlobals();
    }
  });

  it("does not report running while the backend readiness endpoint fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL) => {
        const target = new URL(input.toString());
        return target.pathname === "/health/ready"
          ? new Response("unavailable", { status: 503 })
          : Response.json({ version: "1.2.3" });
      }),
    );
    const supervisor = new BackendSupervisor({
      resolveCommand: () => ({
        command: process.execPath,
        args: [
          "-e",
          "process.stdin.resume();process.stdin.on('data',()=>process.exit(0))",
        ],
        cwd: process.cwd(),
      }),
      getEnvironment: () => ({}),
    });
    try {
      await supervisor.start();
      await new Promise((resolve) => setTimeout(resolve, 150));
      expect(supervisor.snapshot().status).toBe("starting");
    } finally {
      await supervisor.stop();
      vi.unstubAllGlobals();
    }
  });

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
