/** A release candidate is only offered to an existing prerelease installation. */
type Version = { parts: bigint[]; rc: bigint | null };

function parseVersion(value: string): Version | null {
  const match =
    /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.(0|[1-9]\d*))?$/.exec(
      value,
    );
  if (!match) return null;
  return {
    parts: match.slice(1, 4).map(BigInt),
    rc: match[4] === undefined ? null : BigInt(match[4]),
  };
}

function compare(a: Version, b: Version): number {
  for (let i = 0; i < 3; i++) {
    if (a.parts[i] !== b.parts[i]) return a.parts[i] > b.parts[i] ? 1 : -1;
  }
  if (a.rc === b.rc) return 0;
  if (a.rc === null) return 1;
  if (b.rc === null) return -1;
  return a.rc > b.rc ? 1 : -1;
}

/** Apply the same channel and version policy to a recovered download. */
export function isEligibleUpdate(current: string, candidate: string): boolean {
  const installed = parseVersion(current);
  const available = parseVersion(candidate);
  return Boolean(
    installed &&
    available &&
    (installed.rc !== null || available.rc === null) &&
    compare(available, installed) > 0,
  );
}

export interface UpdateCandidate {
  version: string;
  url: string;
}

/** Reject unknown versions and releases without both Windows distribution artifacts. */
export function selectUpdate(
  current: string,
  releases: unknown,
): UpdateCandidate | null {
  const installed = parseVersion(current);
  if (!installed || !Array.isArray(releases))
    throw new Error(
      "Unable to determine update availability for this version.",
    );
  let best: { version: Version; tag: string } | null = null;
  for (const item of releases) {
    if (
      !item ||
      typeof item !== "object" ||
      item.draft !== false ||
      typeof item.tag_name !== "string" ||
      !item.tag_name.startsWith("v") ||
      typeof item.prerelease !== "boolean"
    )
      continue;
    const version = parseVersion(item.tag_name);
    if (
      !version ||
      item.prerelease !== (version.rc !== null) ||
      (installed.rc === null && item.prerelease) ||
      compare(version, installed) <= 0 ||
      !Array.isArray(item.assets)
    )
      continue;
    const text = item.tag_name.replace(/^v/, "");
    const names = new Set(
      item.assets.map((asset: unknown) =>
        typeof asset === "object" && asset !== null && "name" in asset
          ? asset.name
          : null,
      ),
    );
    if (
      !names.has(`ZenStream-Orchestrator-Setup-${text}-x64.exe`) ||
      !names.has(`ZenStream-Orchestrator-Portable-${text}-x64.exe`) ||
      !names.has("SHA256SUMS.txt")
    )
      continue;
    if (!best || compare(version, best.version) > 0)
      best = { version, tag: item.tag_name };
  }
  return best
    ? {
        version: best.tag.replace(/^v/, ""),
        url: `https://github.com/Loco-CTO/zenstream-orchestrator/releases/tag/${best.tag}`,
      }
    : null;
}

/** GitHub data is read only; installation remains an explicit manual action. */
export async function discoverUpdate(
  current: string,
  fetcher: typeof fetch = fetch,
): Promise<UpdateCandidate | null> {
  const response = await fetcher(
    "https://api.github.com/repos/Loco-CTO/zenstream-orchestrator/releases?per_page=100",
    {
      headers: { Accept: "application/vnd.github+json" },
      signal: AbortSignal.timeout(15_000),
      redirect: "error",
    },
  );
  if (!response.ok)
    throw new Error(
      `Update check failed (HTTP ${response.status}). Please try again.`,
    );
  return selectUpdate(current, await response.json());
}
