!define APP_NAME "Spider Manager"
!define APP_VERSION "1.1.0"
!define APP_PUBLISHER "Spider Manager Team"
!define APP_EXE "SpiderManager.exe"
!define APP_WEBSITE "https://github.com/zikani/spider-manager"

Name "${APP_NAME}"
OutFile "SpiderManager-${APP_VERSION}-Setup.exe"
InstallDir "$PROGRAMFILES\Spider Manager"
InstallDirRegKey HKLM "Software\SpiderManager" "InstallLocation"
RequestExecutionLevel admin

; Interface settings
!include "MUI2.nsh"
!define MUI_ABORTWARNING
!define MUI_ICON "resources\icons\brand\spider_logo.ico"
!define MUI_UNICON "resources\icons\brand\spider_logo.ico"
!define MUI_HEADERIMAGE
!define MUI_HEADERIMAGE_BITMAP "resources\icons\brand\spider_logo.ico"

; Pages
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_WELCOME
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

; Languages
!insertmacro MUI_LANGUAGE "English"

; Section descriptions
!insertmacro MUI_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC01} "Main application files (required)"
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC02} "Create Start Menu shortcut"
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC03} "Create Desktop shortcut"
!insertmacro MUI_DESCRIPTION_END

Section "Main Files" SEC01
  SectionIn RO  ; Required section
  SetOutPath "$INSTDIR"
  File /r "dist\SpiderManager\*"

  ; Create uninstaller
  WriteUninstaller "$INSTDIR\uninstall.exe"

  ; Write registry keys
  WriteRegStr HKLM "Software\SpiderManager" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "Software\SpiderManager" "Version" "${APP_VERSION}"
  WriteRegStr HKLM "Software\SpiderManager" "Publisher" "${APP_PUBLISHER}"

  ; Register file associations
  WriteRegStr HKCR ".spider" "" "SpiderManager.Download"
  WriteRegStr HKCR "SpiderManager.Download" "" "Spider Manager Download"
  WriteRegStr HKCR "SpiderManager.Download\shell\open\command" "" '"$INSTDIR\${APP_EXE}" "%1"'
  WriteRegStr HKCR "SpiderManager.Download\DefaultIcon" "" "$INSTDIR\${APP_EXE},0"

  ; Register browser extension
  WriteRegStr HKLM "Software\SpiderManager\BrowserExtension" "Installed" "1"
SectionEnd

Section "Start Menu Shortcut" SEC02
  CreateDirectory "$SMPROGRAMS\Spider Manager"
  CreateShortCut "$SMPROGRAMS\Spider Manager\Spider Manager.lnk" "$INSTDIR\${APP_EXE}"
  CreateShortCut "$SMPROGRAMS\Spider Manager\Uninstall.lnk" "$INSTDIR\uninstall.exe"
SectionEnd

Section "Desktop Shortcut" SEC03
  CreateShortCut "$DESKTOP\Spider Manager.lnk" "$INSTDIR\${APP_EXE}"
SectionEnd

Section "-Post"
  ; Display finish page information
  WriteRegDWORD HKLM "Software\SpiderManager" "Installed" 1
SectionEnd

Section "Uninstall"
  ; Stop application if running
  FindWindow $0 "SpiderMainWindow"
  ${If} $0 != 0
    MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION \
      "Spider Manager is currently running. Click OK to close it automatically or Cancel to stop uninstallation." \
      IDOK +2
    Abort
    SendMessage $0 ${WM_CLOSE} 0 0
    Sleep 2000
  ${EndIf}

  ; Remove files and directories
  RMDir /r "$INSTDIR"
  RMDir /r "$SMPROGRAMS\Spider Manager"
  Delete "$DESKTOP\Spider Manager.lnk"

  ; Remove registry keys
  DeleteRegKey HKLM "Software\SpiderManager"
  DeleteRegKey HKCR ".spider"
  DeleteRegKey HKCR "SpiderManager.Download"

  ; Clean up user data directory (optional - commented out by default)
  ; RMDir /r "$APPDATA\SpiderManager"
  ; RMDir /r "$LOCALAPPDATA\SpiderManager"
SectionEnd
