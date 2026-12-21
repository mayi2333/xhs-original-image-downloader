@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set APPNAME=小红书原图下载器
set PY=python

echo ============================================
echo  打包 %APPNAME%
echo ============================================

echo.
echo [1/5] 安装依赖 ...
%PY% -m pip install -r requirements.txt
if errorlevel 1 goto :error

echo.
echo [2/5] 清理旧产物 ...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist "%APPNAME%.spec" del /q "%APPNAME%.spec"

echo.
echo [3/5] PyInstaller 打包（onefile）...
rem 说明：
rem   --add-data "ui;ui"   把界面文件打进去（代码里用 sys._MEIPASS 定位）
rem   --add-data "assets;assets" 随包分发图标（webview.start(icon=...) 用）
rem   --icon              exe 自身图标（任务栏 / 资源管理器）
rem   --collect-all webview 收集 pywebview 的 JS/HTML 资源，缺了会白屏
rem   clr / clr_loader / pythonnet 是 Windows 后端（WebView2）必需
rem   排除其它 GUI 框架，避免误打包导致体积膨胀
%PY% -m PyInstaller --noconfirm --clean --onefile --noconsole ^
  --name "%APPNAME%" ^
  --add-data "ui;ui" ^
  --add-data "assets;assets" ^
  --icon "assets\app.ico" ^
  --hidden-import clr ^
  --hidden-import clr_loader ^
  --hidden-import pythonnet ^
  --collect-all webview ^
  --exclude-module tkinter ^
  --exclude-module PyQt5 ^
  --exclude-module PyQt6 ^
  --exclude-module PySide2 ^
  --exclude-module PySide6 ^
  --exclude-module matplotlib ^
  --exclude-module numpy ^
  main.py
if errorlevel 1 goto :error

echo.
echo [4/5] 检查产物 ...
if not exist "dist\%APPNAME%.exe" goto :nofile
for %%F in ("dist\%APPNAME%.exe") do set SIZE=%%~zF
set /a SIZEMB=%SIZE%/1048576
echo   dist\%APPNAME%.exe  %SIZE% 字节 （约 %SIZEMB% MB）

echo.
echo [5/5] 完成。
echo   双击运行：dist\%APPNAME%.exe
echo   首次运行会在 %%APPDATA%%\XhsImageDownloader 下创建登录态目录。
goto :eof

:error
echo.
echo [失败] 打包过程出错，请查看上面的报错信息。
exit /b 1

:nofile
echo [失败] 没找到 dist\%APPNAME%.exe
exit /b 1
