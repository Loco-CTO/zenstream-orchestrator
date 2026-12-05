import { stat } from "node:fs/promises";
import path from "node:path";
import { session } from "electron";
import type { BootstrapCredentials, SetupLibraryInput } from "../shared";

interface Library {
  name: string;
  directory: string;
}

/** Use the local server origin for requests that carry administrator credentials. */
export function getFirstRunOrigin(dashboardUrl: string): string {
  const url = new URL(dashboardUrl);
  if (
    url.protocol !== "http:" ||
    url.username ||
    url.password ||
    !["127.0.0.1", "[::1]"].includes(url.hostname)
  ) {
    throw new Error("Use a local connection to complete Orchestrator setup.");
  }
  return url.origin;
}

/** Manages a temporary administrator session for the Windows setup guide. */
export class FirstRunAdmin {
  private readonly partition = "launcher-first-run";

  /** Get the in-memory session after Electron is ready to make requests. */
  private browser() {
    return session.fromPartition(this.partition);
  }

  /** Send authenticated requests with a same-origin header and no redirects. */
  private request(origin: string, route: string, init: RequestInit = {}) {
    return this.browser().fetch(origin + route, {
      ...init,
      headers: { Origin: origin, ...init.headers },
      credentials: "include",
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
  }

  /** Start a fresh administrator session and find any existing media library. */
  async signIn(origin: string, credentials: BootstrapCredentials) {
    if (
      typeof credentials?.username !== "string" ||
      typeof credentials?.password !== "string" ||
      !credentials.username.trim() ||
      !credentials.password
    ) {
      throw new Error("Enter the administrator username and password.");
    }
    await this.browser().setProxy({ mode: "direct" });
    await this.browser().clearStorageData({ storages: ["cookies"] });
    const result = await this.request(origin, "/api/admin/login", {
      method: "POST",
      headers: {
        Username: credentials.username.trim(),
        Password: credentials.password,
      },
    });
    if (!result.ok) {
      throw new Error("The administrator sign-in was not accepted.");
    }
    return this.firstLibrary(origin);
  }

  /** Return the first physical library, if one has already been configured. */
  async firstLibrary(origin: string): Promise<Library | null> {
    const result = await this.request(origin, "/api/admin/libraries");
    if (!result.ok) throw new Error("Sign in as an administrator to continue.");
    const libraries = (await result.json()) as Library[];
    return libraries.find((library) => library.directory) ?? null;
  }

  /** Create the first physical library, reusing an existing one on retry. */
  async addLibrary(origin: string, input: SetupLibraryInput): Promise<Library> {
    const existing = await this.firstLibrary(origin);
    if (existing) return existing;
    const name = input.name.trim();
    const directory = input.directory.trim();
    if (!name || !["movies", "tv_series", "music"].includes(input.type)) {
      throw new Error("Enter a library name and choose the media type.");
    }
    if (
      !path.isAbsolute(directory) ||
      !(await stat(directory).catch(() => null))?.isDirectory()
    ) {
      throw new Error("Choose an existing folder that contains your media.");
    }
    const result = await this.request(origin, "/api/admin/libraries", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, type: input.type, directory }),
    });
    if (!result.ok) {
      const created = await this.firstLibrary(origin);
      if (created) return created;
      const body = (await result.json().catch(() => null)) as {
        detail?: unknown;
      } | null;
      throw new Error(
        typeof body?.detail === "string"
          ? body.detail
          : "Orchestrator could not add the library.",
      );
    }
    return (await result.json()) as Library;
  }

  /** Revoke the setup session and discard its local cookies. */
  async signOut(origin: string): Promise<void> {
    try {
      await this.request(origin, "/api/admin/logout", { method: "POST" });
    } finally {
      await this.browser().clearStorageData({ storages: ["cookies"] });
    }
  }
}
