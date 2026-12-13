; F14 安装器钩子（tauri.conf.json bundle.windows.nsis.installerHooks）
;
; 安装目录只给普通用户读和执行，不论装在哪个盘。
; NSIS 不会主动设置目录权限，安装目录继承父目录的 ACL：装在 C:\Program Files 时普通用户只读，
; 装到其他盘自建的目录（如 E:\Program Files）时会继承盘根给 Authenticated Users 的 Modify，
; 普通用户或其他程序就能替换 stella.exe / stella-backend.exe（F14 实机验收发现）。
;
; 做法：去掉继承的权限，显式授权，与 C:\Program Files 的默认权限一致：
;   SYSTEM (S-1-5-18)、Administrators (S-1-5-32-544)    完全控制
;   Users (S-1-5-32-545)、ALL APPLICATION PACKAGES (S-1-15-2-1)    读取和执行
; 账户一律用 SID，避免本地化 Windows 上账户名不同。(OI)(CI) 让目录里的文件与子目录继承同样的权限。
; 设置失败时中止安装：不让程序留在权限宽松的目录里运行。
; 只在按所有用户安装（perMachine）时生效；按用户安装的目录本来就属于该用户。

!macro NSIS_HOOK_POSTINSTALL
  !if "${INSTALLMODE}" == "perMachine"
    Push $0
    DetailPrint "正在设置安装目录的访问权限"
    nsExec::ExecToLog '"$SYSDIR\icacls.exe" "$INSTDIR" /inheritance:r /grant:r *S-1-5-18:(OI)(CI)F *S-1-5-32-544:(OI)(CI)F *S-1-5-32-545:(OI)(CI)RX *S-1-15-2-1:(OI)(CI)RX /C /Q'
    Pop $0
    ${If} $0 != 0
      MessageBox MB_ICONSTOP|MB_OK "无法设置安装目录的访问权限（icacls 返回 $0）。为避免程序文件被普通用户修改，安装已中止。"
      Pop $0
      Abort
    ${EndIf}
    Pop $0
  !endif
!macroend

; 卸载时勾选了「同时删除我的数据」：先列出会删掉的内容和位置，再确认一次（F-V2）。
; 选「否」只卸载程序、保留数据。升级（UpdateMode = 1）不弹框，Tauri 升级时也不删数据；
; 静默卸载没有确认页，复选框状态恒为 0，本来就不删，这里也不弹框。
; 默认按钮是「否」：误按回车不会删数据。
!macro NSIS_HOOK_PREUNINSTALL
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
  ${AndIfNot} ${Silent}
    MessageBox MB_ICONEXCLAMATION|MB_YESNO|MB_DEFBUTTON2 "将永久删除 ${PRODUCTNAME} 的全部数据，无法恢复：$\n$\n  · 你创建和导入的角色$\n  · 记忆、联系人和日志$\n  · 供应商配置（包括 API 密钥）$\n  · 数据目录里的备份和界面缓存$\n$\n位置：$\n  %APPDATA%\${BUNDLEID}$\n  %LOCALAPPDATA%\${BUNDLEID}$\n$\n确定删除吗？选「否」只卸载程序，保留数据。" IDYES +2
    StrCpy $DeleteAppDataCheckboxState 0
  ${EndIf}
!macroend
