export type LifecycleStatus =
  "stopped" | "starting" | "running" | "stopping" | "restarting" | "error";

export type LogSource = "stdout" | "stderr" | "launcher";

export interface LogEntry {
  id: string;
  timestamp: string;
  source: LogSource;
  message: string;
}

export interface PagedLogEntry extends LogEntry {
  beforeCursor: LogCursor;
  afterCursor: LogCursor;
}

export type LogCursor = string;

export interface ReadLogsRequest {
  direction: "older" | "newer";
  cursor?: LogCursor;
  limit?: number;
  source?: LogSource | "all";
  query?: string;
}

export interface LogPage {
  entries: PagedLogEntry[];
  olderCursor: LogCursor | null;
  newerCursor: LogCursor | null;
  hasOlder: boolean;
  hasNewer: boolean;
  cursorExpired: boolean;
}

export interface BootstrapCredentials {
  username: string;
  password: string;
}

export interface LauncherState {
  status: LifecycleStatus;
  pid: number | null;
  error: string | null;
  restartRequired: boolean;
  backendVersion: string | null;
  dashboardUrl: string;
  startedAt: string | null;
}

export const ENVIRONMENT_KEYS = [
  "ORCHESTRATOR_HOST",
  "ORCHESTRATOR_PORT",
  "ZENSTREAM_PUBLIC_WEB_URL",
  "METADATA_PATH",
  "CORS_ORIGINS",
  "TRUSTED_PROXY_IPS",
  "ZENSTREAM_LOG_LEVEL",
  "FFMPEG_PATH",
  "FFPROBE_PATH",
  "MAX_TRANSCODES",
  "MAX_TRANSCODES_PER_USER",
  "PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS",
  // Stored launcher values reach the backend for the one-time provider migration.
  "ZENSTREAM_NETEASE_LYRICS",
  "FOREGROUND_WORKERS",
  "CONTROL_WORKERS",
  "AUTH_WORKERS",
  "CONTROL_QUEUE",
  "AUTH_QUEUE",
  "METADATA_ROOT_WORKERS",
  "METADATA_FETCH_WORKERS",
  "METADATA_ASSET_WORKERS",
  "METADATA_PROVIDER_TIMEOUT_SECONDS",
  "METADATA_IMAGE_TIMEOUT_SECONDS",
] as const;

export type EnvironmentKey = (typeof ENVIRONMENT_KEYS)[number];
export type EnvironmentConfig = Record<EnvironmentKey, string>;

export interface EditableConfig {
  environment: EnvironmentConfig;
  secretConfigured: boolean;
  startWithWindows: boolean;
}

export type SecretChange =
  { mode: "keep" } | { mode: "generate" } | { mode: "replace"; value: string };

export interface SaveConfigRequest {
  environment: EnvironmentConfig;
  secret: SecretChange;
  startWithWindows: boolean;
  restart: boolean;
}

export interface SaveConfigResult {
  config: EditableConfig;
  state: LauncherState;
}

export interface SetupLibraryInput {
  name: string;
  type: "movies" | "tv_series" | "music";
  directory: string;
}

export interface SetupLibrary {
  name: string;
  directory: string;
}

export interface UpdateDownloadProgress {
  received: number;
  total: number | null;
}

export interface LauncherBridge {
  initialize(): Promise<{
    config: EditableConfig;
    state: LauncherState;
    credentials: BootstrapCredentials | null;
    firstRunPending: boolean;
    installedUpdateAvailable: boolean;
    updateInstallFailed: boolean;
  }>;
  saveConfig(request: SaveConfigRequest): Promise<SaveConfigResult>;
  resetDefaults(): Promise<EditableConfig>;
  start(): Promise<LauncherState>;
  stop(): Promise<LauncherState>;
  restart(): Promise<LauncherState>;
  quit(): Promise<void>;
  hideWindow(): Promise<void>;
  openPlayer(): Promise<void>;
  openDashboard(): Promise<void>;
  checkForUpdates(): Promise<string | null>;
  openUpdateRelease(): Promise<void>;
  recoverStagedUpdate(): Promise<{
    version: string;
    distribution: "setup" | "portable";
  } | null>;
  downloadUpdate(): Promise<"setup" | "portable">;
  cancelUpdateDownload(): Promise<void>;
  showDownloadedUpdate(): Promise<void>;
  installDownloadedUpdate(): Promise<void>;
  onUpdateDownloadProgress(
    callback: (progress: UpdateDownloadProgress) => void,
  ): () => void;
  chooseDirectory(key: EnvironmentKey): Promise<string | null>;
  chooseExecutable(key: EnvironmentKey): Promise<string | null>;
  openDataFolder(): Promise<void>;
  openLogsFolder(): Promise<void>;
  readLogs(request: ReadLogsRequest): Promise<LogPage>;
  copyLogText(text: string): Promise<void>;
  clearLogs(): Promise<void>;
  exportLogs(): Promise<boolean>;
  copyAndAcknowledgeCredentials(): Promise<void>;
  setupState(): Promise<"unclaimed" | "configuring" | "ready">;
  signInForSetup(
    credentials?: BootstrapCredentials,
    create?: boolean,
  ): Promise<SetupLibrary | null>;
  chooseSetupLibraryFolder(): Promise<string | null>;
  addSetupLibrary(input: SetupLibraryInput): Promise<SetupLibrary>;
  completeFirstRun(): Promise<void>;
  onOpenConfiguration(callback: () => void): () => void;
  onState(callback: (state: LauncherState) => void): () => void;
  onPersistedLog(callback: (entry: PagedLogEntry) => void): () => void;
  onLogsReset(callback: () => void): () => void;
  onCredentials(
    callback: (credentials: BootstrapCredentials | null) => void,
  ): () => void;
}
