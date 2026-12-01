@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

rem ============================================================
rem  志胜策略网站 · Windows 本地维护入口
rem  用法：
rem    maintenance.cmd                  全量巡检（默认）
rem    maintenance.cmd health           只做健康检查
rem    maintenance.cmd health offline   离线健康检查（不联网）
rem    maintenance.cmd backup           生成数据备份
rem    maintenance.cmd cleanup          清理日志/临时文件
rem    maintenance.cmd cleanup dry      只演练不删除
rem    maintenance.cmd deps             依赖与安全更新检查
rem    maintenance.cmd cert             证书到期检查
rem    maintenance.cmd backups          列出备份
rem    maintenance.cmd restore          从最近备份恢复（失败自动回滚）
rem ============================================================

set "TASK=%~1"
set "OPT=%~2"
if "%TASK%"=="" set "TASK=all"

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 未找到 python，请先安装 Python 3.9+ 并加入 PATH。
  goto :end
)

if /i "%TASK%"=="backups" (
  python scripts\maintenance.py --list-backups
  goto :done
)
if /i "%TASK%"=="restore" (
  echo 将从最近一份备份恢复数据，恢复失败会自动回滚。
  python scripts\maintenance.py --restore latest
  goto :done
)

set "ARGS=--task %TASK% --source local"
if /i "%OPT%"=="offline" set "ARGS=%ARGS% --offline"
if /i "%OPT%"=="dry" set "ARGS=%ARGS% --dry-run"

echo 执行: python scripts\maintenance.py %ARGS%
echo ------------------------------------------------------------
python scripts\maintenance.py %ARGS%
set "RC=%ERRORLEVEL%"
echo ------------------------------------------------------------
if "%RC%"=="0" echo [结果] 通过（可能有警告，见上方明细）
if "%RC%"=="1" echo [结果] 存在警告（--strict 模式）
if "%RC%"=="2" echo [结果] 存在失败项，请按提示处理
if "%RC%"=="3" echo [结果] 运行异常
echo 日志目录: logs\  （文件名 maintenance-YYYYMMDD.log）

:done
:end
if /i not "%~3"=="nopause" pause
endlocal
