import { beforeEach, describe, expect, it, vi } from "vitest";
import path from "node:path";
import { FirstRunAdmin, getFirstRunOrigin } from "./first-run-admin";

const { fetchLocal, readCode, clearStorageData, setProxy } = vi.hoisted(() => ({
  fetchLocal: vi.fn(),
  readCode: vi.fn(),
  clearStorageData: vi.fn(),
  setProxy: vi.fn(),
}));
vi.mock("electron", () => ({
  session: {
    fromPartition: () => ({ fetch: fetchLocal, clearStorageData, setProxy }),
  },
}));
vi.mock("node:fs/promises", () => ({ readFile: readCode, stat: vi.fn() }));
const credentials = { username: "owner", password: "example-password" };
const origin = "http://127.0.0.1:9088";
const directory = path.resolve("example");
const client = new FirstRunAdmin();

describe("first run administrator", () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });
  it("rejects remote and credential-bearing origins", () => {
    expect(getFirstRunOrigin(origin + "/web/")).toBe(origin);
    for (const url of [
      "https://example.test",
      "http://user@127.0.0.1",
      "http://localhost",
      "http://127.0.0.1.example.test",
    ])
      expect(() => getFirstRunOrigin(url)).toThrow();
  });
  it("uses only the local setup code for the initial claim", async () => {
    const code = "a".repeat(43);
    readCode.mockResolvedValue(code);
    fetchLocal
      .mockResolvedValueOnce(Response.json({ username: "owner" }))
      .mockResolvedValueOnce(Response.json([]));
    expect(await client.signIn(origin, credentials, directory)).toBeNull();
    expect(readCode).toHaveBeenCalledWith(
      path.join(directory, ".zenstream-setup-code"),
      "utf8",
    );
    expect(fetchLocal).toHaveBeenCalledWith(
      origin + "/api/setup/claim",
      expect.objectContaining({
        method: "POST",
        redirect: "error",
        credentials: "include",
        headers: expect.objectContaining({ Origin: origin }),
      }),
    );
    expect(JSON.parse(fetchLocal.mock.calls[0][1].body)).toEqual({
      ...credentials,
      code,
    });
    expect(setProxy).toHaveBeenCalledWith({ mode: "direct" });
  });
  it("never sends a claim if the code is missing", async () => {
    readCode.mockRejectedValue(new Error("missing"));
    await expect(client.signIn(origin, credentials, directory)).rejects.toThrow(
      "Setup code unavailable",
    );
    expect(fetchLocal).not.toHaveBeenCalled();
  });
  it("keeps existing profiles on the ordinary login endpoint", async () => {
    fetchLocal
      .mockResolvedValueOnce(new Response(null, { status: 404 }))
      .mockResolvedValueOnce(Response.json({ username: "owner" }))
      .mockResolvedValueOnce(
        Response.json([{ directory: "library", name: "Songs" }]),
      );
    expect(await client.state(origin)).toBe("ready");
    expect((await client.signIn(origin, credentials))?.name).toBe("Songs");
    expect(readCode).not.toHaveBeenCalled();
    expect(fetchLocal.mock.calls[1][0]).toBe(origin + "/api/admin/login");
  });
  it("requires backend acknowledgement before completing local setup", async () => {
    fetchLocal
      .mockResolvedValueOnce(Response.json({ state: "configuring" }))
      .mockResolvedValueOnce(new Response(null, { status: 409 }));
    await expect(client.complete(origin)).rejects.toThrow("root administrator");
    expect(fetchLocal.mock.calls[1][0]).toBe(
      origin + "/api/admin/setup/complete",
    );
  });
});
