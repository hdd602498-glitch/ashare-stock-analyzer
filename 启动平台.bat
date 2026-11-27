@echo off
chcp 65001 >nul
title 炒股分析平台
REM 用脚本自身所在目录定位，仓库放到任何路径都能跑
cd /d "%~dp0"

echo.
echo   ============================================
echo     炒股分析平台 - 涨跌预测 / 趋势分析 / 选股
echo   ============================================
echo.

REM ── 清理同端口的旧进程（Windows 上会堆积，导致请求落到旧代码）──
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8770.*LISTENING"') do (
  echo   清理占用 8770 的旧进程 PID %%p
  taskkill /F /PID %%p >nul 2>&1
)
timeout /t 2 /nobreak >nul

REM ── 后台启动服务 ──
echo   正在启动服务...
start "炒股平台服务" /min python scripts\server.py --port 8770
timeout /t 4 /nobreak >nul

REM ── 健康检查：确认服务真的在监听 ──
netstat -ano | findstr ":8770.*LISTENING" >nul
if errorlevel 1 (
  echo.
  echo   [失败] 服务未启动，请手动运行：
  echo          python scripts\server.py
  echo   并查看报错信息。
  pause
  exit /b 1
)

echo   服务已就绪
echo.
echo   访问地址: http://127.0.0.1:8770
echo   （请从这个地址打开，不要直接双击 web\index.html）
echo.
echo   关闭本窗口即停止服务
echo.

start "" http://127.0.0.1:8770
echo   浏览器已打开
echo.
echo   如需停止服务，按 Ctrl+C 或直接关闭此窗口。
echo.

REM 保持窗口存活，便于查看日志
python -c "import time; time.sleep(999999)" 2>nul
pause
