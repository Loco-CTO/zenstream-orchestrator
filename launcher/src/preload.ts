import { contextBridge, ipcRenderer } from "electron";
import type {
  BootstrapCredentials,
  EnvironmentKey,
  LauncherBridge,
  LauncherState,
  PagedLogEntry,
  ReadLogsRequest,
  LogPage,
  SaveConfigRequest,
} from "./shared";

function subscribe<T>(
  channel: string,
  callback: (value: T) => void,
): () => void {
  const listener = (_event: Electron.IpcRendererEvent, value: T) =>
    callback(value);
  ipcRenderer.on(channel, listener);
  return () => ipcRenderer.removeListener(channel, listener);
}

const bridge: LauncherBridge = {
  initialize: () => ipcRenderer.invoke("launcher:initialize"),
  saveConfig: (request: SaveConfigRequest) =>
    ipcRenderer.invoke("launcher:save-config", request),
  resetDefaults: () => ipcRenderer.invoke("launcher:reset-defaults"),
  start: () => ipcRenderer.invoke("launcher:start"),
  stop: () => ipcRenderer.invoke("launcher:stop"),
  restart: () => ipcRenderer.invoke("launcher:restart"),
  quit: () => ipcRenderer.invoke("launcher:quit"),
  hideWindow: () => ipcRenderer.invoke("launcher:hide-window"),
  openPlayer: () => ipcRenderer.invoke("launcher:open-player"),
  openDashboard: () => ipcRenderer.invoke("launcher:open-dashboard"),
  checkForUpdates: () => ipcRenderer.invoke("launcher:check-for-updates"),
  openUpdateRelease: () => ipcRenderer.invoke("launcher:open-update-release"),
  recoverStagedUpdate: () =>
    ipcRenderer.invoke("launcher:recover-staged-update"),
  downloadUpdate: () => ipcRenderer.invoke("launcher:download-update"),
  cancelUpdateDownload: () =>
    ipcRenderer.invoke("launcher:cancel-update-download"),
  showDownloadedUpdate: () =>
    ipcRenderer.invoke("launcher:show-downloaded-update"),
  installDownloadedUpdate: () =>
    ipcRenderer.invoke("launcher:install-downloaded-update"),
  onUpdateDownloadProgress: (callback) =>
    subscribe("launcher:update-download-progress", callback),
  chooseDirectory: (key: EnvironmentKey) =>
    ipcRenderer.invoke("launcher:choose-directory", key),
  chooseExecutable: (key: EnvironmentKey) =>
    ipcRenderer.invoke("launcher:choose-executable", key),
  openDataFolder: () => ipcRenderer.invoke("launcher:open-data-folder"),
  openLogsFolder: () => ipcRenderer.invoke("launcher:open-logs-folder"),
  readLogs: (request: ReadLogsRequest): Promise<LogPage> =>
    ipcRenderer.invoke("launcher:read-logs", request),
  copyLogText: (text: string) =>
    ipcRenderer.invoke("launcher:copy-log-text", text),
  clearLogs: () => ipcRenderer.invoke("launcher:clear-logs"),
  exportLogs: () => ipcRenderer.invoke("launcher:export-logs"),
  copyAndAcknowledgeCredentials: () =>
    ipcRenderer.invoke("launcher:copy-and-acknowledge-credentials"),
  setupState: () => ipcRenderer.invoke("launcher:setup-state"),
  signInForSetup: (credentials, create) =>
    ipcRenderer.invoke("launcher:sign-in-for-setup", credentials, create),
  chooseSetupLibraryFolder: () =>
    ipcRenderer.invoke("launcher:choose-setup-library-folder"),
  addSetupLibrary: (input) =>
    ipcRenderer.invoke("launcher:add-setup-library", input),
  completeFirstRun: () => ipcRenderer.invoke("launcher:complete-first-run"),
  onOpenConfiguration: (callback) =>
    subscribe("launcher:open-configuration", callback),
  onState: (callback: (state: LauncherState) => void) =>
    subscribe("launcher:state", callback),
  onPersistedLog: (callback: (entry: PagedLogEntry) => void) =>
    subscribe("launcher:log", callback),
  onLogsReset: (callback: () => void) => {
    const listener = () => callback();
    ipcRenderer.on("launcher:logs-reset", listener);
    return () => ipcRenderer.removeListener("launcher:logs-reset", listener);
  },
  onCredentials: (
    callback: (credentials: BootstrapCredentials | null) => void,
  ) => subscribe("launcher:credentials", callback),
};

contextBridge.exposeInMainWorld("zenstreamLauncher", bridge);
