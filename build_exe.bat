@echo off
chcp 65001 >nul
REM 一键打包 exe：需要先 pip install pyinstaller
cd /d "%~dp0"
pyinstaller --onefile ads_loop_app_fixed.py --name 汽水音乐看视频领奖励 --noconfirm
echo.
echo 打包完成，exe 在 dist\ 目录
pause
