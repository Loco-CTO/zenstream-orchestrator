import { randomBytes } from "node:crypto";
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import path from "node:path";
import { app, safeStorage } from "electron";
import type {
  BootstrapCredentials,
  EditableConfig,
  EnvironmentConfig,
  SaveConfigRequest,
} from "../shared";
import {
  defaultEditableConfig,
  defaultEnvironment,
  normalizeEnvironment,
  validateEnvironment,
} from "./config-model";

interface StoredConfig {
  schemaVersion: 1;
  environment: EnvironmentConfig;
  encryptedSecret: string;
  startWithWindows: boolean;
  firstRunPending: boolean;
  encryptedBootstrap?: string;
}

export class ConfigStore {
  private stored: StoredConfig | null = null;
  private writes = Promise.resolve();

  private get localAppData(): string {
    return process.env.LOCALAPPDATA || path.dirname(app.getPath("userData"));
  }

  private get configPath(): string {
    return path.join(app.getPath("userData"), "launcher-config.json");
  }

  private encryptSecret(value: string): string {
    if (!safeStorage.isEncryptionAvailable()) {
      throw new Error("Windows secure storage is unavailable for SECRET_KEY.");
    }
    return safeStorage.encryptString(value).toString("base64");
  }

  private decryptSecret(value: string): string {
    if (!safeStorage.isEncryptionAvailable()) {
      throw new Error("Windows secure storage is unavailable for SECRET_KEY.");
    }
    return safeStorage.decryptString(Buffer.from(value, "base64"));
  }

  async load(): Promise<EditableConfig> {
    const defaults = defaultEnvironment(
      this.localAppData,
      process.env.ZENSTREAM_NETEASE_LYRICS,
    );
    try {
      const raw = JSON.parse(
        await readFile(this.configPath, "utf8"),
      ) as Partial<StoredConfig>;
      if (typeof raw.encryptedSecret !== "string" || !raw.encryptedSecret) {
        throw new Error("Stored SECRET_KEY is missing.");
      }
      this.decryptSecret(raw.encryptedSecret);
      this.stored = {
        schemaVersion: 1,
        environment: normalizeEnvironment(raw.environment ?? {}, defaults),
        encryptedSecret: raw.encryptedSecret,
        startWithWindows: Boolean(raw.startWithWindows),
        firstRunPending: raw.firstRunPending === true,
        encryptedBootstrap: raw.firstRunPending
          ? raw.encryptedBootstrap
          : undefined,
      };
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      this.stored = {
        schemaVersion: 1,
        environment: defaults,
        encryptedSecret: this.encryptSecret(randomBytes(32).toString("hex")),
        startWithWindows: false,
        firstRunPending: true,
      };
      await this.persist(this.stored);
    }
    return this.view();
  }

  view(): EditableConfig {
    if (!this.stored) throw new Error("Launcher configuration has not loaded.");
    return {
      environment: { ...this.stored.environment },
      secretConfigured: true,
      startWithWindows: this.stored.startWithWindows,
    };
  }

  /** Keep the guide active until the new profile completes setup. */
  firstRunPending(): boolean {
    return this.loaded().firstRunPending;
  }

  /** Recover the administrator credentials after an interrupted first run. */
  bootstrapCredentials(): BootstrapCredentials | null {
    const { encryptedBootstrap } = this.loaded();
    return encryptedBootstrap
      ? (JSON.parse(
          this.decryptSecret(encryptedBootstrap),
        ) as BootstrapCredentials)
      : null;
  }

  /** Protect generated credentials with Windows secure storage until copied. */
  rememberBootstrapCredentials(
    credentials: BootstrapCredentials,
  ): Promise<void> {
    const encryptedBootstrap = this.encryptSecret(JSON.stringify(credentials));
    return this.update((current) =>
      current.firstRunPending ? { ...current, encryptedBootstrap } : current,
    );
  }

  /** Discard the saved copy after the user copies the administrator sign-in. */
  acknowledgeBootstrapCredentials(): Promise<void> {
    return this.update((current) => ({
      ...current,
      encryptedBootstrap: undefined,
    }));
  }

  /** Persist setup completion and clear any remaining bootstrap credentials. */
  completeFirstRun(): Promise<void> {
    return this.update((current) => ({
      ...current,
      firstRunPending: false,
      encryptedBootstrap: undefined,
    }));
  }

  /** Wait for queued configuration writes before closing the launcher. */
  flush(): Promise<void> {
    return this.writes;
  }

  defaults(): EditableConfig {
    return defaultEditableConfig(this.localAppData);
  }

  environment(): NodeJS.ProcessEnv {
    if (!this.stored) throw new Error("Launcher configuration has not loaded.");
    const environment: NodeJS.ProcessEnv = {};
    for (const [key, value] of Object.entries(this.stored.environment)) {
      if (value !== "") environment[key] = value;
    }
    environment.SECRET_KEY = this.decryptSecret(this.stored.encryptedSecret);
    return environment;
  }

  async save(request: SaveConfigRequest): Promise<EditableConfig> {
    if (!this.stored) throw new Error("Launcher configuration has not loaded.");
    const environment = normalizeEnvironment(
      request.environment,
      defaultEnvironment(this.localAppData),
    );
    const errors = validateEnvironment(environment);
    if (errors.length) throw new Error(errors.join("\n"));

    let encryptedSecret: string | undefined;
    if (request.secret.mode === "generate") {
      encryptedSecret = this.encryptSecret(randomBytes(32).toString("hex"));
    } else if (request.secret.mode === "replace") {
      if (request.secret.value.trim().length < 32) {
        throw new Error("SECRET_KEY must contain at least 32 characters.");
      }
      encryptedSecret = this.encryptSecret(request.secret.value);
    }
    await this.update((current) => ({
      ...current,
      environment,
      encryptedSecret: encryptedSecret ?? current.encryptedSecret,
      startWithWindows: request.startWithWindows,
      encryptedBootstrap:
        environment.METADATA_PATH === current.environment.METADATA_PATH
          ? current.encryptedBootstrap
          : undefined,
    }));
    return this.view();
  }

  /** Require a loaded profile before reading or updating its state. */
  private loaded(): StoredConfig {
    if (!this.stored) throw new Error("Launcher configuration has not loaded.");
    return this.stored;
  }

  /** Serialize writes and publish each state only after it is saved. */
  private update(
    change: (current: StoredConfig) => StoredConfig,
  ): Promise<void> {
    const write = this.writes.then(async () => {
      const current = this.loaded();
      const changed = change(current);
      if (changed === current) return;
      await this.persist(changed);
      this.stored = changed;
    });
    this.writes = write.catch(() => undefined);
    return write;
  }

  /** Write a complete profile atomically so an interruption leaves readable data. */
  private async persist(config: StoredConfig): Promise<void> {
    const directory = path.dirname(this.configPath);
    const temporary = `${this.configPath}.${process.pid}.tmp`;
    await mkdir(directory, { recursive: true });
    await writeFile(temporary, `${JSON.stringify(config, null, 2)}\n`, {
      encoding: "utf8",
      mode: 0o600,
    });
    await rename(temporary, this.configPath);
  }
}
