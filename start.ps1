# windows-for-muse auto-start script
# Reads TOKEN from token.txt, starts agent.py via .venv\Scripts\pythonw.exe, redacts TOKEN in agent.log
$ErrorActionPreference = "Stop"

$workDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$tokenFile = Join-Path $workDir "token.txt"
$pythonw = Join-Path $workDir ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $tokenFile)) {
    throw "token.txt not found: $tokenFile"
}
$token = (Get-Content -Path $tokenFile -Raw -Encoding UTF8).Trim()
if ($token.Length -lt 32) {
    throw "token.txt must be at least 32 chars"
}

# Skip if 127.0.0.1:8765 is already listening
$existing = Get-NetTCPConnection -LocalAddress "127.0.0.1" -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    exit 0
}

$env:PC_AGENT_TOKEN = $token
$env:PC_AGENT_HOST = "127.0.0.1"
$env:PC_AGENT_PORT = "8765"
$env:PYTHONIOENCODING = "utf-8"

$pyCode = @'
import os, runpy, sys, threading
from pathlib import Path
work = Path(os.getcwd())
tok = os.environ.get('PC_AGENT_TOKEN', '')
fp = open(work / 'agent.log', 'a', encoding='utf-8', buffering=1)
lk = threading.Lock()
class Redact:
    encoding = 'utf-8'
    def write(self, s):
        if not s: return 0
        if isinstance(s, (bytes, bytearray)):
            s = s.decode('utf-8', 'replace')
        out = s.replace(tok, '[REDACTED]') if tok else s
        with lk:
            fp.write(out); fp.flush()
        return len(s)
    def flush(self):
        with lk: fp.flush()
    def isatty(self): return False
sys.stdout = Redact()
sys.stderr = Redact()
runpy.run_path(str(work / 'agent.py'), run_name='__main__')
'@
$b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($pyCode))
$argStr = "-u -c `"import base64;exec(base64.b64decode('$b64').decode('utf-8'))`""

Set-Location $workDir
$p = Start-Process -FilePath $pythonw -ArgumentList $argStr -WorkingDirectory $workDir -WindowStyle Hidden -PassThru -Wait
exit $p.ExitCode
