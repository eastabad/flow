#!/usr/bin/env python3
import os
import asyncio
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional, Set, Dict

import arrow
import json
import re

# pyppeteer for headless browser automation
from pyppeteer import launch
from pyppeteer.errors import NetworkError

LOG_DIR = Path(os.getenv("LOG_DIR", "logs")).expanduser().resolve()
LOG_DIR.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    print(f"[{arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss.SSS[Z]')}] {msg}")


@dataclass
class OptionEntry:
    symbol: str
    time: str
    expiration: str
    strike: float
    side: str  # SIDE 列（例如 Ask/Above/Below/Mid）
    spot: float
    order_type: str  # TYPE 列（Sweep/Block/Split ...）
    premium: int  # PREM 列
    algo_score: float = float("nan")
    contracts: int = 0  # SIZE 列
    fill_price: float = float("nan")  # PRICE 列
    volume: int = 0  # VOL 列
    open_interest: int = 0  # OI 列
    cp: str = ""  # C/P 列（C 或 P）
    bs: str = ""  # B/S 列（BUY/SELL）
    conditions: str = ""  # CONDS 列（如 AUTO/UNUSUAL 等）


class CheddarFlowScraper:
    def __init__(self, email: str, password: str, headless: bool = True, allowed_symbols: Optional[Set[str]] = None, user_data_dir: Optional[str] = None):
        self.email = email
        self.password = password
        self.headless = headless
        self.browser = None
        self.page = None
        self._client = None
        self._net_json_buffers: List[str] = []
        self._user_data_dir = user_data_dir or os.getenv('CHEDDAR_USER_DATA_DIR') or None
        try:
            import os as _os
            self._zoom = float(_os.getenv('CHEDDAR_ZOOM', _os.getenv('BROWSER_ZOOM', '1.0')))
        except Exception:
            self._zoom = 1.0
        # default realtime URL (can be overridden by env or parameter)
        self.realtime_url_default = "https://dash.cheddarflow.com/options-order-flow?professional_subscription="

    async def _ensure_browser(self):
        if self.browser is None:
            log("Launching browser for CheddarFlow ...")
            exec_candidates = [
                os.getenv("CHROME_EXECUTABLE"),
                os.getenv("PUPPETEER_EXECUTABLE_PATH"),
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ]
            exec_path = next((p for p in exec_candidates if p and os.path.exists(p)), None)
            use_system = (os.getenv("USE_SYSTEM_CHROME", "0").strip() == "1")
            launch_kwargs = {
                "headless": True if (os.getenv("HEADLESS", "1").strip() == "1") else self.headless,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--headless=new",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-crash-reporter",
                    "--no-error-dialogs",
                ],
            }
            if exec_path and use_system:
                launch_kwargs["executablePath"] = exec_path
                log(f"Using system Chrome: {exec_path}")
            else:
                log("Using bundled Chromium from pyppeteer (system Chrome disabled or not found)")
            # Use separate Chrome user data dir when provided to avoid UI state interference
            if self._user_data_dir:
                try:
                    Path(self._user_data_dir).mkdir(parents=True, exist_ok=True)
                    launch_kwargs["userDataDir"] = str(self._user_data_dir)
                except Exception:
                    pass
            # Robust launch: try with system Chrome if set; on failure, retry with bundled Chromium
            try:
                self.browser = await launch(**launch_kwargs)
            except Exception as e:
                try:
                    log(f"Chrome launch failed: {e}; retrying with bundled Chromium")
                except Exception:
                    pass
                try:
                    if "executablePath" in launch_kwargs:
                        launch_kwargs.pop("executablePath", None)
                    self.browser = await launch(**launch_kwargs)
                except Exception:
                    # Final attempt: force headless and minimal args
                    try:
                        launch_kwargs["headless"] = True
                        launch_kwargs["args"] = ["--no-sandbox","--disable-setuid-sandbox","--disable-dev-shm-usage"]
                        self.browser = await launch(**launch_kwargs)
                    except Exception:
                        raise
            self.page = await self.browser.newPage()
            self._client = self.page._client
            # Stealth: reduce automation fingerprints
            try:
                await self.page.evaluateOnNewDocument("""
                    () => {
                        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                        window.chrome = { runtime: {} };
                        Object.defineProperty(navigator, 'languages', { get: () => ['en-US','en'] });
                        Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3,4,5] });
                    }
                """)
            except Exception:
                pass
            await self.page.setUserAgent(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
            await self.page.setViewport({"width": 1920, "height": 1080})
            # Optional page zoom for better modal fit
            try:
                await self._maybe_set_zoom()
            except Exception:
                pass

    async def _enable_network_tap(self):
        try:
            await self._client.send('Network.enable')

            async def on_response(params):
                try:
                    req_id = params.get('requestId')
                    # 不再依赖 mime，一律尝试读取 body 并在后续解析阶段判断是否为 JSON
                    resp = params.get('response', {})
                    body = await self._client.send('Network.getResponseBody', {'requestId': req_id})
                    txt = body.get('body') or ''
                    if body.get('base64Encoded'):
                        try:
                            import base64 as _b64, gzip, zlib
                            raw = _b64.b64decode(txt)
                            # 尝试按 UTF-8 文本
                            try:
                                txt = raw.decode('utf-8')
                            except Exception:
                                # 尝试 gzip 解压
                                try:
                                    txt = gzip.decompress(raw).decode('utf-8', errors='ignore')
                                except Exception:
                                    # 尝试 zlib/deflate
                                    try:
                                        txt = zlib.decompress(raw, -zlib.MAX_WBITS).decode('utf-8', errors='ignore')
                                    except Exception:
                                        # 最后：按 ISO-8859-1 解码
                                        try:
                                            txt = raw.decode('latin-1', errors='ignore')
                                        except Exception:
                                            pass
                        except Exception:
                            # 保底: 存原始base64文本
                            pass
                    if txt:
                        self._net_json_buffers.append(txt[:400000])
                        if len(self._net_json_buffers) > 100:
                            self._net_json_buffers.pop(0)
                except Exception:
                    pass

            def on_ws(params):
                try:
                    payload = params.get('response', {}).get('payloadData')
                    if not payload:
                        return
                    p = payload.strip()
                    if p.startswith('{') or p.startswith('['):
                        self._net_json_buffers.append(p[:400000])
                        if len(self._net_json_buffers) > 100:
                            self._net_json_buffers.pop(0)
                        # also persist the last JSON-like WS frame for debugging autodiscovery
                        try:
                            (LOG_DIR / 'last-ws-frame.json').write_text(p[:400000], encoding='utf-8')
                        except Exception:
                            pass
                except Exception:
                    pass

            def on_req(params):
                try:
                    req = params.get('request', {})
                    url = (req.get('url') or '').split('?')[0]
                    post_data = req.get('postData')
                    if url:
                        # keep a small list of last URLs for debugging
                        self._net_json_buffers.append(json.dumps({"_req": url})[:2000])
                        if len(self._net_json_buffers) > 100:
                            self._net_json_buffers.pop(0)
                    # capture GraphQL/JSON request body for details auto-discovery
                    try:
                        if post_data and ((url and ('graphql' in url.lower())) or ('operationName' in post_data or 'query' in post_data)):
                            out = {"url": url, "body": post_data}
                            p = LOG_DIR / 'last-graphql-request.json'
                            try:
                                p.write_text(json.dumps(out, ensure_ascii=False)[:200000], encoding='utf-8')
                            except Exception:
                                pass
                            # append to rolling captures for analysis
                            try:
                                import arrow as _ar
                                line = json.dumps({"ts": _ar.utcnow().format('YYYY-MM-DDTHH:mm:ss.SSS[Z]'), **out}, ensure_ascii=False)
                                with (LOG_DIR / 'graphql-captures.jsonl').open('a', encoding='utf-8') as fp:
                                    fp.write(line + "\n")
                            except Exception:
                                pass
                    except Exception:
                        pass
                except Exception:
                    pass

            self._client.on('Network.responseReceived', lambda p: asyncio.ensure_future(on_response(p)))
            self._client.on('Network.webSocketFrameReceived', on_ws)
            self._client.on('Network.requestWillBeSent', on_req)
        except Exception as e:
            log(f"Network tap setup failed (CheddarFlow): {e}")

    async def login(self) -> None:
        await self._ensure_browser()
        await self._enable_network_tap()

        # 首先进入统一登录域，再进入控制台
        log("Goto CheddarFlow login page ...")
        try:
            await self.page.goto("https://auth.cheddarflow.com/u/login", {"waitUntil": "domcontentloaded", "timeout": 60000})
        except Exception:
            # 回退到 dash 的登录入口
            try:
                await self.page.goto("https://dash.cheddarflow.com/login", {"waitUntil": "domcontentloaded", "timeout": 60000})
            except Exception:
                pass

        # 若仍在登录页，填写表单
        try:
            # 小延时确保脚本与UI同步
            try:
                await self.page.waitForTimeout(500)
            except Exception:
                pass
            def _js_click_login_button():
                return (
                    "() => {\n"
                    " const texts=['continue','log in','login','sign in','sign-in'];\n"
                    " const btns=[...document.querySelectorAll('button, input[type=submit]')];\n"
                    " for(const b of btns){ const t=(b.innerText||b.value||'').trim().toLowerCase();\n"
                    "  if(texts.some(x=>t.includes(x))){ b.click(); return true; } }\n"
                    " const form=document.querySelector('form'); if(form){ form.submit&&form.submit(); }\n"
                    " return false; }"
                )
            email_sels = [
                "#username",
                "input[name='username']",
                "input[autocomplete='email']",
                "input[name='email']",
                "input[type='email']",
                "input[autocomplete='username']",
                "input[placeholder*='email' i]",
            ]
            pass_sels = [
                "#password",
                "input[name='password']",
                "input[type='password']",
                "input[autocomplete='current-password']",
                "input[placeholder*='password' i]",
            ]
            # 只有当页面包含 email/password 字段时才填写
            filled = False
            for sel in email_sels:
                try:
                    await self.page.waitForSelector(sel, {"timeout": 8000})
                    await self.page.evaluate("s=>{const el=document.querySelector(s); if(el){el.focus(); el.value='';}}", sel)
                    await self.page.type(sel, self.email)
                    filled = True
                    break
                except Exception:
                    continue
            if filled:
                for sel in pass_sels:
                    try:
                        await self.page.waitForSelector(sel, {"timeout": 8000})
                        await self.page.type(sel, self.password)
                        break
                    except Exception:
                        continue
                # 点击登录
                try:
                    await self.page.evaluate(_js_click_login_button())
                except Exception:
                    pass
                # 回车作为后备
                try:
                    await self.page.keyboard.press('Enter')
                except Exception:
                    pass
                # 等待跳转或错误提示
                try:
                    await self.page.waitForNavigation({"waitUntil": "networkidle2", "timeout": 60000})
                except Exception:
                    pass
                # 如果有错误提示，保存截图
                try:
                    err = await self.page.J(".chakra-form__error-message, [role='alert']")
                    if err:
                        shot = LOG_DIR / 'cheddar-login-error.png'
                        await self.page.screenshot({"path": str(shot)})
                        log(f"Saved login error screenshot -> {shot}")
                except Exception:
                    pass
        except Exception:
            pass

        # 进入主页面并等待搜索框可用
        try:
            await self.page.goto("https://dash.cheddarflow.com/options-order-flow", {"waitUntil": "domcontentloaded", "timeout": 60000})
        except Exception:
            pass
        # 等待搜索框就绪，更长超时
        try:
            await self.page.waitForFunction(
                "() => !!document.querySelector(\"input[placeholder*='search' i]\") || !!document.querySelector(\"input[placeholder*='symbol' i]\")",
                {"timeout": 45000}
            )
        except Exception:
            # 保存页面以便排查
            try:
                p = LOG_DIR / 'cheddar-after-login.html'
                html = await self.page.content()
                p.write_text(html[:1500000], encoding='utf-8')
                log(f"Saved post-login HTML -> {p}")
            except Exception:
                pass

        # 若仍在登录页，允许人工在可见窗口手动登录（最多等120秒）
        try:
            import time as _time
            start = _time.time()
            while True:
                url = self.page.url
                if 'dash.cheddarflow.com' in url and '/options-order-flow' in url:
                    break
                # 尝试点击常见“Continue/Login”按钮，帮助触发登录
                try:
                    await self.page.evaluate("""
                        () => {
                          const texts=['continue','log in','login','sign in','sign-in'];
                          const btns=[...document.querySelectorAll('button, input[type=submit]')];
                          for(const b of btns){ const t=(b.innerText||b.value||'').trim().toLowerCase(); if(texts.some(x=>t.includes(x))){ b.click(); return; }}
                        }
                    """)
                except Exception:
                    pass
                if _time.time() - start > 120:
                    break
                try:
                    await self.page.waitForTimeout(1000)
                except Exception:
                    break
        except Exception:
            pass

        log(f"CheddarFlow login completed. URL: {self.page.url}")

    def _post_json(self, url: str, payload: dict, token: Optional[str] = None, headers: Optional[dict] = None, timeout: float = 10.0) -> None:
        from urllib import request as urlrequest
        from urllib.error import URLError, HTTPError
        import math as _math
        def _clean(o):
            try:
                if isinstance(o, dict):
                    return {k: _clean(v) for k, v in o.items()}
                if isinstance(o, list):
                    return [_clean(v) for v in o]
                if isinstance(o, float):
                    if _math.isnan(o) or _math.isinf(o):
                        return None
                    return o
                return o
            except Exception:
                return o
        try:
            safe_payload = _clean(payload)
            data = json.dumps(safe_payload, ensure_ascii=False).encode('utf-8')
            default_headers = {"Content-Type": "application/json", "User-Agent": "curl/8.0.1"}
            req = urlrequest.Request(url, data=data, headers={**default_headers, **({} if headers is None else headers)})
            if token:
                req.add_header("X-Webhook-Token", token)
            # verbose pre-send log (URL trimmed to avoid leaking secrets)
            try:
                log(f"Webhook POST send -> {url[:80]}... bytes={len(data)}")
            except Exception:
                pass
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
                _ = resp.read()
                try:
                    code_i = int(code or 0)
                except Exception:
                    code_i = 0
                try:
                    if 200 <= code_i < 300:
                        log(f"Webhook POST OK {code} -> {url}")
                    else:
                        log(f"Webhook POST non-2xx {code} -> {url}")
                except Exception:
                    pass
        except HTTPError as e:
            try:
                code = getattr(e, 'code', None)
                body = ''
                try:
                    body = e.read().decode('utf-8', errors='ignore')[:300]
                except Exception:
                    body = ''
                log(f"Webhook POST failed: HTTPError code={code} body={body}")
            except Exception:
                pass
        except URLError as e:
            try:
                log(f"Webhook POST failed: URLError {e}")
            except Exception:
                pass
        except Exception as e:
            try:
                log(f"Webhook POST exception: {e}")
            except Exception:
                pass

    def _fmt_money(self, v: Optional[__import__('typing').Union[float, int]]) -> str:
        try:
            if v is None:
                return ""
            # round to integer dollars for embeds
            return f"${int(round(float(v))):,}"
        except Exception:
            try:
                return f"${int(v):,}"
            except Exception:
                return str(v)

    def _fmt_strike_cp(self, strike: Optional[float], cp: Optional[str]) -> str:
        s = ""
        try:
            if strike is None:
                s = ""
            else:
                sf = float(strike)
                s = str(int(sf)) if abs(sf - int(sf)) < 1e-6 else ("{:.2f}".format(sf))
        except Exception:
            s = str(strike or "")
        c = (cp or "").strip().upper()
        return f"{s}{c}" if s or c else ""

    def _build_discord_embed(self, scr: dict, flow: dict) -> dict:
        try:
            symbol = str(flow.get('symbol') or '').upper()
            expiration = str(flow.get('expiration') or '')
            title = f"{symbol} {expiration} {self._fmt_strike_cp(flow.get('strike'), flow.get('cp'))}".strip()
            # color by filter.signal_level if present
            color_map = { 'strong': 3066993, 'medium': 15844367, 'weak': 9807270 }
            level_key = str(((scr.get('filter') or {}).get('signal_level') or '')).lower()
            color = color_map.get(level_key, 9807270)
            # fields
            total_score = scr.get('total_score')
            premium = flow.get('premium')
            signal_level = scr.get('signal_level') or (scr.get('filter') or {}).get('signal_level')
            order_type = flow.get('order_type')
            conditions = (flow.get('conditions') or '').replace('\n', ' · ')
            # remarks: trend_days, analysis_notes, and OI series (top-level if available, fallback metrics)
            td = scr.get('trend_days')
            notes = scr.get('analysis_notes') or []
            oi_dates = scr.get('oi_dates') or ((scr.get('metrics') or {}).get('oi_dates') if isinstance(scr.get('metrics'), dict) else None) or []
            oi_deltas = scr.get('oi_delta_series') or ((scr.get('metrics') or {}).get('oi_delta_series') if isinstance(scr.get('metrics'), dict) else None) or []
            # Limit list length to keep embeds compact
            def take(arr, n=3):
                try:
                    return list(arr)[:n]
                except Exception:
                    return []
            oi_dates_s = take(oi_dates, 3)
            oi_deltas_s = take(oi_deltas, 3)
            def trim(text: str, limit=1000) -> str:
                try:
                    return (text if len(text) <= limit else (text[:limit-3] + '...'))
                except Exception:
                    return text
            missing_details = not (oi_dates_s and oi_deltas_s)
            remarks_lines = []
            if missing_details:
                remarks_lines.append("details=missing")
            if td is not None:
                remarks_lines.append(f"trend_days: {td}")
            if notes:
                try:
                    for n in notes:
                        if n:
                            remarks_lines.append(f"• {n}")
                except Exception:
                    pass
            # OI lists are moved to a dedicated field 'OI+-' below; do not duplicate in remarks
            remarks_val = trim("\n".join(remarks_lines)) or "-"
            # footer (fixed as requested)
            footer_text = "TD AIassistant option"
            # build OI+/- field value
            oi_field_val = "-"
            try:
                if oi_dates_s and oi_deltas_s:
                    def short(d):
                        try:
                            parts = str(d).split('/')
                            return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else str(d)
                        except Exception:
                            return str(d)
                    pairs = []
                    for d, v in zip(oi_dates_s, oi_deltas_s):
                        sign = "+" if isinstance(v, (int,float)) and v >= 0 else ""
                        pairs.append(f"{short(d)}:{sign}{v}")
                    # newline-separated for better readability
                    oi_field_val = "\n".join(pairs)
            except Exception:
                pass
            # Build fields list; place OI+- below remarks if available
            fields_list = [
                {"name": "Score", "value": str(total_score), "inline": True},
                {"name": "Premium", "value": self._fmt_money(premium), "inline": True},
                {"name": "Signal", "value": str(signal_level), "inline": True},
                {"name": "Type", "value": str(order_type), "inline": True},
                {"name": "Conditions", "value": conditions or "-", "inline": True},
                {"name": "备注", "value": remarks_val, "inline": False}
            ]
            # Always show OI+- field below remarks (use '-' when no data)
            fields_list.append({"name": "OI+-", "value": oi_field_val or "-", "inline": False})
            embed = {
                "title": f"[CheddarFlow] {title}",
                "color": color,
                "fields": fields_list,
                "footer": {"text": footer_text},
            }
            # Remove None values (Discord may reject nulls)
            if embed.get('footer') is None:
                embed.pop('footer', None)
            return {"embeds": [embed]}
        except Exception as e:
            try:
                log(f"build_discord_embed failed: {e}")
            except Exception:
                pass
            # Fallback to plain text
            return {"content": f"{flow.get('symbol')} {flow.get('expiration')} {self._fmt_strike_cp(flow.get('strike'), flow.get('cp'))} | score={scr.get('total_score')} prem={self._fmt_money(flow.get('premium'))}"}

    async def _gql_post(self, url: str, operation: Optional[str], query: str, variables: dict) -> Optional[dict]:
        try:
            js = """
            async (u, op, q, v) => {
              const body = JSON.stringify({ operationName: op || null, query: q, variables: v || {} });
              const res = await fetch(u, { method: 'POST', headers: { 'content-type': 'application/json' }, credentials: 'include', body });
              if (!res.ok) {
                const t = await res.text().catch(()=> '');
                throw new Error(`gql non-2xx ${res.status}: ${t.slice(0,200)}`);
              }
              return await res.json();
            }
            """
            out = await self.page.evaluate(js, url, (operation or None), query, variables)
            return out if isinstance(out, dict) else None
        except Exception as e:
            try:
                log(f"gql_post failed: {e}")
            except Exception:
                pass
            return None

    def _norm_details_from_gql(self, data: Optional[dict], side_dist: Optional[dict] = None) -> Optional[dict]:
        """Normalize GraphQL response into the UI-like details schema expected by scoring:
        { header, history_table: [{date, volume, oi, oi_delta, close, iv}], trade: {ask/bid/above/below/mid {amount, percent}} }
        Accepts data from GetOptionsContractDetails and optional OptionsSidePremiumRatioDistribs.
        """
        try:
            if not isinstance(data, dict):
                return None
            root = data.get('data') or data
            # history from optionsContractActivity.edges
            hist_edges = (((root.get('optionsContractActivity') or {}).get('edges')) if isinstance(root, dict) else None) or []
            history_table = []
            for e in hist_edges:
                node = (e or {}).get('node') or {}
                if not isinstance(node, dict):
                    continue
                try:
                    iso = str(((node.get('interval') or {}).get('value')) or '')
                    # format as MM/DD/YY
                    from datetime import datetime
                    d = ''
                    if iso:
                        try:
                            dt = datetime.fromisoformat(iso.replace('Z','+00:00'))
                            d = dt.strftime('%m/%d/%y')
                        except Exception:
                            d = iso
                    row = {
                        'date': d,
                        'volume': str(node.get('volume') or ''),
                        'oi': str(node.get('openInt') or ''),
                        'oi_delta': '',  # fill later
                        'close': str(((node.get('close') or {}).get('delimited')) or ((node.get('close') or {}).get('value') or '')),
                        'iv': str(node.get('ivol') or ''),
                    }
                    history_table.append(row)
                except Exception:
                    continue
            # compute oi_delta
            try:
                prev = None
                for i, r in enumerate(history_table):
                    try:
                        oi = int(str(r.get('oi') or '0').replace(',',''))
                    except Exception:
                        oi = 0
                    if i == 0:
                        r['oi_delta'] = str(oi) if False else str(oi - oi)  # 0 for today if unknown prev
                    else:
                        try:
                            p = int(str(prev or '0').replace(',',''))
                        except Exception:
                            p = 0
                        r['oi_delta'] = f"{oi - p:+d}"
                    prev = r.get('oi')
            except Exception:
                pass
            # trade distribution from side_dist (OptionsSidePremiumRatioDistribs)
            trade = {}
            if isinstance(side_dist, dict):
                sd = (side_dist.get('data') or side_dist)
                arr = (sd.get('optionsSidePremiumRatioDistribs') or [])
                total = 0
                mapped = {}
                for it in arr or []:
                    side = str(it.get('side') or '').lower()
                    prem = (it.get('premium') or {}).get('value')
                    try:
                        val = int(prem or 0)
                    except Exception:
                        val = 0
                    mapped[side] = mapped.get(side, 0) + val
                    total += val
                def pct(v):
                    try:
                        return f"{(100.0*float(v)/float(total)):.0f}%" if total>0 else "0%"
                    except Exception:
                        return "0%"
                # map to ask/bid/above/below/mid keys
                trade = {
                    'ask': {'amount': f"${mapped.get('ask',0):,}", 'percent': pct(mapped.get('ask',0))},
                    'bid': {'amount': f"${mapped.get('bid',0):,}", 'percent': pct(mapped.get('bid',0))},
                    'above': {'amount': f"${mapped.get('above',0):,}", 'percent': pct(mapped.get('above',0))},
                    'below': {'amount': f"${mapped.get('below',0):,}", 'percent': pct(mapped.get('below',0))},
                    'mid': {'amount': f"${mapped.get('mid',0):,}", 'percent': pct(mapped.get('mid',0))},
                }
            else:
                # fallback from optionsTrade
                ot = (root.get('optionsTrade') or {}) if isinstance(root, dict) else {}
                if isinstance(ot, dict):
                    def box(name):
                        v = (ot.get(name) or {}).get('delimited')
                        return {'amount': str(v or '$0'), 'percent': ''}
                    trade = {
                        'ask': box('ask'), 'bid': box('bid'), 'above': box('above'), 'below': box('below'), 'mid': box('mid')
                    }
            # header
            header = ''
            try:
                sym = str(((root.get('optionsTrade') or {}).get('symbol') or '')).upper()
            except Exception:
                sym = ''
            # build normalized details
            details = {
                'header': header,
                'history_table': history_table,
                'trade': trade,
            }
            return details
        except Exception:
            return None

    async def fetch_details_via_api(self, symbol: str, strike: float, cp: str, expiration: str) -> Optional[dict]:
        """Try to fetch details via in-page fetch using the current logged-in session.
        Supports GraphQL when env provides CHEDDAR_GQL_URL and CHEDDAR_GQL_QUERY.
        Returns parsed JSON dict on success, or None on failure.
        """
        try:
            gql_url = os.getenv('CHEDDAR_GQL_URL', '').strip()
            gql_query = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
            gql_operation = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
            if not (gql_url and gql_query):
                return None
            try:
                s_int = int(round(float(strike)))
            except Exception:
                s_int = None
            vars_obj = {
                'symbol': str(symbol or '').upper(),
                'strike': s_int if s_int is not None else strike,
                'cp': str(cp or '').upper(),
                'expiration': str(expiration or ''),
            }
            # allow override from CHEDDAR_GQL_VARS_JSON
            try:
                base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
                if base:
                    import json as _json
                    j = _json.loads(base)
                    if isinstance(j, dict):
                        for k, v in vars_obj.items():
                            j.setdefault(k, v)
                        vars_obj = j
            except Exception:
                pass
            try:
                log(f"Details API fetch via GraphQL -> {gql_url} op={gql_operation} vars={list(vars_obj.keys())}")
            except Exception:
                pass
            out = await self._gql_post(gql_url, gql_operation, gql_query, vars_obj)
            if isinstance(out, dict):
                return out
            return None
        except Exception as e:
            try:
                log(f"Details API fetch failed: {e}")
            except Exception:
                pass
            return None

    async def fetch_details_via_api_auto(self, flow: dict) -> Optional[dict]:
        """API-first details using auto id resolution (contractId/tradeId) and CHEDDAR_GQL_QUERY.
        Expects CHEDDAR_GQL_URL + CHEDDAR_GQL_QUERY (+ optional CHEDDAR_GQL_OPERATION).
        Also supports optional side distribution query via CHEDDAR_GQL_SIDE_QUERY/CHEDDAR_GQL_SIDE_OPERATION
        and merges it into a normalized details dict.
        Implements 2–3 short backoff retries to improve robustness under burst.
        """
        try:
            url = os.getenv('CHEDDAR_GQL_URL', '').strip()
            dq = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
            dop = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
            if not (url and dq):
                return None
            # resolve IDs
            try:
                auto = (os.getenv('CHEDDAR_AUTO_ID_RESOLVE','1').strip() == '1')
            except Exception:
                auto = True
            cid = None
            tid = None
            if auto:
                try:
                    cid = await self.resolve_contract_id(str(flow.get('symbol') or ''), float(flow.get('strike') or 0), str(flow.get('cp') or ''), str(flow.get('expiration') or ''))
                except Exception:
                    cid = None
            if cid is not None:
                try:
                    tid = await self.resolve_trade_id(cid, flow)
                except Exception:
                    tid = None
            # Try also from recent WS feed as a best-effort fast path
            if (cid is None) or (tid is None):
                try:
                    feed_cid, feed_tid = self._resolve_contract_and_trade_from_feed(flow)
                    if cid is None and feed_cid is not None:
                        cid = feed_cid
                    if tid is None and feed_tid is not None:
                        tid = feed_tid
                except Exception:
                    pass
            if (cid is None) or (tid is None):
                return None
            vars_obj2 = {}
            try:
                import json as _json
                base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
                if base:
                    j = _json.loads(base)
                    if isinstance(j, dict):
                        vars_obj2.update(j)
            except Exception:
                pass
            if cid is not None:
                vars_obj2.setdefault('contractId', int(cid))
                filt = vars_obj2.get('filterBy') or {}
                filt['contractId'] = int(cid)
                try:
                    import arrow as _ar
                    nowd = _ar.utcnow().to('US/Eastern').format('YYYY-MM-DD') if hasattr(_ar, 'utcnow') else _ar.now().format('YYYY-MM-DD')
                except Exception:
                    nowd = None
                if nowd:
                    filt.setdefault('date', {'gte': nowd, 'lte': nowd})
                vars_obj2['filterBy'] = filt
            if tid is not None:
                vars_obj2.setdefault('tradeId', tid)
            # Primary details query with short backoff retries
            details_main = None
            for i in range(3):
                out_main = await self._gql_post(url, dop, dq, vars_obj2)
                if isinstance(out_main, dict) and out_main:
                    details_main = out_main
                    break
                try:
                    await asyncio.sleep(0.2 * (i + 1))
                except Exception:
                    pass
            # Optional side distribution query
            out_side = None
            try:
                dop_side = os.getenv('CHEDDAR_GQL_SIDE_OPERATION', '').strip() or None
                dq_side = os.getenv('CHEDDAR_GQL_SIDE_QUERY', '').strip()
                if dq_side and cid is not None and nowd:
                    side_vars = {'filterBy': {'contractId': int(cid), 'date': {'eq': nowd}}}
                    out_side = await self._gql_post(url, dop_side, dq_side, side_vars)
            except Exception:
                out_side = None
            # Normalize if possible
            if isinstance(details_main, dict):
                details_norm = self._norm_details_from_gql(details_main, out_side if isinstance(out_side, dict) else None)
                if details_norm:
                    return details_norm
                return details_main
            return None
        except Exception:
            return None

    @staticmethod
    def _to_float(s: str) -> float:
        try:
            s2 = (s or '').replace(',', '').replace('$', '').strip()
            if s2 == '':
                return float('nan')
            return float(s2)
        except Exception:
            return float('nan')

    @staticmethod
    def _parse_premium(p: str) -> int:
        try:
            s = (p or '').replace(',', '').replace('$', '').strip()
            m = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*([MKmk]?)', s)
            if not m:
                return 0
            val = float(m.group(1))
            suf = (m.group(2) or '').upper()
            if suf == 'M':
                val *= 1_000_000
            elif suf == 'K':
                val *= 1_000
            return int(val)
        except Exception:
            return 0

    def _parse_options_from_json_buffers(self) -> List[OptionEntry]:
        options: List[OptionEntry] = []
        # Iterate latest buffers to oldest (limit)
        for buf in list(self._net_json_buffers)[-30:]:
            data = None
            try:
                data = json.loads(buf)
            except Exception:
                continue

            # 0) Handle CheddarFlow WS: payload.data.optionsFeedEvents.eventData.lastProcessedItems (JSON string)
            try:
                root = data
                if isinstance(root, dict) and 'payload' in root and isinstance(root.get('payload'), dict):
                    root = root['payload']
                if isinstance(root, dict) and 'data' in root and isinstance(root.get('data'), dict):
                    root = root['data']
                ofe = root.get('optionsFeedEvents') if isinstance(root, dict) else None
                if isinstance(ofe, dict):
                    ev = ofe.get('eventData') or {}
                    lpi = ev.get('lastProcessedItems')
                    # lastProcessedItems is a JSON string; decode it
                    if isinstance(lpi, str) and lpi.strip():
                        try:
                            lobj = json.loads(lpi)
                        except Exception:
                            lobj = None
                        ins = (lobj or {}).get('ins') if isinstance(lobj, dict) else None
                        # Expect shape: [ headers[], rows[] ]
                        if isinstance(ins, list) and len(ins) >= 2 and isinstance(ins[0], list):
                            headers = [str(h).strip() for h in ins[0]]
                            rows_arr = ins[1]
                            if isinstance(rows_arr, list):
                                for row in rows_arr:
                                    try:
                                        if not isinstance(row, list):
                                            continue
                                        # Build map by header
                                        m = {}
                                        for i, h in enumerate(headers):
                                            try:
                                                m[h] = row[i] if i < len(row) else None
                                            except Exception:
                                                pass
                                        # Map fields
                                        ticker = m.get('symbol') or m.get('ticker')
                                        ts = m.get('timestamp') or m.get('time')
                                        exp_v = m.get('expiry') or m.get('expiration')
                                        strike_v = m.get('strike')
                                        pc = (m.get('put_call') or '').strip().lower()
                                        side_v = (m.get('side') or '')
                                        bs_v = (m.get('buy_sell') or '')
                                        spot_v = m.get('spot')
                                        size_v = m.get('size')
                                        price_v = m.get('price')
                                        prem_v = m.get('premium')
                                        type_v = m.get('sweep_block_split') or m.get('type')
                                        vol_v = m.get('volume')
                                        oi_v = m.get('open_int') or m.get('open_interest')
                                        conds_v = m.get('conds')
                                        # normalize
                                        cp_norm = 'C' if pc in ('c','call') else ('P' if pc in ('p','put') else '')
                                        bs_text = str(bs_v or '').strip().upper()
                                        side_text = str(side_v or '').strip()
                                        # conditions may be list
                                        if isinstance(conds_v, list):
                                            try:
                                                conds_v = ' '.join([str(x) for x in conds_v if x])
                                            except Exception:
                                                conds_v = None
                                        if ticker and strike_v is not None and ts:
                                            options.append(
                                                OptionEntry(
                                                    symbol=str(ticker),
                                                    time=str(ts),
                                                    expiration=str(exp_v or ''),
                                                    strike=self._to_float(str(strike_v)),
                                                    side=side_text,
                                                    spot=self._to_float(str(spot_v or 'nan')),
                                                    order_type=str(type_v or ''),
                                                    premium=self._parse_premium(str(prem_v or '0')),
                                                    algo_score=float('nan'),
                                                    contracts=int(str(size_v).replace(',', '')) if size_v not in (None, '') else 0,
                                                    fill_price=self._to_float(str(price_v or 'nan')),
                                                    volume=int(str(vol_v).replace(',', '')) if vol_v not in (None, '') else 0,
                                                    open_interest=int(str(oi_v).replace(',', '')) if oi_v not in (None, '') else 0,
                                                    cp=cp_norm,
                                                    bs=bs_text,
                                                    conditions=str(conds_v or ''),
                                                )
                                            )
                                    except Exception:
                                        continue
            except Exception:
                pass

            # 1) Normalize to list of dicts where possible
            if isinstance(data, dict):
                candidates = []
                for k, v in data.items():
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        candidates.append(v)
                if candidates:
                    data = max(candidates, key=lambda x: len(x))
            if not isinstance(data, list):
                continue
            for it in data:
                if not isinstance(it, dict):
                    continue
                # Attempt to extract fields with multiple aliases
                ticker = it.get('ticker') or it.get('symbol') or it.get('sym') or it.get('name')
                strike_v = it.get('strike') or it.get('strk') or it.get('strike_price')
                time_v = it.get('time') or it.get('t') or it.get('timestamp') or it.get('created_at')
                exp_v = it.get('exp') or it.get('expiry') or it.get('expiration')
                prem_v = it.get('premium') or it.get('prem') or it.get('notional') or it.get('cost')
                cp_v = it.get('cp') or it.get('c_p') or it.get('call_put')
                side_v = it.get('side') or it.get('side_detail')
                bs_v = it.get('bs') or it.get('buy_sell') or ("BUY" if it.get('is_buy') else ("SELL" if it.get('is_buy') is False else None))
                spot_v = it.get('spot') or it.get('ref') or it.get('price') or it.get('underlying_price')
                ord_type_v = it.get('order_type') or it.get('flow_type') or it.get('kind')
                algo_v = it.get('algo') or it.get('algo_score') or it.get('score') or it.get('rank')
                qty_v = it.get('contracts') or it.get('qty') or it.get('size')
                fill_px_v = it.get('fill_price') or it.get('avg_price') or it.get('price_per_contract') or it.get('price')
                vol_v = it.get('volume') or it.get('vol')
                oi_v = it.get('open_interest') or it.get('oi')
                conds_v = it.get('conditions') or it.get('conds') or (" ".join(it.get('tags') or []) if isinstance(it.get('tags'), list) else None)
                # Normalize cp and side
                cp_norm = ""
                try:
                    sv = str(cp_v or "").strip().upper()
                    if sv in {"C","CALL"}: cp_norm = "C"
                    elif sv in {"P","PUT"}: cp_norm = "P"
                except Exception:
                    pass
                if not cp_norm:
                    try:
                        sv2 = str(side_v or "").strip().upper()
                        if sv2 in {"C","CALL"}: cp_norm = "C"
                        elif sv2 in {"P","PUT"}: cp_norm = "P"
                    except Exception:
                        pass
                side_text = str(side_v or "").strip()
                bs_text = str(bs_v or "").strip().upper()
                if ticker and (strike_v is not None) and time_v:
                    try:
                        options.append(
                            OptionEntry(
                                symbol=str(ticker),
                                time=str(time_v),
                                expiration=str(exp_v or ''),
                                strike=self._to_float(str(strike_v)),
                                side=side_text,
                                spot=self._to_float(str(spot_v or 'nan')),
                                order_type=str(ord_type_v or ''),
                                premium=self._parse_premium(str(prem_v or '0')),
                                algo_score=self._to_float(str(algo_v or 'nan')),
                                contracts=int(qty_v or 0) if qty_v is not None else 0,
                                fill_price=self._to_float(str(fill_px_v or 'nan')),
                                volume=int(vol_v or 0) if vol_v is not None else 0,
                                open_interest=int(oi_v or 0) if oi_v is not None else 0,
                                cp=cp_norm,
                                bs=bs_text,
                                conditions=str(conds_v or ''),
                            )
                        )
                    except Exception:
                        continue
        return options

    async def extract_dom_options(self, max_items: int = 500) -> List[OptionEntry]:
        rows: List[dict] = []
        try:
            # Give the UI a brief moment to populate
            try:
                await self.page.waitForFunction(
                    "() => document.querySelector('table tbody tr, [data-row-index], .row, .item') != null",
                    {"timeout": 5000}
                )
            except Exception:
                try:
                    await self.page.waitForTimeout(800)
                except Exception:
                    pass
            # Try to extract from table or grid structures (multiple frameworks)
            rows = await self.page.evaluate(
                """
                () => {
                    const out = [];
                    const toText = (el) => (el ? (el.textContent||'').trim() : '');
                    const idxFrom = (headers, names) => { for (const n of names) { const i = headers.indexOf(n); if (i>=0) return i; } return -1; };

                    const headerSyn = {
                        symbol: ['symbol','ticker','tick','name'],
                        strike: ['strike','strike price','strike_price'],
                        exp: ['expiration','expiry','exp'],
                        cp: ['c/p','cp','call/put','call put'],
                        side: ['side'],
                        bs: ['b/s','bs','buy/sell','buy sell'],
                        spot: ['spot','ref','underlying','underlying price','price'],
                        price: ['price','fill','fill price'],
                        prem: ['premium','notional','cost','prem'],
                        order_type: ['order type','flow type','kind','order','flow','type'],
                        time: ['time','timestamp','created_at'],
                        size: ['size','qty','contracts'],
                        vol: ['vol','volume'],
                        oi: ['oi','open interest'],
                        conditions: ['conds','condition','conditions']
                    };

                    const pushRow = (obj) => {
                        if (!obj) return;
                        const symbol = (obj.symbol||'').trim();
                        if (!symbol) return;
                        out.push({
                            symbol,
                            strike: obj.strike||'',
                            exp: obj.exp||'',
                            cp: obj.cp||'',
                            side: obj.side||'',
                            bs: obj.bs||'',
                            spot: obj.spot||'',
                            price: obj.price||'',
                            prem: obj.prem||'',
                            order_type: obj.order_type||'',
                            time: obj.time||'',
                            size: obj.size||'',
                            vol: obj.vol||'',
                            oi: obj.oi||'',
                            conditions: obj.conditions||'',
                        });
                    };

                    // 1) Native table
                    const tables = Array.from(document.querySelectorAll('table')).slice(0, 5);
                    for (const tb of tables) {
                        try {
                            const thead = tb.querySelector('thead');
                            const headers = thead ? Array.from(thead.querySelectorAll('th')).map(th => (th.innerText||'').trim().toLowerCase()) : [];
                            if (!headers.length) continue;
                            const gi = (k) => idxFrom(headers, headerSyn[k]||[]);
                            const body = tb.querySelector('tbody');
                            const trs = body ? Array.from(body.querySelectorAll('tr')) : [];
                            for (const tr of trs) {
                                const tds = Array.from(tr.querySelectorAll('td'));
                                if (!tds.length) continue;
                                const cell = (i) => (i>=0 && i<tds.length) ? (tds[i].innerText||'').trim() : '';
                                pushRow({
                                    symbol: cell(gi('symbol')) || toText(tr.querySelector('[data-field*="symbol" i], [data-col*="symbol" i], a[href*="/symbol/"]')),
                                    strike: cell(gi('strike')),
                                    exp: cell(gi('exp')),
                                    cp: cell(gi('cp')),
                                    side: cell(gi('side')),
                                    bs: cell(gi('bs')),
                                    spot: cell(gi('spot')),
                                    price: cell(gi('price')),
                                    prem: cell(gi('prem')),
                                    order_type: cell(gi('order_type')),
                                    time: cell(gi('time')),
                                    size: cell(gi('size')),
                                    vol: cell(gi('vol')),
                                    oi: cell(gi('oi')),
                                    conditions: cell(gi('conditions')),
                                });
                            }
                        } catch(e) {}
                    }

                    // 2) AG Grid
                    try {
                        const headers = Array.from(document.querySelectorAll('.ag-header-cell-text')).map(el => (el.textContent||'').trim().toLowerCase());
                        if (headers && headers.length) {
                            const gi = (k) => idxFrom(headers, headerSyn[k]||[]);
                            const rows = Array.from(document.querySelectorAll('.ag-center-cols-container .ag-row'));
                            for (const row of rows) {
                                const cells = Array.from(row.querySelectorAll('.ag-cell'));
                                const cell = (i) => (i>=0 && i<cells.length) ? (cells[i].innerText||'').trim() : '';
                                pushRow({
                                    symbol: cell(gi('symbol')),
                                    strike: cell(gi('strike')),
                                    exp: cell(gi('exp')),
                                    cp: cell(gi('cp')),
                                    side: cell(gi('side')),
                                    bs: cell(gi('bs')),
                                    spot: cell(gi('spot')),
                                    price: cell(gi('price')),
                                    prem: cell(gi('prem')),
                                    order_type: cell(gi('order_type')),
                                    time: cell(gi('time')),
                                    size: cell(gi('size')),
                                    vol: cell(gi('vol')),
                                    oi: cell(gi('oi')),
                                    conditions: cell(gi('conditions')),
                                });
                            }
                        }
                    } catch(e) {}

                    // 3) ARIA grid
                    try {
                        const headers = Array.from(document.querySelectorAll('[role=columnheader]')).map(el => (el.textContent||'').trim().toLowerCase());
                        if (headers && headers.length) {
                            const gi = (k) => idxFrom(headers, headerSyn[k]||[]);
                            const rows = Array.from(document.querySelectorAll('[role=row]')).filter(el => el.querySelector('[role=gridcell]'));
                            for (const row of rows) {
                                const cells = Array.from(row.querySelectorAll('[role=gridcell]'));
                                const cell = (i) => (i>=0 && i<cells.length) ? (cells[i].innerText||'').trim() : '';
                                pushRow({
                                    symbol: cell(gi('symbol')),
                                    strike: cell(gi('strike')),
                                    exp: cell(gi('exp')),
                                    cp: cell(gi('cp')),
                                    side: cell(gi('side')),
                                    bs: cell(gi('bs')),
                                    spot: cell(gi('spot')),
                                    price: cell(gi('price')),
                                    prem: cell(gi('prem')),
                                    order_type: cell(gi('order_type')),
                                    time: cell(gi('time')),
                                    size: cell(gi('size')),
                                    vol: cell(gi('vol')),
                                    oi: cell(gi('oi')),
                                    conditions: cell(gi('conditions')),
                                });
                            }
                        }
                    } catch(e) {}

                    // 4) Fallback simple rows
                    const items = Array.from(document.querySelectorAll('[data-row-index], .rt-tr, .rt-tr-group, .row, .item')).slice(0, 1000);
                    for (const it of items) {
                        try {
                            const text = (it.innerText||'').trim();
                            if (!text) continue;
                            const symbol = (text.match(/\b([A-Z][A-Z0-9.-]{0,7})\b/)||[])[1] || '';
                            if (!symbol) continue;
                            pushRow({ symbol });
                        } catch(e) {}
                    }

                    return out;
                }
                """
            )
        except Exception:
            rows = []

        # Map to OptionEntry with best-effort parsing
        out: List[OptionEntry] = []
        for r in (rows or []):
            try:
                symbol = str(r.get('symbol') or '').strip().upper()
                strike = self._to_float(str(r.get('strike') or ''))
                exp = str(r.get('exp') or '')
                side = str(r.get('side') or '').strip()  # Ask/Above/Below/Mid
                cp = str(r.get('cp') or '').strip().upper()[:1]
                bs = str(r.get('bs') or '').strip().upper()
                spot = self._to_float(str(r.get('spot') or 'nan'))
                order_type = str(r.get('order_type') or '')
                prem = self._parse_premium(str(r.get('prem') or '0'))
                time = str(r.get('time') or '')
                price = self._to_float(str(r.get('price') or 'nan'))
                size_txt = str(r.get('size') or '0')
                try:
                    size_val = int(str(size_txt).replace(',', '').strip())
                except Exception:
                    size_val = 0
                vol_val = 0
                oi_val = 0
                try:
                    vol_val = int(str(r.get('vol') or '0').replace(',', '').strip())
                except Exception:
                    pass
                try:
                    oi_val = int(str(r.get('oi') or '0').replace(',', '').strip())
                except Exception:
                    pass
                conditions = str(r.get('conditions') or '')
                if not symbol:
                    continue
                out.append(OptionEntry(
                    symbol=symbol,
                    time=time,
                    expiration=exp,
                    strike=strike,
                    side=side,
                    spot=spot,
                    order_type=order_type,
                    premium=prem,
                    contracts=size_val,
                    fill_price=price,
                    volume=vol_val,
                    open_interest=oi_val,
                    cp=cp,
                    bs=bs,
                    conditions=conditions,
                ))
            except Exception:
                continue
        log(f"CheddarFlow DOM snapshot parsed {len(out)} entries")
        return out

    async def goto_realtime(self, url: Optional[str] = None, wait_timeout_ms: int = 15000) -> None:
        """Navigate to the CheddarFlow realtime stream page (options order flow root).
        Uses CHEDDAR_REALTIME_URL if set, otherwise defaults to the provided URL or builtin default.
        """
        target = os.getenv('CHEDDAR_REALTIME_URL') or url or self.realtime_url_default
        try:
            await self.page.goto(target, {"waitUntil": "domcontentloaded", "timeout": 60000})
        except Exception:
            pass
        # wait for grid/table presence with stronger readiness: prefer ag-grid rows >= 3, fallback to tbody rows
        try:
            await self.page.waitForFunction(
                """
                () => {
                  const agRows = document.querySelectorAll('.ag-center-cols-container .ag-row');
                  if (agRows && agRows.length >= 3) return true;
                  const tb = document.querySelector('table tbody');
                  if (tb && tb.querySelector('tr')) return true;
                  return false;
                }
                """,
                {"timeout": max(wait_timeout_ms, 30000)}
            )
        except Exception:
            try:
                await self.page.waitForTimeout(600)
            except Exception:
                pass
        # nudge the grid to render more rows
        try:
            await self.page.evaluate(
                "() => { const vp=document.querySelector('.ag-center-cols-viewport'); if(vp){ vp.scrollTop = vp.scrollTop + Math.max(600, vp.clientHeight||800); } }"
            )
            try:
                await self.page.waitForTimeout(500)
            except Exception:
                pass
        except Exception:
            pass
        # quick confirm at least one row rendered (best effort)
        try:
            await self.page.waitForFunction(
                "() => document.querySelectorAll('.ag-center-cols-container .ag-row').length >= 1",
                {"timeout": 5000}
            )
        except Exception:
            pass
        log(f"Realtime page loaded: {self.page.url}")

    async def clear_symbol_filter(self) -> None:
        """Clear any symbol filter by navigating to the base realtime URL and clearing the search box if present."""
        try:
            base = "https://dash.cheddarflow.com/options-order-flow"
            await self.page.goto(base, {"waitUntil": "domcontentloaded", "timeout": 60000})
        except Exception:
            pass
        # Attempt to clear search input if exists
        try:
            await self.page.evaluate(
                """
                () => {
                  const el = document.querySelector('#symbol-search') || document.querySelector("input[placeholder*='search' i], input[placeholder*='symbol' i]");
                  if (el) { el.focus(); el.value=''; el.dispatchEvent(new Event('input',{bubbles:true})); }
                }
                """
            )
        except Exception:
            pass
        try:
            await self.page.waitForTimeout(500)
        except Exception:
            pass
        try:
            log(f"Cleared symbol filter; URL: {self.page.url}")
        except Exception:
            pass

    async def search_ticker(self, ticker: str, wait_timeout_ms: int = 15000) -> None:
        """优先使用 URL 参数 symbol=Ticker 跳转；若失败，再回退为输入框+放大镜提交。最后等待 AG Grid 符号列加载目标股票。"""
        tk = (ticker or '').strip().upper()
        if not tk:
            return
        timeout_ms = max(wait_timeout_ms, 20000)

        # 1) 直接以 URL 参数方式跳转
        try:
            await self.page.goto(f"https://dash.cheddarflow.com/options-order-flow?symbol={tk}", {"waitUntil": "domcontentloaded", "timeout": 60000})
        except Exception:
            pass

        # 尝试等待目标 ticker 出现在符号列
        try:
            await self.page.waitForFunction(
                "ticker => { const upper=(ticker||'').toUpperCase(); const cells = Array.from(document.querySelectorAll('.ag-center-cols-container .ag-row .ag-cell[col-id=\"symbol\"], .ag-center-cols-container .ag-row [col-id=\"symbol\"]')); if(cells.length===0) return false; return cells.some(c => (c.innerText||'').trim().toUpperCase() === upper); }",
                {"timeout": 8000}, tk
            )
            try:
                await self.page.waitForTimeout(250)
            except Exception:
                pass
            return
        except Exception:
            # 若 URL 跳转未能生效（例如 spa 未处理），则回退到输入法
            pass

        # 2) 回退：CheddarFlow 顶部 Search symbol 输入框 + 右侧提交按钮
        used_primary = False
        try:
            await self.page.waitForSelector("#symbol-search", {"timeout": 6000})
            await self.page.evaluate(
                "(val) => { const inp=document.querySelector('#symbol-search'); if(inp){ inp.focus(); inp.value=''; inp.dispatchEvent(new Event('input',{bubbles:true})); inp.value=val; inp.dispatchEvent(new Event('input',{bubbles:true})); } }",
                tk,
            )
            try:
                await self.page.waitForTimeout(150)
            except Exception:
                pass
            await self.page.evaluate(
                "() => { const inp=document.querySelector('#symbol-search'); if(!inp) return false; const form = inp.closest('form'); if(form){ const btn = form.querySelector('button[type=\"submit\"], .chakra-input__right-addon, [aria-label=\"Submit\"]'); if(btn){ btn.click(); return true; } if(form.requestSubmit){ form.requestSubmit(); return true; } if(form.submit){ form.submit(); return true; } } return false; }"
            )
            used_primary = True
        except Exception:
            used_primary = False

        if not used_primary:
            # 3) 广泛的选择器 + 点击提交
            selectors = [
                "input#symbol-search",
                "input[placeholder*='search' i]",
                "input[placeholder*='symbol' i]",
                "input[aria-label*='search' i]",
                "input[aria-label*='symbol' i]",
                "input[type='search']",
                "[role='search'] input",
            ]
            typed = False
            for sel in selectors:
                try:
                    await self.page.waitForSelector(sel, {"timeout": 4000})
                    await self.page.evaluate(
                        "(s)=>{const el=document.querySelector(s); if(el){el.focus(); el.value=''; el.dispatchEvent(new Event('input',{bubbles:true}));}}",
                        sel,
                    )
                    await self.page.type(sel, tk)
                    typed = True
                    break
                except Exception:
                    continue
            if typed:
                try:
                    await self.page.evaluate(
                        "() => { const inp=document.querySelector('#symbol-search') || document.querySelector(\"input[placeholder*='search' i], input[placeholder*='symbol' i]\"); if(inp){ const form=inp.closest('form'); if(form){ const btn=form.querySelector('button[type=\"submit\"], .chakra-input__right-addon, [aria-label=\"Submit\"]'); if(btn){ btn.click(); return; } if(form.requestSubmit){ form.requestSubmit(); return; } if(form.submit){ form.submit(); return; } } } }"
                    )
                except Exception:
                    pass
                try:
                    await self.page.keyboard.press('Enter')
                except Exception:
                    pass
                try:
                    await self.page.evaluate("() => { const btns=[...document.querySelectorAll('button, [role=button]')]; for(const b of btns){ const t=(b.innerText||'').toLowerCase(); const aria=(b.getAttribute('aria-label')||'').toLowerCase(); if(t.includes('search')||aria.includes('search')||aria.includes('submit')){ b.click(); return; } const svg=b.querySelector('svg'); if(svg && (svg.outerHTML||'').toLowerCase().includes('search')){ b.click(); return; } } }")
                except Exception:
                    pass

        # 4) 最终等待符号列至少出现一个目标 ticker
        try:
            await self.page.waitForFunction(
                "ticker => { const upper=(ticker||'').toUpperCase(); const cells = Array.from(document.querySelectorAll('.ag-center-cols-container .ag-row .ag-cell[col-id=\"symbol\"], .ag-center-cols-container .ag-row [col-id=\"symbol\"]')); if(cells.length===0) return false; return cells.some(c => (c.innerText||'').trim().toUpperCase() === upper); }",
                {"timeout": timeout_ms},
                tk,
            )
            try:
                await self.page.waitForTimeout(250)
            except Exception:
                pass
        except Exception:
            # 宽松等待一会儿
            try:
                await self.page.waitForTimeout(1200)
            except Exception:
                pass

    async def collect_ticker_data(self, ticker: str, max_items: int = 50) -> List[OptionEntry]:
        """从当前页面收集与指定ticker匹配的行（最多max_items）。"""
        tk = (ticker or '').strip().upper()
        try:
            rows = await self.extract_dom_options(max_items=800)
        except Exception:
            rows = []
        out = [r for r in rows if (r.symbol or '').strip().upper() == tk][:max_items]
        return out

    async def collect_ticker_with_scroll(self, ticker: str, max_items: int = 30, max_scrolls: int = 40) -> List[OptionEntry]:
        """通过在 AG Grid 视窗内滚动，多批次抓取并筛选指定ticker，直到凑够 max_items 或达到滚动上限。"""
        tk = (ticker or '').strip().upper()
        out: List[OptionEntry] = []
        seen = set()
        if not tk:
            return out
        for i in range(max_scrolls):
            try:
                rows = await self.extract_dom_options(max_items=1000)
            except Exception:
                rows = []
            for r in rows:
                try:
                    if (r.symbol or '').strip().upper() != tk:
                        continue
                    rid = f"{r.symbol}-{r.time}-{r.strike}-{r.side}"
                    if rid in seen:
                        continue
                    seen.add(rid)
                    out.append(r)
                    if len(out) >= max_items:
                        return out[:max_items]
                except Exception:
                    continue
            # 向下滚动一页
            try:
                await self.page.evaluate("() => { const vp=document.querySelector('.ag-center-cols-viewport'); if(vp){ vp.scrollTop = vp.scrollTop + Math.max(150, vp.clientHeight || 600); } }")
            except Exception:
                break
            try:
                await asyncio.sleep(0.35)
            except Exception:
                break
        return out[:max_items]

    async def collect_network_ticker(self, ticker: str, seconds: float = 30.0, limit: int = 10) -> List[OptionEntry]:
        """在给定时间内反复解析网络缓冲，过滤指定ticker，返回最多limit条。"""
        tk = (ticker or '').strip().upper()
        out: List[OptionEntry] = []
        seen = set()
        import time as _time
        deadline = _time.time() + max(1.0, seconds)
        while _time.time() < deadline and len(out) < limit:
            rows = self._parse_options_from_json_buffers()
            for r in rows:
                if (r.symbol or '').strip().upper() != tk:
                    continue
                rid = f"{r.symbol}-{r.time}-{r.strike}-{r.side}"
                if rid in seen:
                    continue
                seen.add(rid)
                out.append(r)
                if len(out) >= limit:
                    break
            try:
                await asyncio.sleep(0.6)
            except Exception:
                break
        return out

    async def _open_row_menu_click_details(self, row_index: int) -> bool:
        """在当前表格中，打开第 row_index 行的三点菜单并点击 Order details。返回是否成功。"""
        try:
            await self.page.evaluate(
                '''
                (idx) => {
                  const rows=[...document.querySelectorAll('.ag-center-cols-container .ag-row:not(.ag-row-loading)')];
                  const row=rows[idx]; if(!row) return false;
                  const last = row.querySelector('.ag-cell[col-id="0"]') || row.querySelector('.ag-cell:last-child');
                  const btn = (last && (last.querySelector('button,[role=button], .chakra-button'))) || row.querySelector('button,[role=button], .chakra-button');
                  if(btn){ btn.click(); return true; }
                  if(last){ last.click(); return true; }
                  // fallback: click any element containing three dots
                  const dots = row.querySelector('*:not(script):not(style)');
                  if(dots){ dots.dispatchEvent(new MouseEvent('click', {bubbles:true})); return true; }
                  return false;
                }
                ''',
                row_index,
            )
        except Exception:
            return False
        # 等菜单
        try:
            await self.page.waitForTimeout(120)
        except Exception:
            pass
        try:
            await self.page.waitForFunction(
                "() => !!Array.from(document.querySelectorAll('[role=menu], .chakra-menu__menu-list, .chakra-menu__menuitem, button, a')).find(e => (e.innerText||'').trim().toLowerCase().includes('order details'))",
                {"timeout": 4000},
            )
        except Exception:
            return False
        # 点击 Order details
        try:
            await self.page.evaluate(
                '''() => { const el = Array.from(document.querySelectorAll('button, a, [role=menuitem], .chakra-menu__menuitem')).find(e => (e.innerText||'').trim().toLowerCase().includes('order details')); if(el){ el.click(); return true; } return false; }'''
            )
        except Exception:
            return False
        # 等详情面板
        try:
            await self.page.waitForFunction(
                "() => (document.body.innerText||'').toLowerCase().includes('order details') && ((document.querySelector('h2, h3, h4, div')||{}).innerText||'').toLowerCase().includes('order breakdown')",
                {"timeout": 10000},
            )
            return True
        except Exception:
            # 也可能是新页面/抽屉，宽松等待
            try:
                await self.page.waitForTimeout(600)
            except Exception:
                pass
            return True

    async def _maybe_set_zoom(self, zoom: Optional[float] = None) -> None:
        try:
            import os as _os
            z = zoom if zoom is not None else self._zoom
            # Allow override specifically for details scraping
            z = float(_os.getenv('DETAILS_ZOOM', str(z)))
            if z and z > 0 and z != 1.0:
                # Prefer DevTools page scale
                try:
                    await self._client.send('Emulation.setPageScaleFactor', {'pageScaleFactor': z})
                except Exception:
                    # Fallback to CSS zoom
                    try:
                        await self.page.evaluate('(z)=>{ document.documentElement.style.zoom = String(z); }', z)
                    except Exception:
                        pass
        except Exception:
            pass

    async def _extract_order_details_overlay(self) -> dict:
        """从已打开的 Order details 面板读取关键字段。返回 dict。
        包括顶部 Order Breakdown 字段，以及底部 Historical Data/OI 表中的 date/volume/oi/oi_delta/close/iv。
        """
        try:
            # If a specific details zoom is requested, apply it now for better fit
            try:
                await self._maybe_set_zoom()
            except Exception:
                pass
            data = await self.page.evaluate(
                """
                () => {
                  const res = { breakdown: {}, header: '', history_rows: [], history_table: [] };
                  const overlay = document.querySelector('.chakra-portal [role=dialog], .chakra-modal__content, .chakra-drawer__content') || document.scrollingElement || document.body;
                  // header
                  const h = Array.from(document.querySelectorAll('h1,h2,h3')).map(n => (n.textContent||'').trim()).find(t => /order details/i.test(t));
                  if (h) res.header = h;
                  // labels to extract
                  const labels = ['Premium','C/P','Expiration','Type','Strike','Volume','Spot','Open Int','Size','Delta','Price','Theta','Bid','Vega','IVol','Side','Sector'];
                  const lowerEq = (a,b) => (a||'').trim().toLowerCase() === (b||'').trim().toLowerCase();
                  function findValueByLabel(lbl){
                    const cands = Array.from(overlay.querySelectorAll('*')).filter(el => lowerEq(el.textContent||'', lbl)).slice(0,12);
                    for (const el of cands){
                      // sibling in same parent
                      const p = el.parentElement; if (p){
                        const sibs = Array.from(p.children);
                        const idx = sibs.indexOf(el);
                        for (let j=idx+1;j<sibs.length;j++){
                          const t=(sibs[j].textContent||'').trim();
                          if (t && !lowerEq(t,lbl)) return t;
                        }
                        if (p.nextElementSibling){
                          const t=(p.nextElementSibling.textContent||'').trim(); if (t && !lowerEq(t,lbl)) return t;
                        }
                      }
                      // climb a row-like container
                      const row = el.closest('tr, .chakra-stack, .chakra-simple-grid, .chakra-grid');
                      if (row){
                        const kids = Array.from(row.children);
                        for (const k of kids){
                          if (k===el) continue; const t=(k.textContent||'').trim(); if (t && !lowerEq(t,lbl) && t.length <= 80) return t;
                        }
                      }
                    }
                    return '';
                  }
                  for (const name of labels){
                    res.breakdown[name] = findValueByLabel(name);
                  }
                  // Trade Side Distribution (Ask/Bid/Above/Below/Mid)
                  try {
                    const legendItems = Array.from(document.querySelectorAll('.highcharts-legend .highcharts-legend-item'));
                    const parseLegend = (txt) => {
                      // e.g., "Ask - $242K (26%)"
                      const m = (txt||'').trim().match(/^([A-Za-z]+)\s*-\s*([^()]+)\(([^)]+)\)/);
                      if (!m) return null;
                      return { key: m[1].trim().toLowerCase(), amount: m[2].trim(), percent: m[3].trim() };
                    };
                    const trade = {};
                    legendItems.forEach(li => {
                      const t = (li.textContent||'').trim();
                      const p = parseLegend(t);
                      if (p && p.key) trade[p.key] = { amount: p.amount, percent: p.percent };
                    });
                    // fallback: query by class names if legend text not found
                    if (Object.keys(trade).length === 0) {
                      const keys = ['ask','bid','above','below','mid'];
                      keys.forEach(k => {
                        const el = document.querySelector('.highcharts-legend .cf-side-' + k) || document.querySelector('.cf-side-' + k);
                        if (!el) return;
                        const t = (el.textContent||'').trim();
                        const p = parseLegend(t);
                        if (p && p.key) trade[p.key] = { amount: p.amount, percent: p.percent };
                      });
                    }
                    res.trade = trade;
                  } catch (e) {}
                  // Scroll to bottom to reveal historical section; probe while scrolling
                  let table = null;
                  try {
                    let tries=0; let lastTop=-1;
                    while (tries < 20 && !table) {
                      const top = overlay.scrollTop || window.scrollY || 0;
                      const maxY = (overlay.scrollHeight || document.body.scrollHeight) - (overlay.clientHeight || window.innerHeight);
                      const next = Math.min(maxY, top + 900);
                      if (next <= lastTop) break;
                      (overlay.scrollTo ? overlay.scrollTo({top: next, behavior: 'auto'}) : (overlay.scrollTop = next));
                      lastTop = next; tries++;
                      // Try to locate historical title/table on each step
                      // Helper to validate headers
                      const isHistHeader = (ths) => {
                        const H = ths.map(t => (t.textContent||'').trim().toLowerCase());
                        const has = (x) => H.includes(x);
                        const hasSome = (arr) => arr.some(x => H.includes(x));
                        const hasRegex = (re) => H.some(h => re.test(h));
                        return has('date') && hasSome(['volume','vol']) && has('oi') && (has('oi +/-') || hasRegex(/^oi\s*[+\-]/)) && has('close') && (has('iv') || has('i v') || hasRegex(/^i\s*v$/));
                      };
                      const tTitle = Array.from(document.querySelectorAll('h1,h2,h3,h4,div'))
                        .find(el => /historical\s*data\s*\/?\s*oi/i.test((el.textContent||'')));
                      if (tTitle){
                        const parent = tTitle.parentElement || document;
                        const candidate = parent.querySelector('table');
                        if (candidate){
                          const ths = Array.from(candidate.querySelectorAll('th'));
                          if (ths.length && isHistHeader(ths)) {
                            table = candidate;
                          }
                        }
                      }
                      // Do not use unrelated tables here; leave table as null if not validated
                      if (!table){
                        // try any table with matching headers globally
                        const allTables = Array.from(document.querySelectorAll('table'));
                        for (const tb of allTables){
                          const ths = Array.from(tb.querySelectorAll('th'));
                          if (ths.length && isHistHeader(ths)) { table = tb; break; }
                        }
                      }
                    }
                  } catch (e) {}
                  // If still missing, global search: pick a table whose header contains DATE, VOLUME, OI, OI +/-, CLOSE, IV
                  if (!table){
                    const isHistHeader = (ths) => {
                      const H = ths.map(t => (t.textContent||'').trim().toLowerCase());
                      const has = (x) => H.includes(x);
                      const hasSome = (arr) => arr.some(x => H.includes(x));
                      const hasRegex = (re) => H.some(h => re.test(h));
                      return has('date') && hasSome(['volume','vol']) && has('oi') && (has('oi +/-') || hasRegex(/^oi\s*[+\-]/)) && has('close') && (has('iv') || has('i v') || hasRegex(/^i\s*v$/));
                    };
                    const allTables = Array.from(document.querySelectorAll('table'));
                    for (const tb of allTables){
                      const ths = Array.from(tb.querySelectorAll('th'));
                      if (ths.length && isHistHeader(ths)) { table = tb; break; }
                    }
                  }
                  if (table){
                    const rows = Array.from(table.querySelectorAll('tr')).slice(0, 40);
                    const head = rows.find(r => r.querySelector('th'));
                    let headers = [];
                    if (head){ headers = Array.from(head.querySelectorAll('th')).map(th => (th.textContent||'').trim().toLowerCase()); }
                    const idx = (names) => { for (const n of names){ const i = headers.indexOf(n); if (i>=0) return i; } return -1; };
                    const map = {
                      date: ['date'],
                      volume: ['volume','vol'],
                      oi: ['oi','open interest','open int'],
                      oi_delta: ['oi +/-','oi+/-','oi change','oi change +/-','oi +-','oi ±'],
                      close: ['close','closing'],
                      iv: ['iv','i v']
                    };
                    const gi = {
                      date: idx(map.date),
                      volume: idx(map.volume),
                      oi: idx(map.oi),
                      oi_delta: idx(map.oi_delta),
                      close: idx(map.close),
                      iv: idx(map.iv),
                    };
                    for (const tr of rows){
                      const tds = Array.from(tr.querySelectorAll('td'));
                      if (!tds.length) continue;
                      const cell = (i) => (i>=0 && i<tds.length) ? (tds[i].textContent||'').trim() : '';
                      const row = {
                        date: cell(gi.date) || (tds[0] ? (tds[0].textContent||'').trim() : ''),
                        volume: cell(gi.volume),
                        oi: cell(gi.oi),
                        oi_delta: cell(gi.oi_delta),
                        close: cell(gi.close),
                        iv: cell(gi.iv)
                      };
                      res.history_rows.push(Object.values(row));
                      res.history_table.push(row);
                    }
                  } else {
                    // Fallback: AG Grid based layout (history-data-grid)
                    const grid = document.querySelector('.history-data-grid, .ag-theme-cf.history-data-grid') || document.querySelector('.ag-theme-cf .ag-root[aria-colcount="6"]');
                    if (grid){
                      const headerCells = Array.from(grid.querySelectorAll('.ag-header-cell'));
                      const headers = headerCells.map(h => ((h.querySelector('.ag-header-cell-text')||h).textContent||'').trim().toLowerCase());
                      const gi = (names) => { for (const n of names){ const i = headers.indexOf(n); if (i>=0) return i; } return -1; };
                      const map = {
                        date: ['date','interval'],
                        volume: ['volume','vol'],
                        oi: ['oi','open int','open interest'],
                        oi_delta: ['oi +/-','oi+/-','oi delta','oi change'],
                        close: ['close','closing','close price'],
                        iv: ['iv','i v']
                      };
                      const idxs = {
                        date: gi(map.date),
                        volume: gi(map.volume),
                        oi: gi(map.oi),
                        oi_delta: gi(map.oi_delta),
                        close: gi(map.close),
                        iv: gi(map.iv),
                      };
                      const rows = Array.from(grid.querySelectorAll('.ag-center-cols-container .ag-row')).slice(0, 40);
                      for (const r of rows){
                        const cells = Array.from(r.querySelectorAll('.ag-cell'));
                        const cell = (i) => (i>=0 && i<cells.length) ? (cells[i].textContent||'').trim() : '';
                        const row = {
                          date: cell(idxs.date),
                          volume: cell(idxs.volume),
                          oi: cell(idxs.oi),
                          oi_delta: cell(idxs.oi_delta),
                          close: cell(idxs.close),
                          iv: cell(idxs.iv),
                        };
                        if (row.date || row.volume || row.oi || row.iv){
                          res.history_rows.push([row.date,row.volume,row.oi,row.oi_delta,row.close,row.iv]);
                          res.history_table.push(row);
                        }
                      }
                    } else {
                      // Fallback: non-table generic layout
                      const hdr = Array.from(document.querySelectorAll('div,section')).find(el => {
                        const t=(el.textContent||'').toLowerCase();
                        return t.includes('historical') && t.includes('data') && t.includes('oi');
                      });
                      if (hdr){
                        const cont = hdr.parentElement || hdr.nextElementSibling || hdr;
                        const rowEls = Array.from(cont.querySelectorAll('[role=row], tr')).slice(0, 40);
                        for (const el of rowEls){
                          const cells = Array.from(el.querySelectorAll('[role=gridcell], td, div')).map(x => (x.textContent||'').trim()).filter(Boolean);
                          if (cells.length >= 6){
                            const row = { date: cells[0], volume: cells[1], oi: cells[2], oi_delta: cells[3], close: cells[4], iv: cells[5] };
                            res.history_rows.push([row.date,row.volume,row.oi,row.oi_delta,row.close,row.iv]);
                            res.history_table.push(row);
                          }
                        }
                      }
                    }
                  }
                  return res;
                }
                """
            )
            return data or {}
        except Exception:
            return {}

    async def _close_order_details(self) -> None:
        try:
            # 常见关闭按钮或按键
            clicked = await self.page.evaluate(
                '''() => { const btn = document.querySelector('[aria-label="Close"], .chakra-modal__close-btn, .chakra-drawer__close-btn, button[aria-label*="close" i]'); if(btn){ btn.click(); return true;} return false; }'''
            )
            if not clicked:
                try:
                    await self.page.keyboard.press('Escape')
                except Exception:
                    pass
            await self.page.waitForTimeout(200)
        except Exception:
            pass

    async def collect_details_for_ticker(self, ticker: str, limit_rows: int = 5) -> List[dict]:
        """搜索ticker后，对前 limit_rows 条可见行逐条打开 'Order details' 并提取内容。"""
        tk = (ticker or '').strip().upper()
        await self.search_ticker(tk)
        out: List[dict] = []
        max_rows = max(1, int(limit_rows or 1))
        for idx in range(max_rows):
            ok = await self._open_row_menu_click_details(idx)
            if not ok:
                continue
            details = await self._extract_order_details_overlay()
            if details:
                out.append(details)
            # 若未解析到历史表或开启调试，保存调试快照
            try:
                import os as _os
                dbg = (_os.getenv('CHEDDAR_DETAILS_DEBUG', '0').strip() == '1')
                need = dbg or (not details or not (details.get('history_table') or []))
                if need:
                    from pathlib import Path as _P
                    import time as _tm
                    ts = int(_tm.time())
                    phtml = LOG_DIR / f'cheddar-order-details-{tk}-{idx}-{ts}.html'
                    html = await self.page.content()
                    phtml.write_text(html[:1500000], encoding='utf-8')
                    try:
                        await self.page.screenshot({"path": str(LOG_DIR / f'cheddar-order-details-{tk}-{idx}-{ts}.png')})
                    except Exception:
                        pass
            except Exception:
                pass
            await self._close_order_details()
            try:
                await asyncio.sleep(0.25)
            except Exception:
                pass
        return out

    async def find_row_index(self, tokens: List[str], max_scrolls: int = 30) -> int:
        toks = [str(t or '').strip().upper() for t in (tokens or []) if str(t or '').strip()]
        if not toks:
            return -1
        try:
            for _ in range(max_scrolls):
                rows = await self.page.evaluate(
                    """
                    () => {
                      const out=[];
                      const rows=[...document.querySelectorAll('.ag-center-cols-container .ag-row')];
                      for(let idx=0; idx<rows.length; idx++){
                        const it=rows[idx];
                        let txt='';
                        try{ txt=(it.innerText||'').trim().toUpperCase(); }catch(e){}
                        out.push({idx, txt});
                      }
                      return out;
                    }
                    """
                )
                for r in (rows or []):
                    try:
                        txt = str(r.get('txt') or '')
                        if all(t in txt for t in toks):
                            return int(r.get('idx'))
                    except Exception:
                        continue
                # scroll
                try:
                    await self.page.evaluate("() => { const vp=document.querySelector('.ag-center-cols-viewport'); if(vp){ vp.scrollTop = vp.scrollTop + Math.max(300, vp.clientHeight||800); } }")
                except Exception:
                    break
                try:
                    await asyncio.sleep(0.25)
                except Exception:
                    break
        except Exception:
            pass
        return -1

    async def collect_details_for_row(self, row_index: int) -> Optional[dict]:
        try:
            ok = await self._open_row_menu_click_details(int(row_index))
            if not ok:
                return None
            details = await self._extract_order_details_overlay()
            await self._close_order_details()
            return details
        except Exception:
            return None

    async def resolve_contract_id(self, symbol: str, strike: float, cp: str, expiration: str) -> Optional[int]:
        """Resolve contractId via GraphQL if CHEDDAR_GQL_CONTRACT_QUERY is provided.
        Variables provided: symbol, strike (int), cp (CALL/PUT/C/P upper), expiration (string).
        The query should return an object with id/contractId in a predictable spot; we try to scan ints.
        """
        try:
            url = os.getenv('CHEDDAR_GQL_URL', '').strip()
            q = os.getenv('CHEDDAR_GQL_CONTRACT_QUERY', '').strip()
            op = os.getenv('CHEDDAR_GQL_CONTRACT_OPERATION', '').strip() or None
            if not (url and q):
                return None
            try:
                s_int = int(round(float(strike)))
            except Exception:
                s_int = None
            vars_obj = {
                'symbol': str(symbol or '').upper(),
                'strike': s_int if s_int is not None else strike,
                'cp': (str(cp or '').upper() if str(cp or '').upper() in ('C','P','CALL','PUT') else str(cp or '').upper()),
                'expiration': str(expiration or ''),
            }
            out = await self._gql_post(url, op, q, vars_obj)
            import json as _json
            # scan for integerish contractId
            def scan(o):
                if isinstance(o, dict):
                    for k, v in o.items():
                        if str(k).lower() in ('contractid','id') and isinstance(v, (int, float)):
                            return int(v)
                        r = scan(v)
                        if r is not None:
                            return r
                elif isinstance(o, list):
                    for it in o:
                        r = scan(it)
                        if r is not None:
                            return r
                return None
            cid = scan(out or {})
            return cid
        except Exception:
            return None

    async def resolve_trade_id(self, contract_id: Optional[int], flow: dict) -> Optional[str]:
        """Resolve tradeId for a flow by querying GraphQL trades list with a narrow time window.
        If CHEDDAR_GQL_TRADE_QUERY is not provided, try decoding recent optionsFeed trades raw payloads from network buffers.
        Variables for GQL path: contractId, date_from (YYYY-MM-DD), date_to (YYYY-MM-DD), side, price, size, premium.
        """
        try:
            url = os.getenv('CHEDDAR_GQL_URL', '').strip()
            q = os.getenv('CHEDDAR_GQL_TRADE_QUERY', '').strip()
            op = os.getenv('CHEDDAR_GQL_TRADE_OPERATION', '').strip() or None
            if url and q:
                import arrow as _ar
                nowd = _ar.utcnow().to('US/Eastern').format('YYYY-MM-DD') if hasattr(_ar, 'utcnow') else _ar.now().format('YYYY-MM-DD')
                vars_obj = {
                    'contractId': int(contract_id) if contract_id is not None else None,
                    'date_from': nowd,
                    'date_to': nowd,
                    'side': str(flow.get('side') or flow.get('bs') or ''),
                    'price': flow.get('fill_price'),
                    'size': flow.get('contracts'),
                    'premium': flow.get('premium'),
                }
                out = await self._gql_post(url, op, q, vars_obj)
                # scan for trade-like node with id
                def best_match(obj):
                    cand = None
                    def score(tr):
                        s = 0
                        try:
                            if vars_obj['price'] is not None and tr.get('price') is not None:
                                if abs(float(tr.get('price')) - float(vars_obj['price'])) <= 0.05 * (float(vars_obj['price']) or 1):
                                    s += 3
                            if vars_obj['size'] and tr.get('size'):
                                if int(tr.get('size')) == int(vars_obj['size']):
                                    s += 2
                            if vars_obj['premium'] and tr.get('premium'):
                                if int(tr.get('premium')) == int(vars_obj['premium']):
                                    s += 1
                        except Exception:
                            pass
                        return s
                    def visit(o):
                        nonlocal cand
                        if isinstance(o, dict):
                            if ('id' in o) and (isinstance(o.get('id'), str)):
                                if 'size' in o or 'price' in o or 'premium' in o:
                                    if (cand is None) or (score(o) > score(cand)):
                                        cand = o
                            for v in o.values():
                                visit(v)
                        elif isinstance(o, list):
                            for it in o:
                                visit(it)
                    visit(out or {})
                    return cand
                m = best_match(out)
                if m:
                    return (m or {}).get('id')
            # Fallback: try parse recent optionsFeed trades raw from network buffers
            try:
                import base64, json as _json, gzip, zlib
                buffers = list(self._net_json_buffers)[-30:][::-1]
                target = None
                for buf in buffers:
                    try:
                        d = _json.loads(buf)
                    except Exception:
                        continue
                    # find data.optionsFeed.trades.raw
                    try:
                        data = (d.get('data') or {})
                        of = (data.get('optionsFeed') or {})
                        trades = of.get('trades') or {}
                        raw = trades.get('raw')
                        if raw and isinstance(raw, str) and len(raw) > 8:
                            target = raw
                            break
                    except Exception:
                        continue
                if target:
                    try:
                        blob = base64.b64decode(target)
                        try:
                            txt = gzip.decompress(blob).decode('utf-8', 'ignore')
                        except Exception:
                            try:
                                txt = zlib.decompress(blob, -zlib.MAX_WBITS).decode('utf-8', 'ignore')
                            except Exception:
                                txt = blob.decode('utf-8', 'ignore')
                        arr = _json.loads(txt)
                        # arr is expected to be list of trades dicts
                        best = None
                        def score2(tr):
                            s = 0
                            try:
                                if contract_id is not None and int(tr.get('contractId') or -1) == int(contract_id):
                                    s += 3
                                fp = flow.get('fill_price')
                                tp = tr.get('price')
                                if fp is not None and tp is not None:
                                    if abs(float(tp) - float(fp)) <= 0.05 * (float(fp) or 1):
                                        s += 2
                                fs = flow.get('contracts')
                                ts = tr.get('size')
                                if fs and ts and int(fs) == int(ts):
                                    s += 2
                            except Exception:
                                pass
                            return s
                        for tr in (arr or []):
                            if not isinstance(tr, dict):
                                continue
                            if 'id' in tr and ('contractId' in tr or contract_id is None):
                                if (best is None) or (score2(tr) > score2(best)):
                                    best = tr
                        if best:
                            return str(best.get('id'))
                    except Exception:
                        pass
            except Exception:
                pass
            return None
        except Exception:
            return None

    def _resolve_contract_and_trade_from_feed(self, flow: dict) -> tuple:
        """Best-effort: parse recent optionsFeed trades.raw to infer (contractId, tradeId) for a given flow."""
        try:
            import base64, json as _json, gzip, zlib
            buffers = list(self._net_json_buffers)[-30:][::-1]
            target = None
            for buf in buffers:
                try:
                    d = _json.loads(buf)
                except Exception:
                    continue
                try:
                    data = (d.get('data') or {})
                    of = (data.get('optionsFeed') or {})
                    trades = of.get('trades') or {}
                    raw = trades.get('raw')
                    if raw and isinstance(raw, str) and len(raw) > 8:
                        target = raw
                        break
                except Exception:
                    continue
            if not target:
                return (None, None)
            blob = base64.b64decode(target)
            try:
                txt = gzip.decompress(blob).decode('utf-8', 'ignore')
            except Exception:
                try:
                    txt = zlib.decompress(blob, -zlib.MAX_WBITS).decode('utf-8', 'ignore')
                except Exception:
                    txt = blob.decode('utf-8', 'ignore')
            arr = _json.loads(txt)
            best = None
            def score2(tr):
                s = 0
                try:
                    fp = flow.get('fill_price')
                    tp = tr.get('price')
                    if fp is not None and tp is not None:
                        if abs(float(tp) - float(fp)) <= 0.05 * (float(fp) or 1):
                            s += 2
                    fs = flow.get('contracts')
                    ts = tr.get('size')
                    if fs and ts and int(fs) == int(ts):
                        s += 2
                    prem = flow.get('premium')
                    if prem and tr.get('premium'):
                        try:
                            if int(tr.get('premium')) == int(prem):
                                s += 1
                        except Exception:
                            pass
                except Exception:
                    pass
                return s
            for tr in (arr or []):
                if not isinstance(tr, dict):
                    continue
                if 'id' in tr:
                    if (best is None) or (score2(tr) > score2(best)):
                        best = tr
            if best:
                cid = best.get('contractId')
                try:
                    cid = int(cid) if cid is not None else None
                except Exception:
                    cid = None
                tid = best.get('id') if isinstance(best.get('id'), str) else None
                return (cid, tid)
            return (None, None)
        except Exception:
            return (None, None)

    async def find_row_index_by_fields(self, fields: Dict[str, str], max_scrolls: int = 40, nth: int = 0) -> int:
        """根据列字段精确匹配行。字段名示例：
        time,symbol,expiry,strike,cp,side,bs,spot,size,price,prem,type,vol,oi,conds
        值按字符串匹配（忽略大小写、去除 $,% 和逗号），可部分匹配。
        nth 表示第 n 个匹配（0 基）。
        """
        if not fields:
            return -1
        # 归一化字段名
        f_py: Dict[str, str] = { (k or '').strip().lower(): str(v or '').strip() for k,v in fields.items() if str(v or '').strip() }
        if not f_py:
            return -1
        try:
            # 循环滚动查找
            for _ in range(max_scrolls):
                idx = await self.page.evaluate(
                """
                (cfg) => {
                  function norm(x){ return String(x||'').toLowerCase().replace(/[$,%]/g,'').replace(/\s+/g,'').replace(/,/g,'').replace(/\./g,''); }
                  const want = {}; Object.keys(cfg||{}).forEach(k=> want[k.toLowerCase()] = norm(cfg[k]));
                  const headerCells=[...document.querySelectorAll('.ag-header-cell')];
                  const headers = headerCells.map(h=>({ id: h.getAttribute('col-id')||'', text: ((h.querySelector('.ag-header-cell-text')||h).textContent||'').trim().toLowerCase() }));
                  const textToCol = {}; headers.forEach(h=> textToCol[h.text]=h.id);
                  const known = {
                    time: ['time'],
                    symbol: ['symbol','tick','ticker'],
                    expiry: ['expiry','expiration','exp'],
                    strike: ['strike'],
                    cp: ['c/p','cp','call put','call/put'],
                    side: ['side'],
                    bs: ['b/s','bs','buy sell','buy/sell'],
                    spot: ['spot'],
                    size: ['size','qty','contracts'],
                    price: ['price'],
                    prem: ['prem','premium'],
                    type: ['type','order type','flow type'],
                    vol: ['vol','volume'],
                    oi: ['oi','open int','open interest'],
                    conds: ['conds','conditions']
                  };
                  function colIdFor(key){
                    const k = key.toLowerCase();
                    const direct = {
                      time:'time', symbol:'symbol', expiry:'expiry', strike:'strike', cp:'putCall', side:'side', bs:'buySell', spot:'spot', size:'size', price:'price', prem:'premium', type:'sweepBlockSplit', vol:'volume', oi:'openInt', conds:'conds'
                    };
                    if (direct[k]) return direct[k];
                    const cand = known[k]||[];
                    for (const c of cand){ if (textToCol[c]) return textToCol[c]; }
                    // fallback: try the key itself as header text
                    if (textToCol[k]) return textToCol[k];
                    return '';
                  }
                  // 需要匹配的列列表
                  const need = Object.keys(want);
                  const rows=[...document.querySelectorAll('.ag-center-cols-container .ag-row')];
                  let foundIdx = -1; let count = 0;
                  for (let rIdx=0; rIdx<rows.length; rIdx++){
                    const row = rows[rIdx];
                    let ok = true;
                    for (const key of need){
                      const colId = colIdFor(key);
                      if (!colId) { ok=false; break; }
                      const cell = row.querySelector(`.ag-cell[col-id=\"${colId}\"]`);
                      let text = norm(cell ? cell.textContent : '');
                      if (!text) {
                        // Fallback: use entire row text if specific cell not mounted
                        text = norm(row ? row.innerText : '');
                      }
                      if (!text || text.indexOf(want[key]) === -1) { ok=false; break; }
                    }
                    if (ok){
                      if (count === (cfg.__nth__||0)) { foundIdx = rIdx; break; }
                      count++;
                    }
                  }
                  return foundIdx;
                }
                """,
                { **f_py, "__nth__": int(nth if nth is not None else 0) }
                )
                if idx is not None and int(idx) >= 0:
                    return int(idx)
                # scroll down and keep searching
                try:
                    await self.page.evaluate("() => { const vp=document.querySelector('.ag-center-cols-viewport'); if(vp){ vp.scrollTop = vp.scrollTop + Math.max(300, vp.clientHeight||800); } }")
                except Exception:
                    break
                try:
                    await asyncio.sleep(0.25)
                except Exception:
                    break
            return -1
        except Exception:
            return -1

    async def watch(self, min_algo: float = 0.0, poll_seconds: float = 2.0, allowed_symbols: Optional[Set[str]] = None, out_path: Optional[Path] = None, dump_initial: bool = False, allowed_symbols_file: Optional[Path] = None, fetch_details: bool = False, details_out_path: Optional[Path] = None, scoring_enable: bool = False, scoring_filter_path: Optional[Path] = None, scoring_out_dir: Optional[Path] = None, flow_queue: Optional[asyncio.Queue] = None) -> None:
        """Watch the global options flow in real time and append new entries.
        - Seeds the 'seen' set from an initial DOM snapshot to avoid dumping the whole table.
        - Optionally dumps the initial snapshot (dump_initial=True).
        - Then, on each tick, pulls from network buffers; if empty, falls back to a quick DOM snapshot.
        - Applies optional symbol whitelist (static set and/or dynamic file) and min_algo filter.
        - If fetch_details=True, automatically open the matching row and capture its Order details.
        - If flow_queue is provided, push each accepted flow dict into the queue for downstream processing.
        """
        seen = set()
        out_fp = None
        # Detail capture controls
        try:
            init_fetch_details = (os.getenv('CHEDDAR_INIT_FETCH_DETAILS', '1').strip() == '1')
        except Exception:
            init_fetch_details = True
        try:
            details_scrolls = int(os.getenv('CHEDDAR_DETAILS_SCROLLS', '40'))
        except Exception:
            details_scrolls = 40
        try:
            retry_max = int(os.getenv('CHEDDAR_DETAILS_RETRY', '3'))
        except Exception:
            retry_max = 3
        try:
            retry_batch = int(os.getenv('CHEDDAR_DETAILS_RETRY_BATCH', '5'))
        except Exception:
            retry_batch = 5
        # simple retry queue: list of dicts {fields, attempts}
        details_retry: list = []
        try:
            if out_path:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_fp = out_path.open('a', encoding='utf-8')
            # webhook targets
            out_url_flow = (os.getenv("CHEDDAR_OUT_WEBHOOK_REALTIME", "").strip()
                            or os.getenv("OUT_WEBHOOK_REALTIME", "").strip()
                            or os.getenv("OUT_WEBHOOK", "").strip())
            out_token_flow = (os.getenv("CHEDDAR_OUT_TOKEN_REALTIME", "").strip()
                              or os.getenv("OUT_TOKEN_REALTIME", "").strip()
                              or os.getenv("OUT_TOKEN", "").strip() or None)
            # webhook for scored pass events (optional)
            out_url_scored = (os.getenv("CHEDDAR_OUT_WEBHOOK_SCORED", "").strip()
                              or os.getenv("OUT_WEBHOOK_SCORED", "").strip()
                              or "")
            out_token_scored = (os.getenv("CHEDDAR_OUT_TOKEN_SCORED", "").strip()
                                or os.getenv("OUT_TOKEN_SCORED", "").strip()
                                or None)
            # discord webhook for embeds on scored pass (optional)
            out_url_discord = (os.getenv("CHEDDAR_OUT_WEBHOOK_DISCORD", "").strip()
                               or os.getenv("OUT_WEBHOOK_DISCORD", "").strip()
                               or "")
            try:
                log(f"Webhooks configured: flow={'yes' if out_url_flow else 'no'}, scored={'yes' if out_url_scored else 'no'}, discord={'yes' if out_url_discord else 'no'}")
            except Exception:
                pass
            # dynamic whitelist file loader
            dyn_allow: Optional[Set[str]] = None
            dyn_path: Optional[Path] = allowed_symbols_file
            dyn_mtime = None
            if dyn_path and isinstance(dyn_path, Path):
                try:
                    from whitelist_store import load_whitelist
                    if dyn_path.exists():
                        dyn_allow = {s.strip().upper() for s in load_whitelist(dyn_path)}
                        dyn_mtime = dyn_path.stat().st_mtime
                    else:
                        dyn_allow = None
                except Exception:
                    dyn_allow = None
            # 1) Prime 'seen' with an initial DOM snapshot
            # scoring filter init
            score_cfg = None
            score_cfg_mtime = None
            from pathlib import Path as _P
            scoring_out_dir = scoring_out_dir or LOG_DIR
            score_out_all = (scoring_out_dir / 'score.cheddar.realtime.all.jsonl') if scoring_out_dir else None
            score_out_pass = (scoring_out_dir / 'score.cheddar.realtime.jsonl') if scoring_out_dir else None
            filtered_flow_path = (scoring_out_dir / 'flow.cheddar.filtered.jsonl') if scoring_out_dir else None
            discarded_flow_path = (scoring_out_dir / 'flow.cheddar.discarded.jsonl') if scoring_out_dir else None
            try:
                seed_rows = await self.extract_dom_options(max_items=1200)
            except Exception:
                seed_rows = []
            # If initial seed is empty, retry a few times with small waits and a page refresh
            if not seed_rows:
                for _ in range(3):
                    try:
                        await self.page.waitForTimeout(1500)
                    except Exception:
                        pass
                    try:
                        await self.goto_realtime(None, wait_timeout_ms=25000)
                    except Exception:
                        pass
                    try:
                        seed_rows = await self.extract_dom_options(max_items=1200)
                    except Exception:
                        seed_rows = []
                    if seed_rows:
                        break
            # If still empty, dump current HTML to help diagnose
            if not seed_rows:
                try:
                    p = LOG_DIR / 'cheddar-after-login.html'
                    html = await self.page.content()
                    p.write_text(html[:1500000], encoding='utf-8')
                    log(f"Saved post-login HTML -> {p}")
                except Exception:
                    pass
            # Optionally dump initial snapshot
            if dump_initial:
                for r in seed_rows:
                    try:
                        # symbol whitelist
                        if allowed_symbols is not None and (r.symbol or '').strip().upper() not in allowed_symbols:
                            continue
                        algo = r.algo_score
                        if not (algo == algo):  # NaN -> 100
                            algo = 100.0
                        if not (algo >= min_algo):
                            continue
                        log(f"CHEDDAR INITIAL >={min_algo}: {r}")
                        if out_fp:
                            try:
                                out_fp.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
                                out_fp.flush()
                            except Exception:
                                pass
                        if out_url_flow:
                            try:
                                flow_clean = asdict(r)
                                try:
                                    if not (flow_clean.get("algo_score") == flow_clean.get("algo_score")):
                                        flow_clean["algo_score"] = None
                                except Exception:
                                    pass
                                self._post_json(out_url_flow, {"type": "flow_entry", **flow_clean}, token=out_token_flow)
                            except Exception:
                                pass
                        # push to external queue if provided
                        try:
                            if flow_queue is not None:
                                await flow_queue.put(asdict(r))
                        except Exception:
                            pass
                        # If enabled, also try to fetch details during initial snapshot
                        details_obj = None
                        if fetch_details and init_fetch_details:
                            try:
                                fields = {
                                    'symbol': str(r.symbol),
                                    'strike': str(r.strike),
                                    'cp': str(r.cp),
                                }
                                idx = await self.find_row_index_by_fields(fields, max_scrolls=details_scrolls, nth=0)
                                if (idx is None) or (idx < 0):
                                    # queue for retry later
                                    details_retry.append({'fields': fields, 'attempts': 1})
                                else:
                                    det_path = details_out_path or (LOG_DIR / 'flow.cheddar.details-realtime.jsonl')
                                    details = await self.collect_details_for_row(idx)
                                    if details:
                                        details_obj = details
                                        try:
                                            with open(det_path, 'a', encoding='utf-8') as dfp:
                                                dfp.write(json.dumps(details, ensure_ascii=False) + "\n")
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                        # two-stage scoring pipeline
                        if scoring_enable:
                            try:
                                from option_scoring import build_option_input_from_sources, calculate_option_score
                                from score_filter import evaluate, load_config
                                flow_dict = asdict(r)
                                # ensure score config loaded
                                if scoring_filter_path and (score_cfg is None):
                                    try:
                                        from score_filter import load_config
                                        score_cfg = load_config(scoring_filter_path)
                                    except Exception:
                                        score_cfg = None
                                # Stage 1: flow-only prefilter
                                try:
                                    opt_input1 = build_option_input_from_sources(flow_dict, None)
                                    scr1 = calculate_option_score(opt_input1)
                                    res1 = evaluate(scr1, score_cfg) if score_cfg else None
                                    # write ALL scored (flow-only stage)
                                    if score_out_all:
                                        try:
                                            score_out_all.parent.mkdir(parents=True, exist_ok=True)
                                            scr1_out = dict(scr1) if isinstance(scr1, dict) else {}
                                            try:
                                                m1 = scr1.get('metrics') if isinstance(scr1, dict) else None
                                                if isinstance(m1, dict):
                                                    if 'oi_dates' in m1:
                                                        scr1_out['oi_dates'] = m1.get('oi_dates')
                                                    if 'oi_delta_series' in m1:
                                                        scr1_out['oi_delta_series'] = m1.get('oi_delta_series')
                                            except Exception:
                                                pass
                                            if res1 is not None:
                                                scr1_out = {**scr1_out, 'filter': res1}
                                            with open(score_out_all, 'a', encoding='utf-8') as sfp:
                                                sfp.write(json.dumps({**scr1_out, 'flow': flow_dict, 'stage': 'flow_only'}, ensure_ascii=False) + "\n")
                                        except Exception:
                                            pass
                                    passed1 = bool((res1 or {}).get('passed', True))
                                except Exception:
                                    passed1 = True
                                if not passed1:
                                    # mark discarded at prefilter stage
                                    try:
                                        if discarded_flow_path:
                                            with open(discarded_flow_path, 'a', encoding='utf-8') as dfp:
                                                dfp.write(json.dumps({'flow': flow_dict, 'stage': 'flow_only', 'reason': 'prefilter_failed'}, ensure_ascii=False) + "\n")
                                    except Exception:
                                        pass
                                    continue
                                # Stage 2: details fetch (only for prefilter pass)
                                details_obj2 = None
                                if fetch_details and init_fetch_details:
                                    try:
                                        api_first = (os.getenv('CHEDDAR_DETAILS_API_FIRST','0').strip() == '1') or (os.getenv('CHEDDAR_DETAILS_API_ONLY','0').strip() == '1')
                                        api_only = (os.getenv('CHEDDAR_DETAILS_API_ONLY','0').strip() == '1')
                                        details = None
                                        if api_first:
                                            details = await self.fetch_details_via_api(str(r.symbol), float(r.strike), str(r.cp), str(r.expiration))
                                        if details is None and not api_only:
                                            fields = {
                                                'symbol': str(r.symbol),
                                                'strike': str(r.strike),
                                                'cp': str(r.cp),
                                            }
                                            idx = await self.find_row_index_by_fields(fields, max_scrolls=details_scrolls, nth=0)
                                            if (idx is None) or (idx < 0):
                                                details_retry.append({'fields': fields, 'attempts': 1})
                                            else:
                                                det_path = details_out_path or (LOG_DIR / 'flow.cheddar.details-realtime.jsonl')
                                                details = await self.collect_details_for_row(idx)
                                        if details:
                                            details_obj2 = details
                                            try:
                                                det_path = details_out_path or (LOG_DIR / 'flow.cheddar.details-realtime.jsonl')
                                                with open(det_path, 'a', encoding='utf-8') as dfp:
                                                    dfp.write(json.dumps(details, ensure_ascii=False) + "\n")
                                            except Exception:
                                                pass
                                    except Exception:
                                        pass
                                # Stage 2 scoring (flow + details when available)
                                try:
                                    opt_input2 = build_option_input_from_sources(flow_dict, details_obj2)
                                    scr2 = calculate_option_score(opt_input2)
                                    res2 = evaluate(scr2, score_cfg) if score_cfg else None
                                    # write ALL scored (flow+details stage)
                                    if score_out_all:
                                        try:
                                            scr2_out = dict(scr2) if isinstance(scr2, dict) else {}
                                            try:
                                                m2 = scr2.get('metrics') if isinstance(scr2, dict) else None
                                                if isinstance(m2, dict):
                                                    if 'oi_dates' in m2:
                                                        scr2_out['oi_dates'] = m2.get('oi_dates')
                                                    if 'oi_delta_series' in m2:
                                                        scr2_out['oi_delta_series'] = m2.get('oi_delta_series')
                                            except Exception:
                                                pass
                                            if res2 is not None:
                                                scr2_out = {**scr2_out, 'filter': res2}
                                            with open(score_out_all, 'a', encoding='utf-8') as sfp:
                                                sfp.write(json.dumps({**scr2_out, 'flow': flow_dict, 'stage': 'flow+details'}, ensure_ascii=False) + "\n")
                                        except Exception:
                                            pass
                                    passed2 = bool((res2 or {}).get('passed', True))
                                except Exception:
                                    passed2 = True
                                if passed2:
                                    # write PASS score and filtered flow
                                    if score_out_pass:
                                        try:
                                            with open(score_out_pass, 'a', encoding='utf-8') as sfp2:
                                                sfp2.write(json.dumps({**(scr2_out if 'scr2_out' in locals() else dict(scr2)), 'flow': flow_dict}, ensure_ascii=False) + "\n")
                                        except Exception:
                                            pass
                                    if filtered_flow_path:
                                        try:
                                            with open(filtered_flow_path, 'a', encoding='utf-8') as ffp:
                                                ffp.write(json.dumps(flow_dict, ensure_ascii=False) + "\n")
                                        except Exception:
                                            pass
                                    # optional webhook push for scored pass events (initial snapshot)
                                    try:
                                        if out_url_scored:
                                            flow_clean = dict(flow_dict)
                                            try:
                                                if not (flow_clean.get("algo_score") == flow_clean.get("algo_score")):
                                                    flow_clean["algo_score"] = None
                                            except Exception:
                                                pass
                                            payload = {"type": "scored_pass", **(scr2_out if 'scr2_out' in locals() else dict(scr2)), "flow": flow_clean}
                                            self._post_json(out_url_scored, payload, token=out_token_scored)
                                        # Discord embed push (initial snapshot)
                                        if out_url_discord:
                                            try:
                                                log("Discord embed push (initial snapshot)")
                                                de = self._build_discord_embed(scr2_out if 'scr2_out' in locals() else dict(scr2), flow_clean)
                                                payload = de if (isinstance(de, dict) and ('embeds' in de or 'content' in de)) else {"embeds": [de]}
                                                self._post_json(out_url_discord, payload, token=None)
                                            except Exception:
                                                pass
                                    except Exception:
                                        pass
                                else:
                                    # mark discarded at final stage
                                    try:
                                        if discarded_flow_path:
                                            with open(discarded_flow_path, 'a', encoding='utf-8') as dfp:
                                                dfp.write(json.dumps({'flow': flow_dict, 'stage': 'flow+details', 'reason': 'postfilter_failed'}, ensure_ascii=False) + "\n")
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                    except Exception:
                        continue
            # Always add seeds to seen
            for r in seed_rows:
                try:
                    rid = f"{r.symbol}-{r.time}-{r.strike}-{r.side}"
                    seen.add(rid)
                except Exception:
                    continue
            log(f"Realtime watch primed with {len(seen)} existing rows")
            # 2) main loop
            tick = 0
            empty_dom_ticks = 0
            while True:
                await asyncio.sleep(poll_seconds)
                tick += 1
                # periodically reload dynamic whitelist
                try:
                    if dyn_path and dyn_path.exists():
                        mt = dyn_path.stat().st_mtime
                        if (dyn_mtime is None) or (mt > dyn_mtime):
                            from whitelist_store import load_whitelist
                            dyn_allow = {s.strip().upper() for s in load_whitelist(dyn_path)}
                            dyn_mtime = mt
                            log(f"Reloaded whitelist: {len(dyn_allow or [])} symbols")
                except Exception:
                    pass
                rows = self._parse_options_from_json_buffers()
                # Fallback every 3 ticks, or when network yields nothing
                if (not rows) or (tick % 3 == 0):
                    try:
                        dom_rows = await self.extract_dom_options(max_items=350)
                    except Exception:
                        dom_rows = []
                    rows = (rows or []) + (dom_rows or [])
                    # If rows remain empty for several ticks, try refreshing the realtime page
                    try:
                        if not rows:
                            empty_dom_ticks += 1
                            if empty_dom_ticks >= 5:
                                try:
                                    log("Empty DOM for 5 ticks; refreshing realtime page")
                                except Exception:
                                    pass
                                try:
                                    # Proactively clear any symbol/page filters before reloading
                                    await self.clear_symbol_filter()
                                except Exception:
                                    pass
                                try:
                                    await self.goto_realtime(None, wait_timeout_ms=25000)
                                except Exception:
                                    pass
                                # Dump small HTML snapshot for debugging if still empty next tick
                                try:
                                    html = await self.page.content()
                                    (LOG_DIR / 'cheddar-realtime-empty.html').write_text(html[:200000], encoding='utf-8')
                                except Exception:
                                    pass
                                empty_dom_ticks = 0
                        else:
                            empty_dom_ticks = 0
                    except Exception:
                        pass
                for r in rows:
                    rid = f"{r.symbol}-{r.time}-{r.strike}-{r.side}"
                    if rid in seen:
                        continue
                    # symbol whitelist (static set + dynamic file)
                    try:
                        sym = (r.symbol or '').strip().upper()
                        if allowed_symbols is not None and sym not in allowed_symbols:
                            continue
                        if dyn_allow is not None and sym not in dyn_allow:
                            continue
                    except Exception:
                        pass
                    # algo filter: if unknown score, treat as 100 to avoid drop; unless explicitly required
                    algo = r.algo_score
                    if not (algo == algo):  # NaN
                        algo = 100.0
                    if not (algo >= min_algo):
                        continue
                    seen.add(rid)
                    log(f"CHEDDAR NEW >={min_algo}: {r}")
                    # file
                    if out_fp:
                        try:
                            out_fp.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
                            out_fp.flush()
                        except Exception:
                            pass
                    # webhook
                    try:
                        if out_url_flow:
                            flow_clean = asdict(r)
                            try:
                                if not (flow_clean.get("algo_score") == flow_clean.get("algo_score")):
                                    flow_clean["algo_score"] = None
                            except Exception:
                                pass
                            self._post_json(out_url_flow, {"type": "flow_entry", **flow_clean}, token=out_token_flow)
                    except Exception:
                        pass
                    # push to external queue if provided
                    try:
                        if flow_queue is not None:
                            await flow_queue.put(asdict(r))
                    except Exception:
                        pass
                    # optional scoring + details + filter
                    # Load score filter config (hot reload)
                    if scoring_enable:
                        try:
                            if scoring_filter_path:
                                try:
                                    mt = scoring_filter_path.stat().st_mtime
                                    if (score_cfg is None) or (score_cfg_mtime is None) or (mt > score_cfg_mtime):
                                        from score_filter import load_config
                                        score_cfg = load_config(scoring_filter_path)
                                        score_cfg_mtime = mt
                                        log(f"Reloaded score filter config -> {scoring_filter_path}")
                                except Exception:
                                    pass
                            # Build input and compute score
                            from option_scoring import build_option_input_from_sources, calculate_option_score
                            flow_dict = asdict(r)
                            details_obj = None
                            if not fetch_details:
                                # If not fetching details in this run, we still try to proceed with flow only
                                details_obj = None
                            # If fetch_details, we try to extract now for this row (below)
                        except Exception:
                            pass
                    # stage 1: flow-only scoring prefilter
                    passed_stage1 = True
                    if scoring_enable:
                        try:
                            from option_scoring import build_option_input_from_sources, calculate_option_score
                            from score_filter import evaluate
                            flow_dict = asdict(r)
                            opt_input1 = build_option_input_from_sources(flow_dict, None)
                            scr1 = calculate_option_score(opt_input1)
                            res1 = evaluate(scr1, score_cfg) if score_cfg else None
                            # write ALL scored (flow-only stage)
                            try:
                                if score_out_all:
                                    scr1_out = dict(scr1) if isinstance(scr1, dict) else {}
                                    try:
                                        m1 = scr1.get('metrics') if isinstance(scr1, dict) else None
                                        if isinstance(m1, dict):
                                            if 'oi_dates' in m1:
                                                scr1_out['oi_dates'] = m1.get('oi_dates')
                                            if 'oi_delta_series' in m1:
                                                scr1_out['oi_delta_series'] = m1.get('oi_delta_series')
                                    except Exception:
                                        pass
                                    if res1 is not None:
                                        scr1_out = {**scr1_out, 'filter': res1}
                                    with open(score_out_all, 'a', encoding='utf-8') as sfp:
                                        sfp.write(json.dumps({**scr1_out, 'flow': flow_dict, 'stage': 'flow_only'}, ensure_ascii=False) + "\n")
                            except Exception:
                                pass
                            passed_stage1 = bool((res1 or {}).get('passed', True))
                        except Exception:
                            passed_stage1 = True
                        if not passed_stage1:
                            try:
                                if discarded_flow_path:
                                    with open(discarded_flow_path, 'a', encoding='utf-8') as dfp:
                                        dfp.write(json.dumps({'flow': flow_dict, 'stage': 'flow_only', 'reason': 'prefilter_failed'}, ensure_ascii=False) + "\n")
                            except Exception:
                                pass
                            continue
                    # process details only for preliminary-pass
                    if fetch_details and passed_stage1:
                        try:
                            api_first = (os.getenv('CHEDDAR_DETAILS_API_FIRST','0').strip() == '1') or (os.getenv('CHEDDAR_DETAILS_API_ONLY','0').strip() == '1')
                            api_only = (os.getenv('CHEDDAR_DETAILS_API_ONLY','0').strip() == '1')
                            details = None
                            if api_first:
                                details = await self.fetch_details_via_api(str(r.symbol), float(r.strike), str(r.cp), str(r.expiration))
                            idx = None
                            fields = {
                                'symbol': str(r.symbol),
                                'strike': str(r.strike),
                                'cp': str(r.cp),
                            }
                            if details is None and not api_only:
                                # 1) precise match
                                idx = await self.find_row_index_by_fields(fields, max_scrolls=details_scrolls, nth=0)
                                # 2) Fallback token search
                                if (idx is None) or (idx < 0):
                                    tokens = []
                                    try:
                                        tokens.append(str(r.symbol).upper())
                                    except Exception:
                                        pass
                                    try:
                                        cp_tok = str(r.cp).upper() if r.cp else ''
                                        if cp_tok:
                                            tokens.append(cp_tok)
                                    except Exception:
                                        pass
                                    try:
                                        s = r.strike
                                        s_int = int(round(float(s))) if s == s else None
                                        if s_int:
                                            tokens.append(str(s_int))
                                        else:
                                            tokens.append(str(s))
                                    except Exception:
                                        pass
                                    if tokens:
                                        idx = await self.find_row_index(tokens, max_scrolls=max(20, details_scrolls))
                                if idx is not None and idx >= 0:
                                    details = await self.collect_details_for_row(idx)
                            if details is None and api_first:
                                # try full details via API using auto-resolved IDs
                                try:
                                    auto = (os.getenv('CHEDDAR_AUTO_ID_RESOLVE','1').strip() == '1')
                                except Exception:
                                    auto = True
                                if auto:
                                    try:
                                        cid = await self.resolve_contract_id(str(r.symbol), float(r.strike), str(r.cp), str(r.expiration))
                                    except Exception:
                                        cid = None
                                tid = None
                                if cid is not None:
                                    try:
                                        tid = await self.resolve_trade_id(cid, asdict(r))
                                    except Exception:
                                        tid = None
                                # If still missing id(s), try to infer from recent optionsFeed raw payload
                                if (cid is None) or (tid is None):
                                    try:
                                        feed_cid, feed_tid = self._resolve_contract_and_trade_from_feed(asdict(r))
                                        if cid is None and feed_cid is not None:
                                            cid = feed_cid
                                        if tid is None and feed_tid is not None:
                                            tid = feed_tid
                                    except Exception:
                                        pass
                                # build details vars using resolved ids if available
                                url = os.getenv('CHEDDAR_GQL_URL', '').strip()
                                dq = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
                                dop = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
                                if url and dq and (cid is not None or tid is not None):
                                    vars_obj2 = {}
                                    try:
                                        import json as _json
                                        base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
                                        if base:
                                            j = _json.loads(base)
                                            if isinstance(j, dict):
                                                vars_obj2.update(j)
                                    except Exception:
                                        pass
                                    if cid is not None:
                                        vars_obj2.setdefault('contractId', int(cid))
                                        # common filter shape
                                        filt = vars_obj2.get('filterBy') or {}
                                        filt['contractId'] = int(cid)
                                        try:
                                            import arrow as _ar
                                            nowd = _ar.utcnow().to('US/Eastern').format('YYYY-MM-DD') if hasattr(_ar, 'utcnow') else _ar.now().format('YYYY-MM-DD')
                                        except Exception:
                                            nowd = None
                                        if nowd:
                                            filt.setdefault('date', {'gte': nowd, 'lte': nowd})
                                        vars_obj2['filterBy'] = filt
                                    if tid is not None:
                                        vars_obj2.setdefault('tradeId', tid)
                                    # Backoff retries for the details query
                                    details = None
                                    for i in range(3):
                                        api_out = await self._gql_post(url, dop, dq, vars_obj2)
                                        if isinstance(api_out, dict) and api_out:
                                            details = api_out
                                            break
                                        try:
                                            await asyncio.sleep(0.2 * (i + 1))
                                        except Exception:
                                            pass
                            if details:
                                det_path = details_out_path or (LOG_DIR / 'flow.cheddar.details-realtime.jsonl')
                                try:
                                    with open(det_path, 'a', encoding='utf-8') as dfp:
                                        dfp.write(json.dumps(details, ensure_ascii=False) + "\n")
                                except Exception:
                                    pass
                                if scoring_enable:
                                    details_obj = details
                            else:
                                # queue retry for this row
                                try:
                                    details_retry.append({'fields': fields, 'attempts': 1})
                                except Exception:
                                    pass
                        except Exception:
                            pass

                    # scoring + filter evaluate after details fetch (two-stage final)
                    if scoring_enable:
                        try:
                            from option_scoring import build_option_input_from_sources, calculate_option_score
                            from score_filter import evaluate
                            flow_dict = asdict(r)
                            opt_input2 = build_option_input_from_sources(flow_dict, details_obj)
                            scr2 = calculate_option_score(opt_input2)
                            res2 = evaluate(scr2, score_cfg) if score_cfg else None
                            # Write ALL scored (flow+details stage)
                            if score_out_all:
                                try:
                                    score_out_all.parent.mkdir(parents=True, exist_ok=True)
                                    scr2_out = dict(scr2) if isinstance(scr2, dict) else {}
                                    try:
                                        m2 = scr2.get('metrics') if isinstance(scr2, dict) else None
                                        if isinstance(m2, dict):
                                            if 'oi_dates' in m2:
                                                scr2_out['oi_dates'] = m2.get('oi_dates')
                                            if 'oi_delta_series' in m2:
                                                scr2_out['oi_delta_series'] = m2.get('oi_delta_series')
                                    except Exception:
                                        pass
                                    if res2 is not None:
                                        scr2_out = {**scr2_out, 'filter': res2}
                                    with open(score_out_all, 'a', encoding='utf-8') as sfp:
                                        sfp.write(json.dumps({**scr2_out, "flow": flow_dict, 'stage': 'flow+details'}, ensure_ascii=False) + "\n")
                                except Exception:
                                    pass
                            passed2 = bool((res2 or {}).get('passed', True))
                            if passed2:
                                # write PASS score and filtered flow
                                if score_out_pass:
                                    try:
                                        with open(score_out_pass, 'a', encoding='utf-8') as sfp2:
                                            sfp2.write(json.dumps({**scr2_out, "flow": flow_dict}, ensure_ascii=False) + "\n")
                                    except Exception:
                                        pass
                                if filtered_flow_path:
                                    try:
                                        with open(filtered_flow_path, 'a', encoding='utf-8') as ffp:
                                            ffp.write(json.dumps(flow_dict, ensure_ascii=False) + "\n")
                                    except Exception:
                                        pass
                                # optional webhook push for scored pass events (main loop)
                                try:
                                    if out_url_scored:
                                        flow_clean = dict(flow_dict)
                                        try:
                                            if not (flow_clean.get("algo_score") == flow_clean.get("algo_score")):
                                                flow_clean["algo_score"] = None
                                        except Exception:
                                            pass
                                        payload = {"type": "scored_pass", **scr2_out, "flow": flow_clean}
                                        self._post_json(out_url_scored, payload, token=out_token_scored)
                                    # Discord embed push (main loop)
                                    if out_url_discord:
                                        try:
                                            log("Discord embed push (main loop)")
                                            de = self._build_discord_embed(scr2_out, flow_clean)
                                            payload = de if (isinstance(de, dict) and ('embeds' in de or 'content' in de)) else {"embeds": [de]}
                                            self._post_json(out_url_discord, payload, token=None)
                                        except Exception:
                                            pass
                                except Exception:
                                    pass
                            else:
                                # mark discarded at final stage
                                try:
                                    if discarded_flow_path:
                                        with open(discarded_flow_path, 'a', encoding='utf-8') as dfp:
                                            dfp.write(json.dumps({'flow': flow_dict, 'stage': 'flow+details', 'reason': 'postfilter_failed'}, ensure_ascii=False) + "\n")
                                except Exception:
                                    pass
                        except Exception:
                            pass
        finally:
            try:
                if out_fp:
                    out_fp.close()
            except Exception:
                pass

    async def close(self):
        try:
            if self.page:
                await self.page.close()
        finally:
            if self.browser:
                await self.browser.close()
