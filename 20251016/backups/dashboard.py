#!/usr/bin/env python3
import os
from typing import Any, Dict
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from pathlib import Path

from db_router import ensure_db


app = FastAPI(title="Flow Realtime Dashboard")


def _conn():
    # For sqlite path (read-only is fine) or PG (ensure_pg)
    db_path = Path(os.getenv('POOL_DB', 'logs/pool.db')).expanduser().resolve()
    return ensure_db(db_path)


@app.get("/health")
def health() -> Dict[str, Any]:
    return {"ok": True}


@app.get("/stats")
def stats() -> JSONResponse:
    conn = _conn()
    # Minimal aggregated stats, try sqlite schema first
    total_flows = 0
    scored_pass = 0
    try:
        cur = None
        try:
            cur = conn.execute("SELECT COUNT(1) FROM flow_entry")
            total_flows = int((cur.fetchone() or [0])[0] or 0)
        except Exception:
            try:
                with conn.cursor() as pgc:
                    pgc.execute("SELECT COUNT(1) FROM flow_entry")
                    total_flows = int((pgc.fetchone() or [0])[0] or 0)
            except Exception:
                pass
        try:
            # sqlite path
            cur = conn.execute("SELECT COUNT(1) FROM flow_scored WHERE passed = 1")
            scored_pass = int((cur.fetchone() or [0])[0] or 0)
        except Exception:
            try:
                with conn.cursor() as pgc:
                    pgc.execute("SELECT COUNT(1) FROM flow_scored WHERE passed = TRUE")
                    scored_pass = int((pgc.fetchone() or [0])[0] or 0)
            except Exception:
                pass
    except Exception:
        pass
    return JSONResponse({"total_flows": total_flows, "scored_pass": scored_pass})


# --- Config APIs ---

CFG_PREF = (Path(__file__).resolve().parents[1] / 'data' / 'score_filters_prefilter.json')
CFG_UW = (Path(__file__).resolve().parents[1] / 'data' / 'uw_filters.json')
CFG_FINAL = (Path(__file__).resolve().parents[1] / 'data' / 'score_filters.json')


def _read_json(p: Path):
    try:
        if p.exists():
            import json
            return json.loads(p.read_text(encoding='utf-8', errors='ignore'))
    except Exception:
        pass
    return {}


def _write_json(p: Path, obj: dict):
    try:
        import json
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
        return True
    except Exception:
        return False


@app.get('/config/all')
def get_all_configs():
    return {
        'prefilter': _read_json(CFG_PREF),
        'uw': _read_json(CFG_UW),
        'final': _read_json(CFG_FINAL),
    }


@app.post('/config/save')
async def save_all_configs(req: Request):
    body = await req.json()
    ok1 = _write_json(CFG_PREF, body.get('prefilter') or {})
    ok2 = _write_json(CFG_UW, body.get('uw') or {})
    ok3 = _write_json(CFG_FINAL, body.get('final') or {})
    return {'ok': bool(ok1 and ok2 and ok3)}


@app.get('/config')
def config_page() -> HTMLResponse:
    # Inline simple HTML (no frontend build), three sections in one page
    html = """
<!doctype html>
<html>
<head>
  <meta charset=\"utf-8\" />
  <title>Filters Config</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif; margin: 24px; }
    h2 { margin-top: 24px; }
    textarea { width: 100%; height: 240px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
    .row { display: grid; grid-template-columns: 1fr; gap: 16px; }
    .actions { margin-top: 16px; }
    button { padding: 8px 12px; }
    .ok { color: #0a0; }
    .err { color: #a00; }
  </style>
</head>
<body>
  <h1>Filters Config</h1>
  <div id=\"msg\"></div>
  <div class=\"row\">
    <div>
      <h2>Prefilter (flow-only)</h2>
      <textarea id=\"prefilter\"></textarea>
    </div>
    <div>
      <h2>UW (daily/intraday)</h2>
      <textarea id=\"uw\"></textarea>
    </div>
    <div>
      <h2>Final filter</h2>
      <textarea id=\"final\"></textarea>
    </div>
  </div>
  <div class=\"actions\">
    <button onclick=\"loadAll()\">Reload</button>
    <button onclick=\"saveAll()\">Save</button>
  </div>

  <script>
    async function loadAll(){
      const r = await fetch('/config/all');
      const j = await r.json();
      document.getElementById('prefilter').value = JSON.stringify(j.prefilter || {}, null, 2);
      document.getElementById('uw').value = JSON.stringify(j.uw || {}, null, 2);
      document.getElementById('final').value = JSON.stringify(j.final || {}, null, 2);
      setMsg('Loaded');
    }
    async function saveAll(){
      try{
        const pre = JSON.parse(document.getElementById('prefilter').value || '{}');
        const uw = JSON.parse(document.getElementById('uw').value || '{}');
        const fin = JSON.parse(document.getElementById('final').value || '{}');
        const r = await fetch('/config/save', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({prefilter:pre, uw:uw, final:fin})});
        const j = await r.json();
        setMsg(j.ok ? 'Saved' : 'Save failed', j.ok);
      }catch(e){ setMsg('Invalid JSON: '+e, false); }
    }
    function setMsg(t, ok){
      const el = document.getElementById('msg');
      el.textContent = t || '';
      el.className = ok===false ? 'err' : 'ok';
    }
    loadAll();
  </script>
</body>
</html>
    """
    return HTMLResponse(html)


def main():
    import uvicorn
    uvicorn.run(app, host=os.getenv('DASH_HOST', '0.0.0.0'), port=int(os.getenv('DASH_PORT', '8000')))


if __name__ == "__main__":
    main()


