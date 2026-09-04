@echo off
REM 一键打包：生成 assets\icon.ico，安装依赖，PyInstaller 打包为单 EXE
setlocal enabledelayedexpansion
cd /d "%~dp0"

set PY="C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"

echo [1/4] 生成图标 ...
%PY% make_ico.py
if errorlevel 1 goto :err

echo [2/4] 安装依赖 ...
%PY% -m pip install -q -r requirements.txt
if errorlevel 1 goto :err

echo [3/4] 清理旧产物 ...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist 亚马逊翻译.spec del /q 亚马逊翻译.spec

echo [4/4] PyInstaller 打包 ...
%PY% -m PyInstaller ^
  --noconfirm --windowed --onefile ^
  --name "亚马逊翻译" ^
  --icon "assets\icon.ico" ^
  --add-data "assets\icon.png;assets" ^
  --add-data "assets\icon_square.png;assets" ^
  --add-data "assets\icon.ico;assets" ^
  --hidden-import=tkinter ^
  main.py
if errorlevel 1 goto :err

echo.
echo 完成: dist\亚马逊翻译.exe
explorer "dist"
goto :eof

:err
echo.
echo 打包失败，请检查上方日志。
exit /b 1
