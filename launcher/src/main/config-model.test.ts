import { describe, expect, it } from "vitest";
import {
  defaultEnvironment,
  normalizeEnvironment,
  validateEnvironment,
} from "./config-model";

describe("launcher environment configuration", () => {
  it("keeps existing metadata timeout overrides and leaves new profiles managed", () => {
    const defaults = defaultEnvironment("C:/Data");
    for (const key of [
      "METADATA_PROVIDER_TIMEOUT_SECONDS",
      "METADATA_IMAGE_TIMEOUT_SECONDS",
    ] as const) {
      expect(defaults[key]).toBe("");
      expect(normalizeEnvironment({ [key]: "20" }, defaults)[key]).toBe("20");
      expect(validateEnvironment({ ...defaults, [key]: "0" })).not.toEqual([]);
    }
    expect(validateEnvironment(defaults)).toEqual([]);
  });

  it("leaves the dashboard in control unless a launcher override is saved", () => {
    const defaults = defaultEnvironment("C:/Data");
    const key = "PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS";
    expect(defaults[key]).toBe("");
    expect(validateEnvironment(defaults)).toEqual([]);
    for (const value of ["45", "120", ""]) {
      expect(normalizeEnvironment({ [key]: value }, defaults)[key]).toBe(value);
    }
    expect(validateEnvironment({ ...defaults, [key]: "0" })).not.toEqual([]);
  });

  it("uses local-only defaults with persistent Windows metadata", () => {
    const values = defaultEnvironment("C:\\Users\\Alice\\AppData\\Local");
    expect(values.ORCHESTRATOR_HOST).toBe("127.0.0.1");
    expect(values.ORCHESTRATOR_PORT).toBe("9088");
    expect(values.ZENSTREAM_PUBLIC_WEB_URL).toBe("");
    expect(values.ZENSTREAM_NETEASE_LYRICS).toBe("");
    expect(values.METADATA_PATH).toContain("ZenStream Orchestrator");
    expect(values.MAX_TRANSCODES).toBe("0");
    expect(values.CONTROL_WORKERS).toBe("8");
    expect(values.AUTH_WORKERS).toBe("4");
    expect(values.CONTROL_QUEUE).toBe("32");
    expect(values.AUTH_QUEUE).toBe("16");
  });

  it("merges missing stored values with current defaults", () => {
    const defaults = defaultEnvironment("C:\\Data");
    const normalized = normalizeEnvironment(
      { ORCHESTRATOR_PORT: " 9191 " },
      defaults,
    );
    expect(normalized.ORCHESTRATOR_PORT).toBe("9191");
    expect(normalized.ZENSTREAM_NETEASE_LYRICS).toBe("");
    expect(normalized.FOREGROUND_WORKERS).toBe("16");
    expect(normalized.CONTROL_WORKERS).toBe("8");
    expect(normalized.AUTH_WORKERS).toBe("4");
    expect(normalized.CONTROL_QUEUE).toBe("32");
    expect(normalized.AUTH_QUEUE).toBe("16");
  });

  it("honors the existing environment preference until the launcher saves a choice", () => {
    const defaults = defaultEnvironment("C:\\Data", " off ");
    expect(normalizeEnvironment({}, defaults).ZENSTREAM_NETEASE_LYRICS).toBe(
      "0",
    );
    expect(
      normalizeEnvironment({ ZENSTREAM_NETEASE_LYRICS: "1" }, defaults)
        .ZENSTREAM_NETEASE_LYRICS,
    ).toBe("1");
    expect(
      normalizeEnvironment(
        { ZENSTREAM_NETEASE_LYRICS: "0" },
        defaultEnvironment("C:\\Data", "yes"),
      ).ZENSTREAM_NETEASE_LYRICS,
    ).toBe("0");
  });

  it("rejects unsafe numeric and origin values", () => {
    const values = defaultEnvironment("C:\\Data");
    values.ORCHESTRATOR_PORT = "70000";
    values.CORS_ORIGINS = "file:///tmp";
    expect(validateEnvironment(values)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("ORCHESTRATOR_PORT"),
        expect.stringContaining("CORS origin"),
      ]),
    );
  });

  it("accepts a public web origin and rejects a URL with a path", () => {
    const values = defaultEnvironment("C:\\Data");
    values.ZENSTREAM_PUBLIC_WEB_URL = "https://stream.example.com";
    expect(validateEnvironment(values)).toEqual([]);
    values.ZENSTREAM_PUBLIC_WEB_URL = "https://stream.example.com/register";
    expect(validateEnvironment(values)).toEqual(
      expect.arrayContaining([expect.stringContaining("Public web URL")]),
    );
  });

  it("validates control and authentication worker settings", () => {
    const values = defaultEnvironment("C:\\Data");
    values.CONTROL_WORKERS = "0";
    values.AUTH_WORKERS = "17";
    values.CONTROL_QUEUE = "-1";
    values.AUTH_QUEUE = "129";

    expect(validateEnvironment(values)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("CONTROL_WORKERS"),
        expect.stringContaining("AUTH_WORKERS"),
        expect.stringContaining("CONTROL_QUEUE"),
        expect.stringContaining("AUTH_QUEUE"),
      ]),
    );
  });
});
