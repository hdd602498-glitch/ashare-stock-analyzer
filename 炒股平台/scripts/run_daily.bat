@echo off
chcp 65001 >nul
title 炒股平台 · 每日自动化
cd /d "%~dp0.."

echo.
echo   ============================================
echo     炒股分析平台 - 每日自动化任务
echo   ============================================
echo.
echo   [1/2] 验证待验证预测 + 回填实际结果
python scripts\daily_task.py --verify
if errorlevel 1 goto fail

echo.
echo   [2/2] 重建全市场特征快照
python scripts\daily_task.py --rebuild
if errorlevel 1 goto fail

echo.
echo   [OK] 全部完成
exit /b 0

:fail
echo.
echo   [失败] 请检查上方错误信息
exit /b 1
