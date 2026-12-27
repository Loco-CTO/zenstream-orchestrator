import { describe, expect, it, vi } from "vitest";
import {
  discoverUpdate,
  isEligibleUpdate,
  selectUpdate,
} from "./update-discovery";

function release(version: string, prerelease = false) {
  return {
    tag_name: `v${version}`,
    draft: false,
    prerelease,
    assets: [
      { name: `ZenStream-Orchestrator-Setup-${version}-x64.exe` },
      { name: `ZenStream-Orchestrator-Portable-${version}-x64.exe` },
      { name: "SHA256SUMS.txt" },
    ],
  };
}

describe("Launcher update discovery", () => {
  it("only recovers a newer staged update on the allowed channel", () => {
    expect(isEligibleUpdate("1.13.0", "1.13.0-rc.2")).toBe(false);
    expect(isEligibleUpdate("1.12.1", "1.13.0-rc.2")).toBe(false);
    expect(isEligibleUpdate("1.13.0-rc.2", "1.13.0")).toBe(true);
    expect(isEligibleUpdate("unknown", "1.13.0")).toBe(false);
  });
  it("keeps stable installations on the stable channel and chooses the highest release", () => {
    expect(
      selectUpdate("1.12.1", [
        release("1.13.0-rc.2", true),
        release("1.12.3"),
        release("1.12.2"),
      ]),
    ).toEqual({
      version: "1.12.3",
      url: "https://github.com/Loco-CTO/zenstream-orchestrator/releases/tag/v1.12.3",
    });
  });
  it("allows a release candidate to progress to newer candidates and the final release", () => {
    expect(
      selectUpdate("1.13.0-rc.2", [
        release("1.13.0-rc.10", true),
        release("1.13.0"),
      ])?.version,
    ).toBe("1.13.0");
  });
  it("does not advertise incomplete, draft or malformed releases", () => {
    expect(
      selectUpdate("1.12.1", [
        { ...release("1.13.0"), assets: [] },
        { ...release("1.14.0"), draft: true },
        release("1.15.0-rc.1"),
      ]),
    ).toBeNull();
    expect(
      selectUpdate("1.12.1", [{ ...release("1.13.0"), tag_name: "1.13.0" }]),
    ).toBeNull();
    expect(() => selectUpdate("unknown", [])).toThrow();
  });
  it("reports network errors and requests only the fixed GitHub endpoint", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValue(new Response("", { status: 403 }));
    await expect(discoverUpdate("1.12.1", fetcher)).rejects.toThrow("HTTP 403");
    expect(fetcher.mock.calls[0][0]).toBe(
      "https://api.github.com/repos/Loco-CTO/zenstream-orchestrator/releases?per_page=100",
    );
  });
});
