"""Serve the real plugin_api router (FastAPI, sync routes on the anyio threadpool, as the Hermes backend does)
plus the desktop harness. usage: serve.py REPO HOME PORT"""
import importlib.util
import sys
import types
from pathlib import Path

repo, home, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
sys.path.insert(0, str(repo))
hc = types.ModuleType('hermes_constants')
hc.get_hermes_home = lambda: home
sys.modules['hermes_constants'] = hc
spec = importlib.util.spec_from_file_location('ts_plugin_api', repo / 'dashboard' / 'plugin_api.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

app = FastAPI()
app.include_router(mod.router, prefix='/api/plugins/tokenscope')
static = Path(__file__).parent / 'static'
app.mount('/h', StaticFiles(directory=static), name='h')


@app.get('/plugin.js')
def plugin_js():
    return FileResponse(repo / 'desktop' / 'plugin.js', media_type='text/javascript', headers={'Cache-Control': 'no-store'})


@app.get('/')
def index():
    return FileResponse(static / 'index.html', headers={'Cache-Control': 'no-store'})


uvicorn.run(app, host='127.0.0.1', port=port, log_level='warning', access_log=False)
