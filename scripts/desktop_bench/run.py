"""Fresh server per run (empty caches), then the Chromium drive. usage: run.py REPO HOME LABEL [revisit_wait_s]
env: TS_BENCH_PY = a Python with fastapi+uvicorn (match the host's pins); TS_CHROME = a Chrome/Chromium executable;
     TS_BENCH_OUT = output dir (default ./out). Results: <out>/desktop_<LABEL>.json"""
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

repo, home, label = sys.argv[1:4]
wait = sys.argv[4] if len(sys.argv) > 4 else '35'
here = Path(__file__).parent
py = os.environ.get('TS_BENCH_PY', sys.executable)
port = '8913'
srv = subprocess.Popen([py, '-X', 'utf8', str(here / 'serve.py'), repo, home, port],
                       stdout=subprocess.DEVNULL, stderr=open(here / f'serve_{label}.log', 'w'))
try:
    for _ in range(120):
        try:
            urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    outdir = Path(os.environ.get('TS_BENCH_OUT', 'out'))
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / f'desktop_{label}.json'
    subprocess.run(['node', str(here / 'drive.mjs'), port, label, str(out), wait], check=True, timeout=1500)
finally:
    srv.terminate()
    srv.wait(10)
