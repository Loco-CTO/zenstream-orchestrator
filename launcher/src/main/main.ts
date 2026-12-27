import {
  access,
  cp,
  mkdir,
  readFile,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
  app,
  BrowserWindow,
  clipboard,
  dialog,
  ipcMain,
  Menu,
  safeStorage,
  session,
  shell,
  Tray,
  type IpcMainInvokeEvent,
} from "electron";
import type {
  BootstrapCredentials,
  EnvironmentKey,
  LauncherState,
  LogEntry,
  ReadLogsRequest,
  SaveConfigRequest,
  SetupLibraryInput,
} from "../shared";
import { ConfigStore } from "./config-store";
import { FirstRunAdmin, getFirstRunOrigin } from "./first-run-admin";
import { LauncherLogStore } from "./log-store";
import { BackendSupervisor, type BackendCommand } from "./supervisor";
import {
  discoverUpdate,
  isEligibleUpdate,
  type UpdateCandidate,
} from "./update-discovery";
import { downloadUpdate } from "./update-download";
import {
  installInProgress,
  prepareInstalledUpdate,
  readInstallResult,
  type InstallResult,
} from "./update-install";
import {
  ensureStagingRoot,
  recordStagedUpdate,
  recoverStagedUpdate,
  recoverVerifiedStagedUpdate,
  verifyStagedUpdate,
} from "./update-journal";

const configStore = new ConfigStore();
const firstRunAdmin = new FirstRunAdmin();
let logStore: LauncherLogStore | null = null;
let updateCandidate: UpdateCandidate | null = null;
let updateController: AbortController | null = null;
let pendingUpdateDownload: Promise<string> | null = null;
let downloadedUpdate: string | null = null;
let installingUpdate = false;
let activeRequests = 0;
let installResult: InstallResult | null = null;
let mainWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
let pendingCredentials: BootstrapCredentials | null = null;
let quitRequested = false;
let exitReady = false;
const firstRunConfigOption = "--first-run-config";
let openFirstRunConfig = process.argv.includes(firstRunConfigOption);
let packagedBackendCommand: BackendCommand | null = null;

const supervisor = new BackendSupervisor({
  resolveCommand: resolveBackendCommand,
  getEnvironment: () => configStore.environment(),
  persistLog: async (entry) => {
    if (!logStore) throw new Error("Launcher log store is not ready.");
    return logStore.append(entry);
  },
});

function resolveBackendCommand(): BackendCommand {
  if (app.isPackaged) {
    if (!packagedBackendCommand)
      throw new Error("Packaged Python environment is not ready.");
    return packagedBackendCommand;
  }
  const repository = path.resolve(__dirname, "../../..");
  const explicitBackend = process.env.ZENSTREAM_BACKEND_EXECUTABLE;
  if (explicitBackend) {
    return {
      command: explicitBackend,
      args: [],
      cwd: path.dirname(explicitBackend),
    };
  }
  return {
    command: process.env.ZENSTREAM_PYTHON || "python",
    args: [path.join(repository, "orchestrator", "launcher_entry.py")],
    cwd: repository,
  };
}

async function preparePackagedBackend(): Promise<void> {
  if (!app.isPackaged) return;
  const packagedRoot = path.join(process.resourcesPath, "backend");
  const sourceRoot = path.join(packagedRoot, "source");
  const pythonBase = path.join(packagedRoot, "python-base");
  const template = path.join(packagedRoot, "venv-template");
  const runtimeRoot = path.resolve(app.getPath("userData"), "runtime");
  const versionRoot = path.resolve(runtimeRoot, app.getVersion());
  const runtimeVenv = path.resolve(versionRoot, "venv");
  const preparingVenv = path.resolve(versionRoot, ".venv-preparing");
  const relative = path.relative(runtimeRoot, runtimeVenv);
  if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
    throw new Error(
      "Refusing to prepare a Python environment outside launcher runtime data.",
    );
  }
  const version = (
    await readFile(path.join(packagedRoot, "runtime-version.txt"), "utf8")
  ).trim();
  const pythonExecutable = path.join(pythonBase, "python.exe");
  const venvConfiguration = [
    `home = ${pythonBase}`,
    "include-system-site-packages = false",
    `version = ${version}`,
    `executable = ${pythonExecutable}`,
    `command = ${pythonExecutable} -m venv ${runtimeVenv}`,
    "",
  ].join("\n");
  try {
    await access(path.join(runtimeVenv, "Scripts", "python.exe"));
  } catch {
    await rm(runtimeVenv, { recursive: true, force: true });
    await rm(preparingVenv, { recursive: true, force: true });
    await mkdir(versionRoot, { recursive: true });
    try {
      await cp(template, preparingVenv, { recursive: true, force: true });
      await writeFile(
        path.join(preparingVenv, "pyvenv.cfg"),
        venvConfiguration,
        "utf8",
      );
      await rename(preparingVenv, runtimeVenv);
    } catch (error) {
      await rm(preparingVenv, { recursive: true, force: true });
      throw error;
    }
  }
  await writeFile(
    path.join(runtimeVenv, "pyvenv.cfg"),
    venvConfiguration,
    "utf8",
  );
  packagedBackendCommand = {
    command: path.join(runtimeVenv, "Scripts", "python.exe"),
    args: [
      path.join(sourceRoot, "orchestrator", "launcher_entry.py"),
      "--unified",
    ],
    cwd: sourceRoot,
  };
}

function iconPath(): string {
  return app.isPackaged
    ? path.join(process.resourcesPath, "assets", "icon.png")
    : path.resolve(__dirname, "../../../assets/icons/icon.png");
}

function send(channel: string, value?: unknown): void {
  if (mainWindow && !mainWindow.isDestroyed())
    mainWindow.webContents.send(channel, value);
}

supervisor.on("log", (entry: LogEntry) => send("launcher:log", entry));
supervisor.on("log-error", (error) =>
  console.error("Could not persist launcher log", error),
);
supervisor.on("state", (state: LauncherState) => {
  send("launcher:state", state);
  rebuildTray(state);
});
supervisor.on("credentials", (credentials: BootstrapCredentials) => {
  pendingCredentials = credentials;
  if (configStore.firstRunPending()) {
    configStore.rememberBootstrapCredentials(credentials).catch(() => {
      console.error("Could not preserve the initial administrator sign-in.");
    });
  }
  send("launcher:credentials", credentials);
  showWindow();
});

function assertTrustedSender(event: IpcMainInvokeEvent): void {
  const url = event.senderFrame?.url || "";
  const isMainFrame =
    mainWindow &&
    event.sender === mainWindow.webContents &&
    event.senderFrame === mainWindow.webContents.mainFrame;
  const packagedUrl = pathToFileURL(
    path.join(__dirname, "../../dist/index.html"),
  ).href;
  const trusted = app.isPackaged
    ? url === packagedUrl
    : url.startsWith("http://127.0.0.1:5173");
  if (!isMainFrame || !trusted)
    throw new Error("Rejected IPC request from an untrusted renderer.");
}

function registerHandler(
  channel: string,
  handler: (event: IpcMainInvokeEvent, ...args: never[]) => unknown,
): void {
  ipcMain.handle(channel, async (event, ...args) => {
    assertTrustedSender(event);
    return runLauncherRequest(() => handler(event, ...(args as never[])));
  });
}

async function runLauncherRequest<T>(operation: () => T): Promise<Awaited<T>> {
  if (installingUpdate) throw new Error("An update is being installed.");
  activeRequests++;
  try {
    return await operation();
  } finally {
    activeRequests--;
  }
}

function configureLoginStartup(enabled: boolean): void {
  app.setLoginItemSettings({
    openAtLogin: enabled,
    path: process.env.PORTABLE_EXECUTABLE_FILE || process.execPath,
    args: ["--hidden"],
  });
}

/** Require an unfinished setup and a running loopback server for administrator operations. */
function requireRunningFirstSetup(): string {
  if (!configStore.firstRunPending()) {
    throw new Error("Initial setup has already finished.");
  }
  const state = supervisor.snapshot();
  if (state.status !== "running") {
    throw new Error("Start Orchestrator before continuing setup.");
  }
  return getFirstRunOrigin(state.dashboardUrl);
}

function registerIpc(): void {
  registerHandler("launcher:initialize", () => ({
    config: configStore.view(),
    state: supervisor.snapshot(),
    credentials: pendingCredentials,
    firstRunPending: configStore.firstRunPending(),
    installedUpdateAvailable: app.isPackaged && process.platform === "win32",
    updateInstallFailed:
      installResult?.status === "failed" || installResult?.status === "pending",
  }));
  registerHandler("launcher:reset-defaults", () => configStore.defaults());
  registerHandler(
    "launcher:save-config",
    async (_event, request: SaveConfigRequest) => {
      const before = configStore.view();
      const config = await configStore.save(request);
      configureLoginStartup(config.startWithWindows);
      if (
        logStore &&
        before.environment.METADATA_PATH !== config.environment.METADATA_PATH
      ) {
        if (configStore.firstRunPending()) {
          pendingCredentials = configStore.bootstrapCredentials();
          send("launcher:credentials", pendingCredentials);
        }
        await logStore.setDirectory(
          path.join(config.environment.METADATA_PATH, "logs"),
        );
        send("launcher:logs-reset", undefined);
      }
      const changed =
        JSON.stringify(before.environment) !==
        JSON.stringify(config.environment);
      const requiresRestart = changed || request.secret.mode !== "keep";
      if (requiresRestart && supervisor.snapshot().status === "running") {
        supervisor.setRestartRequired(true);
      }
      const state = request.restart
        ? await supervisor.restart()
        : supervisor.snapshot();
      rebuildTray(state);
      return { config, state };
    },
  );
  registerHandler("launcher:start", () => supervisor.start());
  registerHandler("launcher:stop", () => supervisor.stop());
  registerHandler("launcher:restart", () => supervisor.restart());
  registerHandler("launcher:quit", async () => requestQuit());
  registerHandler("launcher:hide-window", () => {
    mainWindow?.hide();
  });
  registerHandler("launcher:open-player", async () => {
    const state = supervisor.snapshot();
    if (configStore.firstRunPending() || state.status !== "running")
      throw new Error("Complete setup and start ZenStream Server first.");
    await shell.openExternal(new URL("/", state.dashboardUrl).href);
  });
  registerHandler("launcher:check-for-updates", async () => {
    updateCandidate = null;
    updateCandidate = await discoverUpdate(app.getVersion());
    return updateCandidate?.version ?? null;
  });
  registerHandler("launcher:recover-staged-update", async () => {
    if (updateCandidate || updateController) return null;
    const root = path.join(
      app.getPath("temp"),
      "net.rystal.zenstream.orchestrator.update-staging",
    );
    const recovered = await recoverStagedUpdate(root);
    const distribution = process.env.PORTABLE_EXECUTABLE_FILE
      ? "portable"
      : "setup";
    if (
      !recovered ||
      updateCandidate ||
      updateController ||
      recovered.distribution !== distribution ||
      !isEligibleUpdate(app.getVersion(), recovered.version)
    )
      return null;
    downloadedUpdate = recovered.file;
    updateCandidate = {
      version: recovered.version,
      url: `https://github.com/Loco-CTO/zenstream-orchestrator/releases/tag/v${recovered.version}`,
    };
    return { version: recovered.version, distribution: recovered.distribution };
  });
  registerHandler("launcher:download-update", async () => {
    if (!updateCandidate) throw new Error("Check for updates first.");
    if (updateController) throw new Error("An update is already downloading.");
    const distribution = process.env.PORTABLE_EXECUTABLE_FILE
      ? "portable"
      : "setup";
    updateController = new AbortController();
    downloadedUpdate = null;
    try {
      const version = updateCandidate.version;
      const signal = updateController.signal;
      const root = path.join(
        app.getPath("temp"),
        "net.rystal.zenstream.orchestrator.update-staging",
      );
      pendingUpdateDownload = (async () => {
        await ensureStagingRoot(root);
        const result = await downloadUpdate({
          version,
          distribution,
          tempRoot: root,
          signal,
          progress: (value) => send("launcher:update-download-progress", value),
        });
        signal.throwIfAborted();
        await recordStagedUpdate(
          root,
          { version, distribution, file: result.file },
          result.sha256,
          signal,
        );
        signal.throwIfAborted();
        return result.file;
      })();
      downloadedUpdate = await pendingUpdateDownload;
      return distribution;
    } catch (error) {
      if (updateController.signal.aborted)
        throw new Error("Update download cancelled. You can retry.");
      throw error;
    } finally {
      updateController = null;
      pendingUpdateDownload = null;
    }
  });
  registerHandler("launcher:cancel-update-download", () => {
    updateController?.abort();
  });
  registerHandler("launcher:show-downloaded-update", async () => {
    const candidate = updateCandidate;
    const file = downloadedUpdate;
    if (!file || !candidate) throw new Error("Download the update first.");
    const root = path.join(
      app.getPath("temp"),
      "net.rystal.zenstream.orchestrator.update-staging",
    );
    const distribution = process.env.PORTABLE_EXECUTABLE_FILE
      ? "portable"
      : "setup";
    const verified = await verifyStagedUpdate(root, {
      file,
      version: candidate.version,
      distribution,
    });
    if (
      !verified ||
      downloadedUpdate !== file ||
      updateCandidate !== candidate
    ) {
      if (downloadedUpdate === file) downloadedUpdate = null;
      throw new Error(
        "The downloaded update is unavailable or changed. Download it again.",
      );
    }
    shell.showItemInFolder(file);
  });
  registerHandler("launcher:install-downloaded-update", async () => {
    const candidate = updateCandidate;
    const portableExecutable = process.env.PORTABLE_EXECUTABLE_FILE;
    if (
      !app.isPackaged ||
      process.platform !== "win32" ||
      !candidate ||
      !isEligibleUpdate(app.getVersion(), candidate.version)
    ) {
      throw new Error("This update requires manual installation.");
    }
    if (quitRequested || activeRequests !== 1 || pendingUpdateDownload) {
      throw new Error("Wait for the current Launcher operation, then retry.");
    }
    installingUpdate = true;
    rebuildTray();
    const previous = supervisor.snapshot();
    const shouldRestart = ["starting", "running", "restarting"].includes(
      previous.status,
    );
    let installer:
      Awaited<ReturnType<typeof prepareInstalledUpdate>> | undefined;
    let stopped = false;
    try {
      const artifact = await recoverVerifiedStagedUpdate(
        path.join(
          app.getPath("temp"),
          "net.rystal.zenstream.orchestrator.update-staging",
        ),
      );
      if (
        !artifact ||
        artifact.distribution !== (portableExecutable ? "portable" : "setup") ||
        artifact.file !== downloadedUpdate ||
        artifact.version !== candidate.version
      ) {
        throw new Error(
          "The downloaded update is unavailable or changed. Download it again.",
        );
      }
      installer = await prepareInstalledUpdate({
        artifact,
        currentExecutable: portableExecutable || process.execPath,
        currentVersion: app.getVersion(),
        userData: app.getPath("userData"),
      });
      await configStore.flush();
      const state = await supervisor.stop(false);
      if (state.status !== "stopped" || state.pid !== null) {
        throw new Error(
          "Orchestrator did not stop cleanly. Check its status and retry.",
        );
      }
      stopped = true;
      await logStore?.close();
      await installer.commit();
    } catch (error) {
      installer?.cancel();
      if (stopped && shouldRestart) await supervisor.start();
      installingUpdate = false;
      rebuildTray();
      throw error;
    }
    finishQuit();
  });
  registerHandler("launcher:open-update-release", async () => {
    if (!updateCandidate) throw new Error("Check for updates first.");
    await shell.openExternal(updateCandidate.url);
  });
  registerHandler("launcher:open-dashboard", async () => {
    if (configStore.firstRunPending()) {
      throw new Error("Complete first-run setup to open the dashboard.");
    }
    if (supervisor.snapshot().status !== "running") {
      throw new Error(
        "The dashboard is available after Orchestrator is running.",
      );
    }
    await shell.openExternal(supervisor.snapshot().dashboardUrl);
  });
  registerHandler(
    "launcher:choose-directory",
    async (_event, key: EnvironmentKey) => {
      if (key !== "METADATA_PATH")
        throw new Error("Unsupported directory setting.");
      const result = await dialog.showOpenDialog(mainWindow!, {
        properties: ["openDirectory", "createDirectory"],
      });
      return result.canceled ? null : result.filePaths[0] || null;
    },
  );
  registerHandler(
    "launcher:choose-executable",
    async (_event, key: EnvironmentKey) => {
      if (
        !(["FFMPEG_PATH", "FFPROBE_PATH"] as EnvironmentKey[]).includes(key)
      ) {
        throw new Error("Unsupported executable setting.");
      }
      const result = await dialog.showOpenDialog(mainWindow!, {
        properties: ["openFile"],
        filters: [{ name: "Windows executable", extensions: ["exe"] }],
      });
      return result.canceled ? null : result.filePaths[0] || null;
    },
  );
  registerHandler("launcher:open-data-folder", async () => {
    const directory = configStore.view().environment.METADATA_PATH;
    await mkdir(directory, { recursive: true });
    const error = await shell.openPath(directory);
    if (error) throw new Error(error);
  });
  registerHandler("launcher:open-logs-folder", async () => {
    const directory = path.join(
      configStore.view().environment.METADATA_PATH,
      "logs",
    );
    await mkdir(directory, { recursive: true });
    const error = await shell.openPath(directory);
    if (error) throw new Error(error);
  });
  registerHandler(
    "launcher:read-logs",
    async (_event, request: ReadLogsRequest) => {
      if (!logStore) throw new Error("Launcher log store is not ready.");
      return logStore.read(request);
    },
  );
  registerHandler("launcher:copy-log-text", (_event, text: string) => {
    if (
      typeof text !== "string" ||
      Buffer.byteLength(text, "utf8") > 2 * 1024 * 1024
    )
      throw new Error("The selected log text is too large to copy at once.");
    clipboard.writeText(text);
  });
  registerHandler("launcher:clear-logs", async () => {
    if (!logStore) return;
    await logStore.clear();
    send("launcher:logs-reset", undefined);
  });
  registerHandler("launcher:export-logs", async () => {
    const result = await dialog.showSaveDialog(mainWindow!, {
      defaultPath: `zenstream-launcher-${new Date().toISOString().slice(0, 10)}.log`,
      filters: [{ name: "Log file", extensions: ["log", "txt"] }],
    });
    if (result.canceled || !result.filePath) return false;
    if (!logStore) throw new Error("Launcher log store is not ready.");
    await logStore.exportTo(result.filePath);
    return true;
  });
  registerHandler("launcher:copy-and-acknowledge-credentials", async () => {
    if (!pendingCredentials)
      throw new Error("No bootstrap credentials are waiting to be copied.");
    clipboard.writeText(
      `Username: ${pendingCredentials.username}\nPassword: ${pendingCredentials.password}`,
    );
    if (configStore.firstRunPending()) {
      await configStore.acknowledgeBootstrapCredentials();
    }
    pendingCredentials = null;
  });
  registerHandler("launcher:setup-state", () =>
    firstRunAdmin.state(requireRunningFirstSetup()),
  );
  registerHandler(
    "launcher:sign-in-for-setup",
    async (_event, credentials?: BootstrapCredentials, create = false) => {
      const origin = requireRunningFirstSetup();
      const generated = pendingCredentials;
      const signIn = generated ?? credentials;
      if (!signIn) throw new Error("Enter your administrator sign-in.");
      const state = await firstRunAdmin.state(origin);
      if (create !== (state === "unclaimed") || (create && generated)) {
        throw new Error(
          "Server setup has changed. Reopen the launcher to continue.",
        );
      }
      const library = await firstRunAdmin.signIn(
        origin,
        signIn,
        create ? configStore.environment().METADATA_PATH : undefined,
      );
      if (generated) {
        clipboard.writeText(
          `Username: ${generated.username}\nPassword: ${generated.password}`,
        );
        await configStore.acknowledgeBootstrapCredentials();
        pendingCredentials = null;
        send("launcher:credentials", null);
      }
      return library;
    },
  );
  registerHandler("launcher:choose-setup-library-folder", async () => {
    requireRunningFirstSetup();
    const window = mainWindow;
    if (!window) throw new Error("The setup window is unavailable.");
    const result = await dialog.showOpenDialog(window, {
      properties: ["openDirectory"],
    });
    return result.canceled ? null : result.filePaths[0] || null;
  });
  registerHandler(
    "launcher:add-setup-library",
    (_event, input: SetupLibraryInput) =>
      firstRunAdmin.addLibrary(requireRunningFirstSetup(), input),
  );
  registerHandler("launcher:complete-first-run", async () => {
    const origin = requireRunningFirstSetup();
    if (pendingCredentials) {
      throw new Error(
        "Save your administrator credentials before finishing setup.",
      );
    }
    if (!(await firstRunAdmin.firstLibrary(origin))) {
      throw new Error("Add your first media library before finishing setup.");
    }
    await firstRunAdmin.complete(origin);
    await configStore.completeFirstRun();
    rebuildTray();
    firstRunAdmin.signOut(origin).catch(() => {
      console.warn("Could not revoke the initial setup session.");
    });
  });
}

function createWindow(): void {
  mainWindow = new BrowserWindow({
    width: 1_120,
    height: 760,
    minWidth: 820,
    minHeight: 600,
    show: false,
    backgroundColor: "#000000",
    icon: iconPath(),
    title: "ZenStream Orchestrator",
    webPreferences: {
      preload: path.join(__dirname, "../preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  mainWindow.removeMenu();
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  mainWindow.webContents.on("will-navigate", (event) => event.preventDefault());
  mainWindow.on("close", (event) => {
    if (!exitReady) {
      event.preventDefault();
      mainWindow?.hide();
    }
  });
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
  if (process.env.VITE_DEV_SERVER_URL) {
    void mainWindow.loadURL(process.env.VITE_DEV_SERVER_URL);
  } else {
    void mainWindow.loadFile(path.join(__dirname, "../../dist/index.html"));
  }
  mainWindow.once("ready-to-show", () => {
    if (
      configStore.firstRunPending() ||
      openFirstRunConfig ||
      !process.argv.includes("--hidden")
    ) {
      mainWindow?.show();
    }
  });
}

function showWindow(): void {
  if (!mainWindow) createWindow();
  mainWindow?.show();
  if (mainWindow?.isMinimized()) mainWindow.restore();
  mainWindow?.focus();
}

function rebuildTray(state = supervisor.snapshot()): void {
  if (!tray) return;
  const running = state.status === "running";
  const active = ["starting", "running", "restarting", "stopping"].includes(
    state.status,
  );
  const startup = configStore.view().startWithWindows;
  const setupPending = configStore.firstRunPending();
  tray.setToolTip(`ZenStream Orchestrator — ${state.status}`);
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: `Status: ${state.status}`, enabled: false },
      { type: "separator" },
      { label: "Show Launcher", click: showWindow },
      {
        label: "Open Dashboard",
        enabled: running && !setupPending,
        click: () => void shell.openExternal(state.dashboardUrl),
      },
      { type: "separator" },
      {
        label: "Start",
        enabled: !active && !setupPending && !installingUpdate,
        click: () =>
          void runLauncherRequest(() => supervisor.start()).catch(
            console.error,
          ),
      },
      {
        label: "Restart",
        enabled: active && !setupPending && !installingUpdate,
        click: () =>
          void runLauncherRequest(() => supervisor.restart()).catch(
            console.error,
          ),
      },
      {
        label: "Stop",
        enabled: active && !installingUpdate,
        click: () =>
          void runLauncherRequest(() => supervisor.stop()).catch(console.error),
      },
      { type: "separator" },
      {
        label: "Start with Windows",
        type: "checkbox",
        checked: startup,
        enabled: !setupPending && !installingUpdate,
        click: (item) => {
          const current = configStore.view();
          void runLauncherRequest(async () => {
            await configStore.save({
              environment: current.environment,
              secret: { mode: "keep" },
              startWithWindows: item.checked,
              restart: false,
            });
            configureLoginStartup(item.checked);
            rebuildTray();
            send("launcher:state", supervisor.snapshot());
          }).catch(console.error);
        },
      },
      { type: "separator" },
      {
        label: "Quit",
        enabled: !installingUpdate,
        click: () => void requestQuit(),
      },
    ]),
  );
}

async function requestQuit(): Promise<void> {
  if (quitRequested || installingUpdate) return;
  quitRequested = true;
  updateController?.abort();
  mainWindow?.hide();
  // Wait for the cancelled staging operation to close and remove its partial file.
  await pendingUpdateDownload?.catch(() => undefined);
  await supervisor.stop();
  await logStore?.close();
  await configStore.flush();
  finishQuit();
}

function finishQuit(): void {
  exitReady = true;
  tray?.destroy();
  tray = null;
  app.quit();
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", (_event, commandLine) => {
    if (commandLine.includes(firstRunConfigOption)) {
      openFirstRunConfig = true;
      if (!mainWindow) return;
      send("launcher:open-configuration");
    }
    showWindow();
  });
  app.on("before-quit", (event) => {
    if (!exitReady) {
      event.preventDefault();
      void requestQuit();
    }
  });
  app.on("window-all-closed", () => undefined);
  app
    .whenReady()
    .then(async () => {
      installResult = await readInstallResult(app.getPath("userData"));
      if (installResult && installInProgress(installResult)) {
        dialog.showErrorBox(
          "Launcher update in progress",
          "Orchestrator is being updated. Wait for the Launcher to reopen.",
        );
        finishQuit();
        return;
      }
      if (
        installResult?.status === "pending" &&
        installResult.version === app.getVersion()
      ) {
        installResult = { ...installResult, status: "installed" };
      }
      if (!safeStorage.isEncryptionAvailable()) {
        throw new Error(
          "ZenStream Orchestrator cannot protect SECRET_KEY with Windows secure storage.",
        );
      }
      await configStore.load();
      pendingCredentials = configStore.bootstrapCredentials();
      logStore = new LauncherLogStore(
        path.join(configStore.view().environment.METADATA_PATH, "logs"),
      );
      await preparePackagedBackend();
      configureLoginStartup(configStore.view().startWithWindows);
      session.defaultSession.setPermissionRequestHandler(
        (_webContents, _permission, callback) => callback(false),
      );
      registerIpc();
      createWindow();
      tray = new Tray(iconPath());
      tray.on("click", showWindow);
      rebuildTray();
      if (!openFirstRunConfig && !configStore.firstRunPending()) {
        await supervisor.start();
      }
    })
    .catch((error) => {
      dialog.showErrorBox("Launcher startup failed", String(error));
      exitReady = true;
      app.quit();
    });
}
