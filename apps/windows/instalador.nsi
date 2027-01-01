Unicode true
!include MUI2.nsh
!define NOME "Sideral Meteorologia"
!define REG "Software\Microsoft\Windows\CurrentVersion\Uninstall\SideralMeteorologia"
Name "${NOME}"
OutFile "Sideral-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\${NOME}"
RequestExecutionLevel user
SetCompressor /SOLID lzma
VIProductVersion 1.0.0.0
VIAddVersionKey ProductName "${NOME}"
VIAddVersionKey CompanyName "${NOME}"
VIAddVersionKey FileDescription "Instalador da ${NOME}"
VIAddVersionKey FileVersion "1.0.0.0"
VIAddVersionKey LegalCopyright "${NOME}"
!define MUI_ICON sideral.ico
!define MUI_UNICON sideral.ico
!define MUI_FINISHPAGE_RUN "$INSTDIR\Sideral.exe"
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE PortugueseBR
Section
  SetOutPath $INSTDIR
  File Sideral.exe
  WriteUninstaller "$INSTDIR\Desinstalar.exe"
  CreateShortcut "$DESKTOP\${NOME}.lnk" "$INSTDIR\Sideral.exe"
  CreateDirectory "$SMPROGRAMS\${NOME}"
  CreateShortcut "$SMPROGRAMS\${NOME}\${NOME}.lnk" "$INSTDIR\Sideral.exe"
  CreateShortcut "$SMPROGRAMS\${NOME}\Nowcasting.lnk" "$INSTDIR\Sideral.exe" nowcasting
  WriteRegStr HKCU "${REG}" DisplayName "${NOME}"
  WriteRegStr HKCU "${REG}" DisplayIcon "$INSTDIR\Sideral.exe"
  WriteRegStr HKCU "${REG}" DisplayVersion "1.0"
  WriteRegStr HKCU "${REG}" Publisher "${NOME}"
  WriteRegStr HKCU "${REG}" UninstallString '"$INSTDIR\Desinstalar.exe"'
  WriteRegDWORD HKCU "${REG}" NoModify 1
  WriteRegDWORD HKCU "${REG}" NoRepair 1
SectionEnd
Section Uninstall
  Delete "$DESKTOP\${NOME}.lnk"
  Delete "$SMPROGRAMS\${NOME}\${NOME}.lnk"
  Delete "$SMPROGRAMS\${NOME}\Nowcasting.lnk"
  RMDir "$SMPROGRAMS\${NOME}"
  Delete "$INSTDIR\Sideral.exe"
  Delete "$INSTDIR\Desinstalar.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${REG}"
SectionEnd
