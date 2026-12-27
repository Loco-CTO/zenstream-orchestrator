import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { createInterface } from "node:readline";
import type { VerifiedStagedUpdate } from "./update-journal";

const journalName = "launcher-install-result.json";

export interface InstallResult {
  version: string;
  status: "pending" | "installed" | "failed";
  helperPid: number;
}

// The same helper verifies and holds the installer open for reading throughout
// the handoff. Its parameters never form PowerShell source or NSIS arguments.
const installScript = String.raw`
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$exe = $env:ZEN_LAUNCHER_INSTALL_CURRENT
$setup = $env:ZEN_LAUNCHER_INSTALL_ARTIFACT
$portable = $env:ZEN_LAUNCHER_INSTALL_DISTRIBUTION -ceq 'portable'
$version = $env:ZEN_LAUNCHER_INSTALL_VERSION
$journal = $env:ZEN_LAUNCHER_INSTALL_JOURNAL
$approved = $false
$replaced = $false
$incoming = $null
$backup = $null
function Record-Result([string]$status) {
  $record = @{ version = $version; status = $status; helperPid = $PID } | ConvertTo-Json -Compress
  $temp = $journal + '.' + $PID + '.tmp'
  $bytes = [Text.Encoding]::UTF8.GetBytes($record)
  $stream = [IO.File]::Open($temp, 'Create', 'Write', 'None')
  try {
    $stream.Write($bytes, 0, $bytes.Length)
    $stream.Flush($true)
  } finally {
    $stream.Dispose()
  }
  if ([IO.File]::Exists($journal)) {
    [IO.File]::Replace($temp, $journal, [NullString]::Value)
  } else {
    [IO.File]::Move($temp, $journal)
  }
}
function Assert-Product([string]$file, [string]$expectedVersion) {
  $metadata = [Diagnostics.FileVersionInfo]::GetVersionInfo($file)
  if ($metadata.ProductName -cne 'ZenStream Orchestrator' -or
      $metadata.ProductVersion -cne $expectedVersion) { throw 'Product identity mismatch' }
}
function Get-VerifiedSigner([string]$file) {
  $signature = Get-AuthenticodeSignature -LiteralPath $file
  if ($signature.Status -ne 'Valid' -or !$signature.SignerCertificate) {
    throw 'Invalid Windows signature'
  }
  return $signature.SignerCertificate.Thumbprint
}

function Swap-Portable([string]$incoming, [string]$target, [string]$backup) {
  $timeout = [Diagnostics.Stopwatch]::StartNew()
  while ($true) {
    try {
      if ($backup) {
        [IO.File]::Replace($incoming, $target, $backup)
      } else {
        [IO.File]::Replace($incoming, $target, [NullString]::Value)
      }
      return
    } catch [IO.IOException] {
      # The outer NSIS process can still hold its executable after Electron exits.
      $code = $_.Exception.HResult -band 0xffff
      if ($code -notin 32, 33, 1224 -or $timeout.ElapsedMilliseconds -ge 30000) { throw }
      Start-Sleep -Milliseconds 200
    }
  }
}

try {
  $parent = [Diagnostics.Process]::GetProcessById([int]$env:ZEN_LAUNCHER_INSTALL_PARENT)
  $null = $parent.Handle
  if ($portable) {
    $target = Get-Item -LiteralPath $exe
    if ($target.PSIsContainer -or ($target.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $target.Extension -ne '.exe' -or $exe -notmatch '^[A-Za-z]:\\') {
      throw 'Portable replacement requires a local executable'
    }
  } else {
    $key = 'Software\13633657-bed4-54b9-a783-899b3a9d31ca'
    $install = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($key)
    if (!$install) { throw 'No current-user installation' }
    try { $location = [string]$install.GetValue('InstallLocation') } finally { $install.Dispose() }
    if (!$location -or [IO.Path]::GetFullPath($location).TrimEnd('\') -ne [IO.Path]::GetDirectoryName($exe)) {
      throw 'Current-user registration does not match the running application'
    }
  }
  Assert-Product $exe $env:ZEN_LAUNCHER_INSTALL_CURRENT_VERSION
  $signer = Get-VerifiedSigner $exe
  $lockedSetup = [IO.File]::Open($setup, 'Open', 'Read', 'Read')
  try {
    Assert-Product $setup $version
    if ((Get-VerifiedSigner $setup) -cne $signer -or
        (Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash -ne $env:ZEN_LAUNCHER_INSTALL_SHA256) {
      throw 'Installer verification failed'
    }
    if ($portable) {
      # Copy through the verified open handle, staging on the existing executable's volume.
      $prefix = [IO.Path]::Combine([IO.Path]::GetDirectoryName($exe), '.zenstream-update-' + [Guid]::NewGuid().ToString('N'))
      $incoming = $prefix + '.incoming.exe'
      $backup = $prefix + '.previous.exe'
      $copy = [IO.File]::Open($incoming, 'CreateNew', 'Write', 'None')
      try {
        $lockedSetup.CopyTo($copy)
        $copy.Flush($true)
      } finally {
        $copy.Dispose()
      }
      if ((Get-FileHash -LiteralPath $incoming -Algorithm SHA256).Hash -ne $env:ZEN_LAUNCHER_INSTALL_SHA256) {
        throw 'Portable staging verification failed'
      }
      $originalHash = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash
    }
    [Console]::WriteLine('ready')
    if ([Console]::ReadLine() -cne 'install') { exit 1 }
    $approved = $true
    Record-Result 'pending'
    [Console]::WriteLine('approved')
    if (!$parent.WaitForExit(30000)) { throw 'Launcher did not exit' }
    if ($portable) {
      if ((Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ne $originalHash -or
          (Get-FileHash -LiteralPath $incoming -Algorithm SHA256).Hash -ne $env:ZEN_LAUNCHER_INSTALL_SHA256) {
        throw 'Portable files changed during handoff'
      }
      Swap-Portable $incoming $exe $backup
      $replaced = $true
    } else {
      $installer = Start-Process -FilePath $setup -ArgumentList '/S', '/currentuser', '--updated' -PassThru -Wait
      if ($installer.ExitCode -ne 0) { throw 'Installer exited with an error' }
    }
  } finally {
    $lockedSetup.Dispose()
  }
  Assert-Product $exe $version
  if ((Get-VerifiedSigner $exe) -cne $signer) { throw 'Installed signer mismatch' }
  if ($portable -and (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ne $env:ZEN_LAUNCHER_INSTALL_SHA256) {
    throw 'Installed Portable checksum mismatch'
  }
  Record-Result 'installed'
  Start-Process -FilePath $exe -ArgumentList '--updated' -WorkingDirectory ([IO.Path]::GetDirectoryName($exe))
} catch {
  if ($approved) {
    if ($replaced) {
      try {
        if ((Get-FileHash -LiteralPath $backup -Algorithm SHA256).Hash -ne $originalHash) {
          throw 'Portable backup checksum mismatch'
        }
        Swap-Portable $backup $exe $null
      } catch {
        # Keep the backup available for manual restoration.
      }
    }
    try { Record-Result 'failed' } catch {}
    if ($parent.HasExited) {
      try {
        Assert-Product $exe $env:ZEN_LAUNCHER_INSTALL_CURRENT_VERSION
        if ((Get-VerifiedSigner $exe) -ceq $signer) {
          Start-Process -FilePath $exe -WorkingDirectory ([IO.Path]::GetDirectoryName($exe))
        }
      } catch {
        # Partial or unverified application files must not start.
      }
    }
  }
  exit 1
} finally {
  if ($incoming -and [IO.File]::Exists($incoming)) {
    try { [IO.File]::Delete($incoming) } catch {}
  }
}
`;

export async function readInstallResult(
  userData: string,
): Promise<InstallResult | null> {
  try {
    const result = JSON.parse(
      await readFile(path.join(userData, journalName), "utf8"),
    ) as InstallResult;
    if (
      typeof result.version !== "string" ||
      !/^\d+\.\d+\.\d+(?:-rc\.\d+)?$/.test(result.version) ||
      !["pending", "installed", "failed"].includes(result.status) ||
      !Number.isSafeInteger(result.helperPid) ||
      result.helperPid <= 0
    ) {
      return null;
    }
    return result;
  } catch {
    return null;
  }
}

export function installInProgress(result: InstallResult): boolean {
  if (result.status !== "pending") return false;
  try {
    process.kill(result.helperPid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

export async function prepareInstalledUpdate(options: {
  artifact: VerifiedStagedUpdate;
  currentExecutable: string;
  currentVersion: string;
  userData: string;
}): Promise<{ commit(): Promise<void>; cancel(): void }> {
  const { artifact, currentExecutable, currentVersion, userData } = options;
  const systemRoot = process.env.SystemRoot;
  if (process.platform !== "win32" || !systemRoot) {
    throw new Error("This update requires manual installation.");
  }
  const child = spawn(
    path.join(
      systemRoot,
      "System32",
      "WindowsPowerShell",
      "v1.0",
      "powershell.exe",
    ),
    ["-NoProfile", "-NonInteractive", "-Command", installScript],
    {
      env: {
        ...process.env,
        PSModulePath: path.join(
          systemRoot,
          "System32",
          "WindowsPowerShell",
          "v1.0",
          "Modules",
        ),
        ZEN_LAUNCHER_INSTALL_CURRENT: currentExecutable,
        ZEN_LAUNCHER_INSTALL_CURRENT_VERSION: currentVersion,
        ZEN_LAUNCHER_INSTALL_ARTIFACT: artifact.file,
        ZEN_LAUNCHER_INSTALL_DISTRIBUTION: artifact.distribution,
        ZEN_LAUNCHER_INSTALL_VERSION: artifact.version,
        ZEN_LAUNCHER_INSTALL_SHA256: artifact.sha256,
        ZEN_LAUNCHER_INSTALL_PARENT: String(process.pid),
        ZEN_LAUNCHER_INSTALL_JOURNAL: path.join(userData, journalName),
      },
      windowsHide: true,
      detached: true,
      stdio: ["pipe", "pipe", "ignore"],
    },
  );
  child.stdin.on("error", () => undefined);
  const lines = createInterface({ input: child.stdout });
  function awaitMessage(message: string, error: string): Promise<void> {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(fail, 30_000);
      function cleanup() {
        clearTimeout(timer);
        lines.off("line", onLine);
        lines.off("close", fail);
        child.off("error", fail);
      }
      function fail() {
        cleanup();
        reject(new Error(error));
      }
      function onLine(line: string) {
        if (line !== message) return;
        cleanup();
        resolve();
      }
      lines.on("line", onLine);
      lines.once("close", fail);
      child.once("error", fail);
      if (child.exitCode !== null || child.signalCode !== null) fail();
    });
  }
  const cancel = () => {
    child.stdin.destroy();
    child.kill();
  };
  try {
    await awaitMessage(
      "ready",
      "The installer could not be verified for this Windows installation. Open the download folder to inspect it.",
    );
  } catch (error) {
    cancel();
    throw error;
  }
  return {
    cancel,
    async commit() {
      const confirmation = awaitMessage(
        "approved",
        "The installer could not be started. Retry or open the download folder.",
      );
      child.stdin.end("install\n");
      await confirmation;
      lines.close();
      child.stdout.destroy();
      child.unref();
    },
  };
}
