!ifndef BUILD_UNINSTALLER
  # Use our runtime choices for creation and keep electron-builder's uninstall cleanup.
  !define DO_NOT_CREATE_DESKTOP_SHORTCUT
  !define DO_NOT_CREATE_START_MENU_SHORTCUT

  !macro customPageAfterChangeDir
    Page custom ShowShortcutOptions
  !macroend

  !macro customHeader
    Var shortcutOptionsScope
    Var startMenuShortcutState
    Var desktopShortcutState
    Var startMenuShortcutCheckbox
    Var desktopShortcutCheckbox

    Function ReadShortcutOptions
      StrCpy $shortcutOptionsScope $installMode
      ReadRegStr $startMenuShortcutState SHELL_CONTEXT "${INSTALL_REGISTRY_KEY}" CreateStartMenuShortcut
      ReadRegStr $desktopShortcutState SHELL_CONTEXT "${INSTALL_REGISTRY_KEY}" CreateDesktopShortcut
      ReadRegStr $0 SHELL_CONTEXT "${INSTALL_REGISTRY_KEY}" InstallLocation
      !insertmacro setLinkVars

      # Older installers have no saved choices. Use their existing links on upgrade.
      ${If} $startMenuShortcutState == ""
        StrCpy $startMenuShortcutState ${BST_CHECKED}
        ${If} $0 != ""
        ${AndIfNot} ${FileExists} "$oldStartMenuLink"
          StrCpy $startMenuShortcutState ${BST_UNCHECKED}
        ${EndIf}
      ${EndIf}

      ${If} $desktopShortcutState == ""
        StrCpy $desktopShortcutState ${BST_UNCHECKED}
        ${If} $0 != ""
        ${AndIf} ${FileExists} "$oldDesktopLink"
          StrCpy $desktopShortcutState ${BST_CHECKED}
        ${EndIf}
      ${EndIf}
      ClearErrors
    FunctionEnd

    Function ShowShortcutOptions
      ${If} $shortcutOptionsScope != $installMode
        Call ReadShortcutOptions
      ${EndIf}
      ${If} ${isUpdated}
        Abort
      ${EndIf}

      !insertmacro MUI_HEADER_TEXT "Shortcuts" "Choose where to create ZenStream Orchestrator shortcuts."
      nsDialogs::Create 1018
      Pop $0
      ${If} $0 == error
        Abort
      ${EndIf}

      ${NSD_CreateCheckbox} 0u 4u 100% 14u "Create a &Start menu shortcut"
      Pop $startMenuShortcutCheckbox
      ${NSD_SetState} $startMenuShortcutCheckbox $startMenuShortcutState
      ${NSD_OnClick} $startMenuShortcutCheckbox SaveShortcutOptions

      ${NSD_CreateCheckbox} 0u 24u 100% 14u "Create a &desktop shortcut"
      Pop $desktopShortcutCheckbox
      ${NSD_SetState} $desktopShortcutCheckbox $desktopShortcutState
      ${NSD_OnClick} $desktopShortcutCheckbox SaveShortcutOptions
      nsDialogs::Show
    FunctionEnd

    Function SaveShortcutOptions
      Pop $0
      ${NSD_GetState} $startMenuShortcutCheckbox $startMenuShortcutState
      ${NSD_GetState} $desktopShortcutCheckbox $desktopShortcutState
    FunctionEnd
  !macroend

  !macro customInit
    # Silent installs skip the page. NSIS's install section prefers an existing
    # all-users install even when both scopes exist and initMultiUser chose per-user.
    ${If} ${Silent}
      ${If} $hasPerMachineInstallation == "1"
      ${AndIf} $installMode != "all"
        SetShellVarContext all
        Call ReadShortcutOptions
        SetShellVarContext current
      ${Else}
        Call ReadShortcutOptions
      ${EndIf}
    ${EndIf}
  !macroend

  !macro ApplyShortcutChoice state link
    ${If} ${state} == ${BST_CHECKED}
      CreateShortCut "${link}" "$appExe" "" "$appExe" 0 "" "" "${APP_DESCRIPTION}"
      WinShell::SetLnkAUMI "${link}" "${APP_ID}"
    ${ElseIf} ${FileExists} "${link}"
      WinShell::UninstShortcut "${link}"
      Delete "${link}"
    ${EndIf}
  !macroend

  !macro customInstall
    !insertmacro ApplyShortcutChoice $startMenuShortcutState $newStartMenuLink
    ${IfNot} ${isNoDesktopShortcut}
      !insertmacro ApplyShortcutChoice $desktopShortcutState $newDesktopLink
    ${EndIf}

    StrCpy $launchLink "$appExe"
    ${If} ${FileExists} "$newStartMenuLink"
      StrCpy $launchLink "$newStartMenuLink"
    ${EndIf}

    WriteRegStr SHELL_CONTEXT "${INSTALL_REGISTRY_KEY}" CreateStartMenuShortcut "$startMenuShortcutState"
    WriteRegStr SHELL_CONTEXT "${INSTALL_REGISTRY_KEY}" CreateDesktopShortcut "$desktopShortcutState"
    System::Call 'Shell32::SHChangeNotify(i 0x08000000, i 0, p 0, p 0)'
    ClearErrors
  !macroend
!endif
