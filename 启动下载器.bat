@echo off
chcp 65001 >nul
title MC 下载器
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  where py >nul 2>nul
  if errorlevel 1 (
    echo.
    echo   没有找到 Python。请先安装 Python 3.8 或更高版本：
    echo   https://www.python.org/downloads/
    echo   安装时记得勾选 "Add Python to PATH"
    echo.
    pause
    exit /b 1
  )
  py -3 -m mcdl
  goto :eof
)
python -m mcdl
if errorlevel 1 pause
