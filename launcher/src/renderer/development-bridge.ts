import type {
  EditableConfig,
  LauncherBridge,
  LauncherState,
  LogEntry,
  LogPage,
  PagedLogEntry,
} from "../shared";

const config: EditableConfig = {
  environment: {
    ORCHESTRATOR_HOST: "127.0.0.1",
    ORCHESTRATOR_PORT: "9088",
    ZENSTREAM_PUBLIC_WEB_URL: "",
    METADATA_PATH:
      "C:\\Users\\Example\\AppData\\Local\\ZenStream Orchestrator\\metadata",
    CORS_ORIGINS: "",
    TRUSTED_PROXY_IPS: "",
    ZENSTREAM_LOG_LEVEL: "INFO",
    FFMPEG_PATH: "",
    FFPROBE_PATH: "",
    MAX_TRANSCODES: "0",
    MAX_TRANSCODES_PER_USER: "0",
    PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS: "",
    ZENSTREAM_NETEASE_LYRICS: "",
    FOREGROUND_WORKERS: "16",
    CONTROL_WORKERS: "8",
    AUTH_WORKERS: "4",
    CONTROL_QUEUE: "32",
    AUTH_QUEUE: "16",
    METADATA_ROOT_WORKERS: "12",
    METADATA_FETCH_WORKERS: "12",
    METADATA_ASSET_WORKERS: "12",
    METADATA_PROVIDER_TIMEOUT_SECONDS: "",
    METADATA_IMAGE_TIMEOUT_SECONDS: "",
  },
  secretConfigured: true,
  startWithWindows: false,
};

let state: LauncherState = {
  status: "running",
  pid: 9_088,
  error: null,
  restartRequired: false,
  backendVersion: "0.4.1+main.24",
  dashboardUrl: "http://127.0.0.1:9088/web/",
  startedAt: new Date().toISOString(),
};

const initialLogs: LogEntry[] = [
  {
    id: "demo-1",
    timestamp: new Date().toISOString(),
    source: "launcher",
    message: "Starting backend from the dedicated launcher environment",
  },
  {
    id: "demo-2",
    timestamp: new Date().toISOString(),
    source: "stdout",
    message: "Application startup complete.",
  },
  {
    id: "demo-3",
    timestamp: new Date().toISOString(),
    source: "launcher",
    message: "Backend ready at http://127.0.0.1:9088/web/",
  },
];

const stateListeners = new Set<(value: LauncherState) => void>();

function setState(changes: Partial<LauncherState>): LauncherState {
  state = { ...state, ...changes };
  stateListeners.forEach((listener) => listener({ ...state }));
  return { ...state };
}

export function createDevelopmentBridge(): LauncherBridge {
  const page: LogPage = {
    entries: initialLogs.map((entry, index) => ({
      ...entry,
      beforeCursor: `demo-before-${index}`,
      afterCursor: `demo-after-${index}`,
    })),
    olderCursor: null,
    newerCursor: null,
    hasOlder: false,
    hasNewer: false,
    cursorExpired: false,
  };
  return {
    initialize: () =>
      Promise.resolve({
        config: structuredClone(config),
        state: { ...state },
        credentials: null,
        firstRunPending: false,
        installedUpdateAvailable: false,
        updateInstallFailed: false,
      }),
    saveConfig: async (request) => ({
      config: {
        environment: { ...request.environment },
        secretConfigured: true,
        startWithWindows: request.startWithWindows,
      },
      state: request.restart
        ? setState({ status: "running", restartRequired: false })
        : setState({ restartRequired: true }),
    }),
    resetDefaults: async () => structuredClone(config),
    start: async () => setState({ status: "running", error: null }),
    stop: async () => setState({ status: "stopped", pid: null }),
    restart: async () =>
      setState({ status: "running", error: null, restartRequired: false }),
    quit: async () => undefined,
    hideWindow: async () => undefined,
    openPlayer: async () => undefined,
    openDashboard: async () => undefined,
    checkForUpdates: async () => null,
    openUpdateRelease: async () => undefined,
    recoverStagedUpdate: async () => null,
    downloadUpdate: async () => "setup",
    cancelUpdateDownload: async () => undefined,
    showDownloadedUpdate: async () => undefined,
    installDownloadedUpdate: async () => undefined,
    onUpdateDownloadProgress: () => () => undefined,
    chooseDirectory: async () => null,
    chooseExecutable: async () => null,
    openDataFolder: async () => undefined,
    openLogsFolder: async () => undefined,
    readLogs: async () => structuredClone(page),
    copyLogText: async () => undefined,
    clearLogs: async () => undefined,
    exportLogs: async () => false,
    copyAndAcknowledgeCredentials: async () => undefined,
    setupState: () => Promise.resolve("ready"),
    signInForSetup: () => Promise.resolve(null),
    chooseSetupLibraryFolder: () => Promise.resolve(null),
    addSetupLibrary: ({ name, directory }) =>
      Promise.resolve({ name, directory }),
    completeFirstRun: () => Promise.resolve(),
    onOpenConfiguration: () => () => undefined,
    onState: (listener) => {
      stateListeners.add(listener);
      return () => stateListeners.delete(listener);
    },
    onPersistedLog: (_listener: (entry: PagedLogEntry) => void) => () =>
      undefined,
    onLogsReset: () => () => undefined,
    onCredentials: () => () => undefined,
  };
}
