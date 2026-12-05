!ifndef BUILD_UNINSTALLER
  # Use our runtime choices for creation and keep electron-builder's uninstall cleanup.
  !define DO_NOT_CREATE_DESKTOP_SHORTCUT
  !define DO_NOT_CREATE_START_MENU_SHORTCUT

  !macro customPageAfterChangeDir
    Page custom ShowShortcutOptions
  !macroend

  !macro customFinishPage
    !ifndef HIDE_RUN_AFTER_FINISH
      !define MUI_FINISHPAGE_RUN
      !define MUI_FINISHPAGE_RUN_FUNCTION RunLauncherAfterInstall
      !define MUI_FINISHPAGE_SHOWREADME
      !define MUI_FINISHPAGE_SHOWREADME_TEXT "Open first-run configuration"
      !define MUI_FINISHPAGE_SHOWREADME_NOTCHECKED
      !define MUI_FINISHPAGE_SHOWREADME_FUNCTION OpenFirstRunConfiguration
      !define MUI_PAGE_CUSTOMFUNCTION_SHOW BindFinishChoices
    !endif
    !insertmacro MUI_PAGE_FINISH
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

      ${NSD_CreateLabel} 0u 52u 100% 11u "Install folder"
      Pop $0
      # Preview the same application subfolder that the install page will use.
      Push $INSTDIR
      !ifdef allowToChangeInstallationDirectory
        Call instFilesPre
      !endif
      StrCpy $1 $INSTDIR
      Pop $INSTDIR
      ${NSD_CreateText} 0u 65u 100% 14u "$1"
      Pop $0
      SendMessage $0 ${EM_SETREADONLY} 1 0

      ${If} $installMode == "all"
        StrCpy $1 "All users"
      ${Else}
        System::Call "advapi32::GetUserName(t.r1,*i${NSIS_MAX_STRLEN})i"
        StrCpy $1 "Only me ($1)"
      ${EndIf}
      ${NSD_CreateLabel} 0u 88u 100% 12u "Install for: $1"
      Pop $0
      nsDialogs::Show
    FunctionEnd

    Function SaveShortcutOptions
      Pop $0
      ${NSD_GetState} $startMenuShortcutCheckbox $startMenuShortcutState
      ${NSD_GetState} $desktopShortcutCheckbox $desktopShortcutState
    FunctionEnd

    !ifndef HIDE_RUN_AFTER_FINISH
      Function BindFinishChoices
        ${IfNot} ${RebootFlag}
          ${NSD_OnClick} $mui.FinishPage.Run SelectFinishAction
          ${NSD_OnClick} $mui.FinishPage.ShowReadme SelectFinishAction
        ${EndIf}
      FunctionEnd

      Function SelectFinishAction
        Pop $0
        ${NSD_GetState} $0 $1
        ${If} $1 == ${BST_CHECKED}
          ${If} $0 == $mui.FinishPage.Run
            ${NSD_Uncheck} $mui.FinishPage.ShowReadme
          ${Else}
            ${NSD_Uncheck} $mui.FinishPage.Run
          ${EndIf}
        ${EndIf}
      FunctionEnd

      Function RunLauncherAfterInstall
        ${If} ${isUpdated}
          StrCpy $1 "--updated"
        ${Else}
          StrCpy $1 ""
        ${EndIf}
        ${StdUtils.ExecShellAsUser} $0 "$launchLink" "open" "$1"
      FunctionEnd

      Function OpenFirstRunConfiguration
        ${StdUtils.ExecShellAsUser} $0 "$appExe" "open" "--first-run-config"
      FunctionEnd
    !endif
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
