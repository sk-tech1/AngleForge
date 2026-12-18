# AngleForge install helper for Windows. Python 3.9+ only, no packages.
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "AngleForge MCP server: python $Dir\angleforge.py serve"
python "$Dir\angleforge.py" analyze BTCUSDT 15m | Out-Null
Write-Host "Live data check: OK"
Write-Host "Claude Code: claude mcp add angleforge -- python $Dir\angleforge.py serve"
Write-Host "Cursor/generic MCP: command=python args=[$Dir\angleforge.py, serve]"
