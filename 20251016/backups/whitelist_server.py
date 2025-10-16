#!/usr/bin/env python3
import os
from pathlib import Path
from typing import Any

# Optional dotenv
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from flask import Flask, jsonify, request, redirect, url_for, render_template_string
from whitelist_store import load_whitelist, save_whitelist, add_symbol, remove_symbol
from score_filter import load_config as load_score_config, save_config as save_score_config, DEFAULT_CONFIG as SCORE_DEFAULT

TPL = """
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Whitelist Manager</title>
    <style>
      body { font-family: -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, Helvetica, Arial; margin: 40px; }
      .wrap { max-width: 680px; margin: auto; }
      input[type=text] { padding: 8px; font-size: 16px; width: 240px; }
      button { padding: 8px 12px; font-size: 14px; margin-left: 8px; }
      ul { list-style: none; padding: 0; }
      li { margin: 6px 0; }
      code { background: #f5f5f7; padding: 2px 6px; border-radius: 4px; }
    </style>
  </head>
  <body>
    <div class="wrap">
      <h2>Whitelist Manager</h2>
      <p>Editing file: <code>{{file}}</code></p>
      <form method="post" action="/add">
        <input type="text" name="symbol" placeholder="Ticker (e.g., NVDA)" required />
        <button type="submit">Add</button>
      </form>
      <h3>Current Symbols</h3>
      <ul>
        {% for s in symbols %}
          <li>
            <code>{{s}}</code>
            <form method="post" action="/remove" style="display:inline">
              <input type="hidden" name="symbol" value="{{s}}" />
              <button type="submit">Remove</button>
            </form>
          </li>
        {% endfor %}
      </ul>
    </div>
  </body>
</html>
"""

TPL_FILTERS = """
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Scoring Filters</title>
    <style>
      body { font-family: -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, Helvetica, Arial; margin: 40px; }
      .wrap { max-width: 880px; margin: auto; }
      input[type=number] { width: 100px; padding: 6px; }
      .row { margin: 10px 0; }
      fieldset { border: 1px solid #ddd; padding: 10px 14px; margin-bottom: 16px; }
      legend { padding: 0 6px; color: #444; }
      label { margin-right: 10px; }
      textarea { width: 100%; height: 80px; }
      button { padding: 8px 12px; font-size: 14px; }
      .topnav a { margin-right: 16px; }
      code { background: #f5f5f7; padding: 2px 6px; border-radius: 4px; }
    </style>
  </head>
  <body>
    <div class="wrap">
      <div class="topnav">
        <a href="/">Whitelist</a>
        <a href="/filters">Filters</a>
      </div>
      <h2>Scoring Filters</h2>
      <p>Editing file: <code>{{file}}</code></p>
      <form method="post" action="/filters/save">
        <fieldset>
          <legend>Score & Signal</legend>
          <div class="row">
            <label>Min total score
              <input type="number" name="min_total_score" value="{{cfg.min_total_score}}" />
            </label>
          </div>
          <div class="row">
            <label><input type="checkbox" name="signal_levels" value="strong" {% if 'strong' in cfg.signal_levels %}checked{% endif %}/> Strong</label>
            <label><input type="checkbox" name="signal_levels" value="medium" {% if 'medium' in cfg.signal_levels %}checked{% endif %}/> Medium</label>
            <label><input type="checkbox" name="signal_levels" value="weak" {% if 'weak' in cfg.signal_levels %}checked{% endif %}/> Weak</label>
          </div>
        </fieldset>
        <fieldset>
          <legend>Include ANY of tags</legend>
          <div class="row">
            {% set tags=['sweep','unusual','highly_unusual','opening','block','split'] %}
            {% for t in tags %}
              <label><input type="checkbox" name="include_tags_any" value="{{t}}" {% if t in cfg.include_tags_any %}checked{% endif %}/> {{t}}</label>
            {% endfor %}
          </div>
        </fieldset>
        <fieldset>
          <legend>Exclude ANY of tags</legend>
          <div class="row">
            {% set xtags=['block','split'] %}
            {% for t in xtags %}
              <label><input type="checkbox" name="exclude_tags_any" value="{{t}}" {% if t in cfg.exclude_tags_any %}checked{% endif %}/> {{t}}</label>
            {% endfor %}
          </div>
        </fieldset>
        <fieldset>
          <legend>OI ratio level</legend>
          <div class="row">
            <label><input type="checkbox" name="oi_ratio_levels" value="strong" {% if 'strong' in cfg.oi_ratio_levels %}checked{% endif %}/> Strong</label>
            <label><input type="checkbox" name="oi_ratio_levels" value="medium" {% if 'medium' in cfg.oi_ratio_levels %}checked{% endif %}/> Medium</label>
            <label><input type="checkbox" name="oi_ratio_levels" value="weak" {% if 'weak' in cfg.oi_ratio_levels %}checked{% endif %}/> Weak</label>
          </div>
        </fieldset>
        <fieldset>
          <legend>OI Change (today)</legend>
          <div class="row">
            <label><input type="checkbox" name="use_oi_change_filter" value="1" {% if cfg.use_oi_change_filter %}checked{% endif %}/> Enable</label>
            <label>Min abs <input type="number" name="oi_change_min_abs" value="{{cfg.oi_change_min_abs}}" /></label>
            <label>Min ratio % <input type="number" step="0.1" name="oi_change_min_ratio" value="{{cfg.oi_change_min_ratio}}" /></label>
          </div>
          <div class="row">
            <label><input type="radio" name="oi_change_direction" value="positive" {% if cfg.oi_change_direction=='positive' %}checked{% endif %}/> Positive</label>
            <label><input type="radio" name="oi_change_direction" value="negative" {% if cfg.oi_change_direction=='negative' %}checked{% endif %}/> Negative</label>
            <label><input type="radio" name="oi_change_direction" value="any" {% if cfg.oi_change_direction=='any' %}checked{% endif %}/> Any</label>
            <label style="margin-left:20px"><input type="checkbox" name="oi_change_require_known" value="1" {% if cfg.oi_change_require_known %}checked{% endif %}/> Require known</label>
          </div>
        </fieldset>
        <fieldset>
          <legend>IV Co-move</legend>
          <div class="row">
            <label><input type="checkbox" name="use_iv_co_move" value="1" {% if cfg.use_iv_co_move %}checked{% endif %}/> Enable</label>
            <label><input type="checkbox" name="iv_same_direction_required" value="1" {% if cfg.iv_same_direction_required %}checked{% endif %}/> Same direction required</label>
          </div>
        </fieldset>
        <fieldset>
          <legend>Trend level</legend>
          <div class="row">
            <label><input type="checkbox" name="trend_levels" value="strong" {% if 'strong' in cfg.trend_levels %}checked{% endif %}/> Strong</label>
            <label><input type="checkbox" name="trend_levels" value="medium" {% if 'medium' in cfg.trend_levels %}checked{% endif %}/> Medium</label>
            <label><input type="checkbox" name="trend_levels" value="weak" {% if 'weak' in cfg.trend_levels %}checked{% endif %}/> Weak</label>
            <label><input type="checkbox" name="trend_levels" value="none" {% if 'none' in cfg.trend_levels %}checked{% endif %}/> None</label>
          </div>
        </fieldset>
        <fieldset>
          <legend>Notes contains</legend>
          <div class="row">
            <label>Include (one per line)</label>
            <textarea name="include_notes_contains">{{'\n'.join(cfg.include_notes_contains or [])}}</textarea>
          </div>
          <div class="row">
            <label>Exclude (one per line)</label>
            <textarea name="exclude_notes_contains">{{'\n'.join(cfg.exclude_notes_contains or [])}}</textarea>
          </div>
        </fieldset>
        <div class="row">
          <button type="submit">Save</button>
        </div>
      </form>
    </div>
  </body>
</html>
"""


def create_app() -> Any:
    load_dotenv()
    app = Flask(__name__)
    wl_path = Path(os.getenv('WATCH_WHITELIST_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'whitelist.json'))
    filt_path = Path(os.getenv('SCORE_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters.json'))

    @app.get('/')
    def index():
        syms = sorted(load_whitelist(wl_path))
        return render_template_string(TPL, symbols=syms, file=str(wl_path))

    @app.get('/api/list')
    def api_list():
        return jsonify(sorted(load_whitelist(wl_path)))

    # Filters UI
    @app.get('/filters')
    def filters_page():
        cfg = load_score_config(filt_path)
        return render_template_string(TPL_FILTERS, cfg=cfg, file=str(filt_path))

    @app.post('/filters/save')
    def filters_save_form():
        cfg = load_score_config(filt_path)
        form = request.form
        def lst(name):
            return [x for x in form.getlist(name) if x]
        def lines(name):
            raw = form.get(name, '')
            items = [ln.strip() for ln in (raw or '').splitlines() if ln.strip()]
            return items
        try:
            cfg['min_total_score'] = int(form.get('min_total_score') or cfg.get('min_total_score') or 0)
        except Exception:
            pass
        cfg['signal_levels'] = lst('signal_levels')
        cfg['include_tags_any'] = lst('include_tags_any')
        cfg['exclude_tags_any'] = lst('exclude_tags_any')
        cfg['oi_ratio_levels'] = lst('oi_ratio_levels')
        cfg['trend_levels'] = lst('trend_levels')
        cfg['include_notes_contains'] = lines('include_notes_contains')
        cfg['exclude_notes_contains'] = lines('exclude_notes_contains')
        # OI change & IV
        cfg['use_oi_change_filter'] = bool(form.get('use_oi_change_filter'))
        try:
            cfg['oi_change_min_abs'] = int(form.get('oi_change_min_abs') or 0)
        except Exception:
            cfg['oi_change_min_abs'] = 0
        try:
            cfg['oi_change_min_ratio'] = float(form.get('oi_change_min_ratio') or 0.0)
        except Exception:
            cfg['oi_change_min_ratio'] = 0.0
        cfg['oi_change_direction'] = (form.get('oi_change_direction') or 'positive')
        cfg['oi_change_require_known'] = bool(form.get('oi_change_require_known'))
        cfg['use_iv_co_move'] = bool(form.get('use_iv_co_move'))
        cfg['iv_same_direction_required'] = bool(form.get('iv_same_direction_required'))
        save_score_config(filt_path, cfg)
        return redirect(url_for('filters_page'))

    @app.get('/api/filters')
    def filters_api_get():
        return jsonify(load_score_config(filt_path))

    @app.post('/api/filters')
    def filters_api_post():
        try:
            data = request.get_json(silent=True) or {}
            if not isinstance(data, dict):
                return jsonify({"error": "invalid body"}), 400
            # merge defaults
            cfg = {**SCORE_DEFAULT, **data}
            save_score_config(filt_path, cfg)
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.post('/api/add')
    def api_add():
        data = request.get_json(silent=True) or {}
        sym = (data.get('symbol') or '').strip().upper()
        if not sym:
            return jsonify({"error": "missing symbol"}), 400
        save = add_symbol(wl_path, sym)
        return jsonify(sorted(save))

    @app.post('/api/remove')
    def api_remove():
        data = request.get_json(silent=True) or {}
        sym = (data.get('symbol') or '').strip().upper()
        if not sym:
            return jsonify({"error": "missing symbol"}), 400
        save = remove_symbol(wl_path, sym)
        return jsonify(sorted(save))

    @app.post('/add')
    def form_add():
        sym = (request.form.get('symbol') or '').strip().upper()
        if sym:
            add_symbol(wl_path, sym)
        return redirect(url_for('index'))

    @app.post('/remove')
    def form_remove():
        sym = (request.form.get('symbol') or '').strip().upper()
        if sym:
            remove_symbol(wl_path, sym)
        return redirect(url_for('index'))

    return app


if __name__ == '__main__':
    app = create_app()
    app.run(host='127.0.0.1', port=int(os.getenv('WHITELIST_PORT', '8787')), debug=False)