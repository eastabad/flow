#!/usr/bin/env python3
import os
import sys
import asyncio
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional, Set

import arrow
from dotenv import load_dotenv
import re
import json
import base64
import threading
import queue
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError
from urllib.parse import urlparse, parse_qs
import html
import re

# pyppeteer lazily downloads Chromium on first run; allow some time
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
    side: str
    spot: float
    order_type: str
    premium: int
    algo_score: float = float("nan")
    contracts: int = 0
    fill_price: float = float("nan")
    volume: int = 0
    open_interest: int = 0


class Scraper:
    def __init__(self, email: str, password: str, headless: bool = True, allowed_symbols: Optional[Set[str]] = None):
        self.email = email
        self.password = password
        self.headless = headless
        self.browser = None
        self.page = None
        self._client = None
        self._net_json_buffers: List[str] = []
        self._net_urls: List[str] = []
        # If provided, only tickers in this set will be emitted in watch mode
        self.allowed_symbols: Optional[Set[str]] = set(allowed_symbols) if allowed_symbols else None

    async def _click_if_visible(self, selector: str, timeout: int = 2000):
        try:
            await self.page.waitForSelector(selector, {"timeout": timeout, "visible": True})
            await self.page.click(selector)
            return True
        except Exception:
            return False

    async def _close_popups(self):
        # Best-effort closes for common popups/toasts/modals/cookie banners
        selectors = [
            ".iziToast-close",
            ".iziModal-button-close",
            "button[aria-label='Close']",
            "button[aria-label='Dismiss']",
            "#onetrust-accept-btn-handler",
            "#truste-consent-button",
            "button.cookie-accept, .cookie-accept, .cookie__accept",
            "#am-flash .close, .am-flash .close",
        ]
        for sel in selectors:
            try:
                await self.page.evaluate(
                    "(s)=>{const el=document.querySelector(s); if(el){el.click();}}", sel
                )
            except Exception:
                pass
        # Click buttons by text content commonly used by the site (e.g., OK, GOT IT)
        try:
            await self.page.evaluate(
                """
                () => {
                    const clickByText = (text) => {
                        const txt = text.toLowerCase();
                        const candidates = Array.from(document.querySelectorAll('button, .button, input[type=button], input[type=submit], a.button'));
                        for (const b of candidates) {
                            const t = (b.innerText || b.value || '').trim().toLowerCase();
                            if (t.includes(txt)) { b.click(); return true; }
                        }
                        return false;
                    };
                    const closeByTextInModal = (label) => {
                        const nodes = Array.from(document.querySelectorAll('*')).filter(el => (el.innerText||'').toLowerCase().includes(label));
                        for (const n of nodes) {
                            const btns = n.querySelectorAll('button, .button, input[type=button], input[type=submit], a.button');
                            for (const b of Array.from(btns)) {
                                const t = (b.innerText || b.value || '').trim().toLowerCase();
                                if (t.includes('ok') || t.includes('got it') || t.includes('accept')) { b.click(); return true; }
                            }
                        }
                        return false;
                    };
                    clickByText('ok, got it') || clickByText('got it') || clickByText('ok');
                    closeByTextInModal('realtime option data agreement');
                    closeByTextInModal('terms of service');
                    closeByTextInModal('code of conduct');
                }
                """
            )
        except Exception:
            pass

    async def _find_table_frame(self) -> Optional[object]:
        # Try to locate a frame that contains the realtime table
        try:
            for fr in self.page.frames:
                try:
                    ok = await fr.evaluate(
                        "() => !!document.querySelector('#realtime-option-flow-table') || (Array.from(document.querySelectorAll('table thead th')).some(th => /ticker|realtime|option/i.test((th.innerText||'').toLowerCase())))"
                    )
                    if ok:
                        return fr
                except Exception:
                    continue
        except Exception:
            pass
        return None

    async def _ensure_dashboard_ready(self):
        # Ensure we are on dashboard and the realtime table has rows
        await self.page.goto("https://app.flowalgo.com/", {"waitUntil": "domcontentloaded"})
        await self._close_popups()

        # Try selecting the Option Flow tab if present
        await self._click_if_visible("#toggle-optionflow", timeout=2000)

        # Wait for flow items to appear, with retries
        for attempt in range(3):
            try:
                # Repeatedly try to dismiss popups while waiting
                for _ in range(3):
                    await self._close_popups()
                    await self.page.waitForTimeout(500)
                # Wait for the option flow component to render rows (div layout)
                await self.page.waitForFunction(
                    "() => Array.from(document.querySelectorAll('#optionflow .data-body .item.option-flow')).length > 0",
                    {"timeout": 60000}
                )
                return
            except Exception:
                if attempt == 0:
                    # Reload once
                    await self.page.reload({"waitUntil": "domcontentloaded"})
                else:
                    break
        # As a last resort, scroll to trigger lazy load (best effort)
        try:
            await self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await self.page.waitForTimeout(1500)
        except Exception:
            pass

    async def _extract_rows(self):
        return await self.page.evaluate(
            """
            () => {
                const items = Array.from(document.querySelectorAll('#optionflow .data-body .item.option-flow'));
                return items.map(item => {
                    const pick = (sel) => { const el = item.querySelector(sel); return el ? (el.textContent || '').trim() : ''; };
                    const attr = (name) => item.getAttribute(name) || '';
                    const timeEl = item.querySelector('.time');
                    const ts = timeEl ? (timeEl.getAttribute('data-time') || pick('.time span')) : '';
                    const cp = (() => {
                        const el = item.querySelector('.contract-type span span:first-child');
                        return el ? (el.textContent||'').trim() : '';
                    })();
                    const ordType = pick('.type span');
                    // Algo score: try aria-valuenow, then style width%, then tooltip title
                    let algo = '';
                    const mag = item.querySelector('.magnitude i');
                    if (mag) {
                        algo = mag.getAttribute('aria-valuenow') || '';
                        if (!algo) {
                            const style = mag.getAttribute('style') || '';
                            const m = style.match(/width\s*:\s*([0-9.]+)/i);
                            if (m) algo = m[1];
                        }
                        if (!algo) {
                            algo = mag.getAttribute('data-original-title') || '';
                        }
                    }
                    // Details text like "770 @ 9.55" and tooltip containing Vol/OI
                    const detEl = item.querySelector('.details span') || item.querySelector('.details');
                    const det = detEl ? (detEl.textContent||'').trim() : '';
                    const detTip = detEl ? ((detEl.getAttribute('data-original-title') || detEl.getAttribute('title') || '').trim()) : '';
                    // Fallback: try to guess from full row text (e.g., "770 @ 9.55")
                    let detGuess = '';
                    try {
                        const t = (item.innerText||'').replace(/\s+/g,' ').trim();
                        const m = t.match(/([0-9,]+)\s*@\s*([0-9]+(?:\.[0-9]+)?)/);
                        if (m) detGuess = m[0];
                    } catch(e) {}
                    return {
                        id: attr('data-flowid') || '',
                        time: ts,
                        ticker: attr('data-ticker') || pick('.ticker span'),
                        strike: pick('.strike span'),
                        exp: pick('.expiry span'),
                        cp: cp,
                        spot: pick('.ref span'),
                        type: ordType,
                        prem: pick('.premium span'),
                        algo: algo,
                        details: det,
                        details_tip: detTip,
                        details_guess: detGuess,
                    };
                });
            }
            """
        )

    async def watch(self, min_algo: float = 0.0, poll_seconds: float = 2.0, max_events: Optional[int] = None, out_path: Optional[Path] = None) -> None:
        await self._ensure_dashboard_ready()
        seen = set()
        # Prime seen set with current items
        try:
            rows = await self._extract_rows()
            for r in rows:
                rid = r.get('id') or f"{r.get('ticker','')}-{r.get('time','')}"
                seen.add(rid)
            # Optional: push current items once for testing
            if os.getenv("WATCH_PUSH_ALL_ON_START", "0").strip() == "1":
                for r in rows:
                    # Reuse the same emit logic by faking as new entries
                    rid = r.get('id') or f"{r.get('ticker','')}-{r.get('time','')}"
                    try:
                        # Emit only those meeting min_algo and symbol whitelist
                        sym_up = (r.get('ticker','') or '').strip().upper()
                        if self.allowed_symbols is not None and sym_up and sym_up not in self.allowed_symbols:
                            continue
                        # Emit only those meeting min_algo
                        def _to_float(s: str) -> float:
                            try:
                                s2 = (s or '').replace(',', '').replace('$', '').strip()
                                return float(s2) if s2 else float('nan')
                            except Exception:
                                return float('nan')
                        algo_val = _to_float(r.get('algo',''))
                        if not (algo_val >= min_algo):
                            continue
                        await asyncio.sleep(0)  # yield
                        # Minimal duplicate of emit path below
                        def _parse_prem(p: str) -> int:
                            try:
                                s = (p or '').replace(',', '').replace('$', '').strip()
                                m = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*([MKmk]?)', s)
                                if not m: return 0
                                val = float(m.group(1)); suf=(m.group(2) or '').upper()
                                if suf=='M': val*=1_000_000
                                elif suf=='K': val*=1_000
                                return int(val)
                            except Exception:
                                return 0
                        entry = OptionEntry(
                            symbol=r.get('ticker',''),
                            time=str(r.get('time','')),
                            expiration=r.get('exp',''),
                            strike=_to_float(r.get('strike','')),
                            side=r.get('cp',''),
                            spot=_to_float(r.get('spot','')),
                            order_type=r.get('type',''),
                            premium=_parse_prem(r.get('prem','')),
                            algo_score=algo_val,
                        )
                        log(f"INIT >= {min_algo}: {entry}")
                        # Output destinations
                        out_url_flow = (os.getenv("OUT_WEBHOOK_REALTIME", "").strip()
                                        or os.getenv("OUT_WEBHOOK", "").strip())
                        out_token_flow = (os.getenv("OUT_TOKEN_REALTIME", "").strip()
                                          or os.getenv("OUT_TOKEN", "").strip() or None)
                        if out_path:
                            with out_path.open('a', encoding='utf-8') as fp:
                                fp.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
                        if out_url_flow:
                            self._post_json(out_url_flow, {"type": "flow_entry", **asdict(entry)}, token=out_token_flow)
                    except Exception:
                        pass
        except Exception:
            pass
        out_fp = None
        # Optional DB writer for realtime flow entries
        db_conn = None
        try:
            if out_path:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_fp = out_path.open('a', encoding='utf-8')
            # Open DB if enabled
            try:
                if os.getenv('FLOW_DB_WRITE','1').strip() == '1':
                    from pool_db import ensure_db, add_flow_entry  # type: ignore
                    db_path = Path(os.getenv('FLOW_DB', os.getenv('POOL_DB', str(LOG_DIR / 'pool.db'))))
                    db_conn = ensure_db(db_path)
                else:
                    add_flow_entry = None  # type: ignore
            except Exception:
                add_flow_entry = None  # type: ignore
            count = 0
            while True:
                await self._close_popups()
                await asyncio.sleep(poll_seconds)
                try:
                    rows = await self._extract_rows()
                except Exception:
                    rows = []
                for r in rows:
                    rid = r.get('id') or f"{r.get('ticker','')}-{r.get('time','')}"
                    if rid in seen:
                        continue
                    # Symbol whitelist filter (if configured)
                    sym_up = (r.get('ticker','') or '').strip().upper()
                    if self.allowed_symbols is not None and sym_up and sym_up not in self.allowed_symbols:
                        continue
                    seen.add(rid)
                    # Build OptionEntry, filter by algo
                    def to_float_local(s: str) -> float:
                        try:
                            s2 = (s or '').replace(',', '').replace('$', '').strip()
                            if s2 == '':
                                return float('nan')
                            return float(s2)
                        except Exception:
                            return float('nan')
                    def parse_prem_local(p: str) -> int:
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
                    def parse_details_local(s: str):
                        try:
                            m = re.search(r'([0-9,]+)\s*@\s*([0-9]+(?:\.[0-9]+)?)', s or '')
                            if not m:
                                return 0, float('nan')
                            qty = int(m.group(1).replace(',', ''))
                            px = float(m.group(2))
                            return qty, px
                        except Exception:
                            return 0, float('nan')
                    def parse_vol_oi_local(s: str):
                        try:
                            text = (s or '').lower()
                            # Patterns like: "Vol: 279233  / OI: 11479" or "Day Volume 77,823 Open Interest 3,823"
                            vol = 0; oi = 0
                            m1 = re.search(r'vol\s*[:]?\s*([0-9,]+)', text, re.I)
                            if m1:
                                vol = int(m1.group(1).replace(',', ''))
                            else:
                                m1b = re.search(r'day\s*volume\s*([0-9,]+)', text, re.I)
                                if m1b:
                                    vol = int(m1b.group(1).replace(',', ''))
                            m2 = re.search(r'(oi|open\s*interest)\s*[:]?\s*([0-9,]+)', text, re.I)
                            if m2:
                                oi = int(m2.group(2).replace(',', ''))
                            return vol, oi
                        except Exception:
                            return 0, 0
                    algo_val = to_float_local(r.get('algo',''))
                    if not (algo_val >= min_algo):
                        continue
                    qty, px = parse_details_local(r.get('details',''))
                    if not (px == px):
                        # Fallback to guessed details or tooltip text
                        q2, p2 = parse_details_local(r.get('details_guess',''))
                        if p2 == p2:
                            qty, px = (q2 or qty), p2
                        else:
                            q3, p3 = parse_details_local(r.get('details_tip',''))
                            if p3 == p3:
                                qty, px = (q3 or qty), p3
                    vol, oi = parse_vol_oi_local(r.get('details_tip',''))
                    entry = OptionEntry(
                        symbol=r.get('ticker',''),
                        time=str(r.get('time','')),
                        expiration=r.get('exp',''),
                        strike=to_float_local(r.get('strike','')),
                        side=r.get('cp',''),
                        spot=to_float_local(r.get('spot','')),
                        order_type=r.get('type',''),
                        premium=parse_prem_local(r.get('prem','')),
                        algo_score=algo_val,
                        contracts=qty,
                        fill_price=px,
                        volume=vol,
                        open_interest=oi,
                    )
                    log(f"NEW >={min_algo}: {entry}")
                    # Emit to file
                    if out_fp:
                        try:
                            out_fp.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
                            out_fp.flush()
                        except Exception:
                            pass
                    # Write to DB if enabled
                    try:
                        if db_conn:
                            from pool_db import add_flow_entry  # type: ignore
                            add_flow_entry(db_conn, asdict(entry), source='flowalgo', when_iso=arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss[Z]'), day_override=arrow.utcnow().format('YYYY-MM-DD'))
                    except Exception:
                        pass
                    # Emit to webhook if configured (realtime endpoint)
                    try:
                        out_url_flow = (os.getenv("OUT_WEBHOOK_REALTIME", "").strip()
                                        or os.getenv("OUT_WEBHOOK", "").strip())
                        out_token_flow = (os.getenv("OUT_TOKEN_REALTIME", "").strip()
                                          or os.getenv("OUT_TOKEN", "").strip() or None)
                        if out_url_flow:
                            self._post_json(out_url_flow, {"type": "flow_entry", **asdict(entry)}, token=out_token_flow)
                    except Exception:
                        pass
                    count += 1
                    if max_events and count >= max_events:
                        return
        finally:
            try:
                if out_fp:
                    out_fp.close()
            except Exception:
                pass
            try:
                if db_conn:
                    db_conn.close()
            except Exception:
                pass

    async def _ensure_browser(self):
        if self.browser is None:
            log("Launching browser ... this may download Chromium on first run")
            # Prefer system Chrome/Chromium if available (macOS)
            exec_candidates = [
                os.getenv("CHROME_EXECUTABLE"),
                os.getenv("PUPPETEER_EXECUTABLE_PATH"),
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ]
            exec_path = next((p for p in exec_candidates if p and os.path.exists(p)), None)
            launch_kwargs = {
                "headless": self.headless,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--no-zygote",
                    "--window-size=1920,1080",
                ],
            }
            if exec_path:
                launch_kwargs["executablePath"] = exec_path
                log(f"Using system Chrome: {exec_path}")
            else:
                log("No system Chrome detected; using bundled Chromium from pyppeteer")

            self.browser = await launch(**launch_kwargs)
            self.page = await self.browser.newPage()
            self._client = self.page._client
            await self.page.setUserAgent(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
            await self.page.setViewport({"width": 1920, "height": 1080})

    def _post_json(self, url: str, payload: dict, token: Optional[str] = None, headers: Optional[dict] = None, timeout: float = 10.0) -> None:
        try:
            data = json.dumps(payload).encode('utf-8')
            req = urlrequest.Request(url, data=data, headers={"Content-Type": "application/json", **({} if headers is None else headers)})
            if token:
                req.add_header("X-Webhook-Token", token)
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
                _ = resp.read()
                try:
                    if 200 <= int(code or 0) < 300:
                        log(f"Webhook POST OK {code} -> {url}")
                    else:
                        log(f"Webhook POST non-2xx {code} -> {url}")
                except Exception:
                    pass
        except (URLError, HTTPError) as e:
            try:
                code = getattr(e, 'code', None)
                log(f"Webhook POST failed: {e} code={code}")
            except Exception:
                pass
        except Exception as e:
            try:
                log(f"Webhook POST exception: {e}")
            except Exception:
                pass

    async def _enable_network_tap(self):
        try:
            await self._client.send('Network.enable')
            # Capture JSON XHR/fetch bodies
            self._client.on('Network.responseReceived', lambda params: asyncio.ensure_future(self._on_response(params)))
            # Capture WebSocket frames
            self._client.on('Network.webSocketFrameReceived', lambda params: self._on_ws_frame(params))
            # Log request URLs (without query) for diagnostics
            self._client.on('Network.requestWillBeSent', lambda params: self._on_request(params))
        except Exception as e:
            log(f"Network tap setup failed: {e}")

    async def _on_response(self, params):
        try:
            req_id = params.get('requestId')
            res = params.get('response', {})
            mime = (res.get('mimeType') or '').lower()
            if 'json' not in mime:
                return
            body = await self._client.send('Network.getResponseBody', {'requestId': req_id})
            txt = body.get('body') or ''
            if txt:
                # Keep a bounded buffer
                self._net_json_buffers.append(txt[:200000])
                if len(self._net_json_buffers) > 50:
                    self._net_json_buffers.pop(0)
        except Exception:
            pass

    def _on_ws_frame(self, params):
        try:
            payload = params.get('response', {}).get('payloadData')
            if not payload:
                return
            # Heuristic: JSON messages only
            if payload.strip().startswith('{') or payload.strip().startswith('['):
                self._net_json_buffers.append(payload[:200000])
                if len(self._net_json_buffers) > 50:
                    self._net_json_buffers.pop(0)
        except Exception:
            pass

    def _on_request(self, params):
        try:
            req = params.get('request', {})
            url = req.get('url') or ''
            if not url:
                return
            # strip query params to avoid leaking tokens
            base = url.split('?')[0]
            self._net_urls.append(base)
            if len(self._net_urls) > 300:
                self._net_urls.pop(0)
        except Exception:
            pass

    async def login(self) -> None:
        await self._ensure_browser()
        await self._enable_network_tap()

        log("Goto login page ...")
        await self.page.goto("https://app.flowalgo.com/users/login", {"waitUntil": "domcontentloaded"})

        # Fill form using aMember fields
        log("Filling credentials ...")
        await self.page.waitForSelector("input[name=amember_login]", {"timeout": 60000})
        await self.page.type("input[name=amember_login]", self.email)
        await self.page.type("input[name=amember_pass]", self.password)
        await self.page.click("input[type=submit]")

        # Wait for navigation then go to dashboard root and await realtime table
        log("Waiting for post-login redirect ...")
        try:
            await self.page.waitForNavigation({"waitUntil": "networkidle2", "timeout": 20000})
        except Exception:
            pass
        # Ensure dashboard is ready (table with rows)
        log("Preparing dashboard ...")
        await self._ensure_dashboard_ready()

        # Basic sanity: ensure we're no longer on the login page
        url = self.page.url
        if "/users/login" in url:
            raise RuntimeError("Login seems to have failed; still on login page.")

        log(f"Logged in. Current URL: {url}")

    async def get_options(self) -> List[OptionEntry]:
        if not self.page:
            raise RuntimeError("Call login() first")

        # Make sure dashboard is ready before scraping
        await self._ensure_dashboard_ready()

        # Dump full HTML after login for inspection (truncated)
        try:
            html = await self.page.content()
            p = LOG_DIR / 'body.html'
            with p.open('w', encoding='utf-8') as fp:
                fp.write(html[:1500000])
            log(f"Saved body HTML to {p}")
        except Exception:
            pass

        # Debug: log counts before scraping (page + iframes)
        try:
            info = await self.page.evaluate(
                """
                () => {
                    const top = (() => {
                        const table = document.querySelector('#realtime-option-flow-table');
                        const trs = table ? table.querySelectorAll('tbody tr').length : -1;
                        const anyTrs = Array.from(document.querySelectorAll('table tbody tr')).length;
                        const headers = table ? Array.from(table.querySelectorAll('thead th')).map(th => (th.innerText||'').trim()) : [];
                        return { hasTable: !!table, trs, anyTrs, headers };
                    })();
                    const iframes = Array.from(document.querySelectorAll('iframe')).map((ifm, i) => {
                        try {
                            const doc = ifm.contentDocument;
                            if (!doc) return {i, error: 'no-doc'};
                            const table = doc.querySelector('#realtime-option-flow-table');
                            const trs = table ? table.querySelectorAll('tbody tr').length : -1;
                            const anyTrs = Array.from(doc.querySelectorAll('table tbody tr')).length;
                            const headers = table ? Array.from(table.querySelectorAll('thead th')).map(th => (th.innerText||'').trim()) : [];
                            return { i, hasTable: !!table, trs, anyTrs, headers };
                        } catch(e) { return {i, error: 'inaccessible'} }
                    });
                    return { top, iframes };
                }
                """
            )
            log(f"Top: present={info.get('top',{}).get('hasTable')} rows={info.get('top',{}).get('trs')} anyRows={info.get('top',{}).get('anyTrs')} headers={info.get('top',{}).get('headers')}")
            log(f"Iframes: {info.get('iframes')}")
        except Exception:
            pass
        # Evaluate DOM based on the current UI structure (div-based rows)
        log("Evaluating DOM for options ...")
        rows = await self.page.evaluate(
            """
            () => {
                const items = Array.from(document.querySelectorAll('#optionflow .data-body .item.option-flow'));
                return items.map(item => {
                    const pick = (sel) => { const el = item.querySelector(sel); return el ? (el.textContent || '').trim() : ''; };
                    const attr = (name) => item.getAttribute(name) || '';
                    const timeEl = item.querySelector('.time');
                    const ts = timeEl ? (timeEl.getAttribute('data-time') || pick('.time span')) : '';
                    const cp = (() => {
                        const el = item.querySelector('.contract-type span span:first-child');
                        return el ? (el.textContent||'').trim() : '';
                    })();
                    const ordType = pick('.type span');
                    // Algo score: try aria-valuenow, then style width%, then tooltip title
                    let algo = '';
                    const mag = item.querySelector('.magnitude i');
                    if (mag) {
                        algo = mag.getAttribute('aria-valuenow') || '';
                        if (!algo) {
                            const style = mag.getAttribute('style') || '';
                            const m = style.match(/width\s*:\s*([0-9.]+)/i);
                            if (m) algo = m[1];
                        }
                        if (!algo) {
                            algo = mag.getAttribute('data-original-title') || '';
                        }
                    }
                    const detEl = item.querySelector('.details span');
                    const det = detEl ? (detEl.textContent||'').trim() : '';
                    const detTip = detEl ? (detEl.getAttribute('data-original-title') || detEl.getAttribute('title') || '') : '';
                    return {
                        time: ts,
                        ticker: attr('data-ticker') || pick('.ticker span'),
                        strike: pick('.strike span'),
                        exp: pick('.expiry span'),
                        cp: cp,
                        spot: pick('.ref span'),
                        type: ordType,
                        prem: pick('.premium span'),
                        algo: algo,
                        details: det,
                        details_tip: detTip,
                    };
                });
            }
            """
        )

        def parse_expiry(exp: str) -> str:
            try:
                if len(exp) >= 3 and exp[2] == "/":
                    s = [int(x) for x in exp.split("/")]
                    ds = f"20{s[2]}-{s[0]:02}-{s[1]:02}"
                    return arrow.get(ds).format("YYYY-MM-DD")
                return arrow.get(exp).format("YYYY-MM-DD")
            except Exception:
                return arrow.utcnow().format("YYYY-MM-DD")

        def parse_premium(p: str) -> int:
            try:
                s = (p or "").replace(",", "").replace("$", "").strip()
                m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([MKmk]?)", s)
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

        def to_float(s: str) -> float:
            try:
                s2 = (s or "").replace(",", "").replace("$", "").strip()
                if s2 == "":
                    return float('nan')
                return float(s2)
            except Exception:
                return float('nan')

        def parse_details_str(s: str) -> (int, float):
            try:
                import re as _re
                m = _re.search(r"([0-9,]+)\s*@\s*([0-9]+(?:\.[0-9]+)?)", s or "")
                if not m:
                    return 0, float('nan')
                qty = int(m.group(1).replace(',', ''))
                px = float(m.group(2))
                return qty, px
            except Exception:
                return 0, float('nan')

        def is_today(time_str: str) -> bool:
            now = arrow.now()
            # Support epoch seconds if provided in data-time
            try:
                if time_str and time_str.isdigit() and len(time_str) >= 10:
                    option_time = arrow.get(int(time_str))
                    return now.date() == option_time.date() and now >= option_time
            except Exception:
                pass
            # Fallback to human time like "01:15 PM"
            for fmt in ["YYYY-MM-DD h:mm A", "YYYY-MM-DD hh:mm A", "YYYY-MM-DD H:mm", "YYYY-MM-DD HH:mm"]:
                try:
                    option_time = arrow.get(f"{now.format('YYYY-MM-DD')} {time_str}", fmt)
                    return now > option_time
                except Exception:
                    continue
            return True

        options: List[OptionEntry] = []
        for r in rows:
            try:
                if is_today(r.get('time', '')):
                    qty, px = parse_details_str(r.get('details', ''))
                    vol, oi = parse_details_str(r.get('details_tip', '')) if False else (0, float('nan'))
                    # parse volume/oi from tooltip text in Python side too (when available later in pipeline)
                    try:
                        import re as _re
                        tip = r.get('details_tip','') or ''
                        mv = _re.search(r"vol\s*[:]?\s*([0-9,]+)", tip, _re.I) or _re.search(r"day\s*volume\s*([0-9,]+)", tip, _re.I)
                        mo = _re.search(r"(oi|open\s*interest)\s*[:]?\s*([0-9,]+)", tip, _re.I)
                        vol = int((mv.group(1) if mv else '0').replace(',', ''))
                        oi = int((mo.group(2) if mo else '0').replace(',', ''))
                    except Exception:
                        vol = 0; oi = 0
                    options.append(
                        OptionEntry(
                            symbol=r.get('ticker', ''),
                            time=r.get('time', ''),
                            expiration=parse_expiry(r.get('exp', '')),
                            strike=to_float(r.get('strike', '')),
                            side=r.get('cp', ''),
                            spot=to_float(r.get('spot', '')),
                            order_type=r.get('type', ''),
                            premium=parse_premium(r.get('prem', '')),
                            algo_score=to_float(r.get('algo', '')),
                            contracts=qty,
                            fill_price=px,
                            volume=vol,
                            open_interest=oi,
                        )
                    )
            except Exception as e:
                log(f"failed to parse option: {e}")

        # If DOM extraction failed, try parse from captured network JSON
        if not options and self._net_json_buffers:
            log(f"Trying network JSON fallback (buffers={len(self._net_json_buffers)}) ...")
            for buf in list(self._net_json_buffers)[-10:]:
                try:
                    import json as _json
                    data = _json.loads(buf)
                except Exception:
                    continue
                # Heuristic: look for list of dicts with keys
                if isinstance(data, dict):
                    candidates = []
                    for k, v in data.items():
                        if isinstance(v, list) and v and isinstance(v[0], dict):
                            candidates.append(v)
                    if candidates:
                        data = max(candidates, key=lambda x: len(x))
                if isinstance(data, list):
                    for it in data:
                        if not isinstance(it, dict):
                            continue
                        ticker = it.get('ticker') or it.get('symbol') or it.get('sym')
                        strike_v = it.get('strike') or it.get('strk')
                        time_v = it.get('time') or it.get('t')
                        exp_v = it.get('exp') or it.get('expiry')
                        prem_v = it.get('premium') or it.get('prem')
                        side_v = it.get('cp') or it.get('side')
                        spot_v = it.get('spot') or it.get('ref')
                        type_v = it.get('type') or it.get('row_type')
                        if ticker and (strike_v is not None) and time_v:
                            try:
                                options.append(
                                    OptionEntry(
                                        symbol=str(ticker),
                                        time=str(time_v),
                                        expiration=parse_expiry(str(exp_v or '')),
                                        strike=to_float(str(strike_v)),
                                        side=str(side_v or ''),
                                        spot=to_float(str(spot_v or 'nan')),
                                        order_type=str(type_v or ''),
                                        premium=parse_premium(str(prem_v or '0')),
                                        algo_score=to_float(str(it.get('algo') or it.get('algo_score') or it.get('score') or '')),
                                    )
                                )
                            except Exception:
                                continue
                if options:
                    break

        # Save diagnostics for developer
        try:
            net_path = LOG_DIR / 'network-urls.txt'
            with net_path.open('w', encoding='utf-8') as fp:
                for u in self._net_urls[-200:]:
                    fp.write(u + '\n')
        except Exception:
            pass

        log(f"Parsed {len(options)} option entries")
        return options

    async def search_ticker(self, ticker: str, wait_timeout_ms: int = 15000) -> None:
        await self._ensure_dashboard_ready()
        sel = "input[placeholder*='Filter by ticker' i]"
        try:
            await self.page.waitForSelector(sel, {"timeout": 8000})
            # Clear and focus
            await self.page.evaluate("sel => { const el = document.querySelector(sel); if (el) { el.focus(); el.value=''; el.dispatchEvent(new Event('input',{bubbles:true})); }}", sel)
            await self.page.type(sel, ticker)
            await self.page.keyboard.press('Enter')
        except Exception:
            pass
        # Ensure filter actually applied: input value equals ticker and list mostly shows the ticker
        try:
            await self.page.waitForFunction(
                "ticker => {\n                  const inp = document.querySelector(\"input[placeholder*='Filter by ticker' i]\");\n                  const valOk = !!inp && ((inp.value||'').trim().toUpperCase()===ticker.toUpperCase());\n                  const items = Array.from(document.querySelectorAll('#optionflow .data-body .item.option-flow'));\n                  if (items.length===0) return false;\n                  let same=0;\n                  for (const it of items) {\n                    const t = (it.getAttribute('data-ticker')||'').trim().toUpperCase() || ((it.querySelector('.ticker span')||{}).textContent||'').trim().toUpperCase();\n                    if (t===ticker.toUpperCase()) same++;\n                  }\n                  const ratio = same / items.length;\n                  return valOk && (ratio>=0.8 || same>=3);\n                }",
                {"timeout": wait_timeout_ms}, ticker
            )
        except Exception:
            # Retry once: refocus, retype, enter
            try:
                await self.page.evaluate("sel => { const el = document.querySelector(sel); if (el) { el.focus(); el.value=''; el.dispatchEvent(new Event('input',{bubbles:true})); }}", sel)
                await self.page.type(sel, ticker)
                await self.page.keyboard.press('Enter')
                await self.page.waitForTimeout(800)
            except Exception:
                pass
        # Wait a bit for right panel (Darkpool) to refresh
        try:
            await self.page.waitForTimeout(1200)
        except Exception:
            pass

    async def screenshot_and_push(self, ticker: str, out_url: str, out_token: Optional[str] = None) -> None:
        shot = LOG_DIR / f"screenshot-{ticker}-{arrow.utcnow().format('YYYYMMDDTHHmmss')}.png"
        try:
            # Capture exactly the viewport (1920x1080)
            await self.page.screenshot({"path": str(shot), "fullPage": False})
            log(f"Screenshot saved: {shot}")
            b64 = ""
            try:
                with shot.open('rb') as fp:
                    b64 = base64.b64encode(fp.read()).decode('utf-8')
            except Exception:
                pass
            payload = {
                "type": "ticker_screenshot",
                "ticker": ticker,
                "time": arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss[Z]'),
                "screenshot_b64": b64,
                "path": str(shot),
            }
            self._post_json(out_url, payload, token=out_token)
            log(f"Sent screenshot for {ticker} -> {out_url}")
        except Exception as e:
            log(f"Failed screenshot push for {ticker}: {e}")

    async def collect_ticker_data(self, ticker: str, max_items: int = 50) -> dict:
        """Collect current page data and return ONLY rows for the specified ticker.
        这样即使前端过滤未生效，也不会误发综合视图的数据。
        """
        tk = (ticker or '').strip().upper()
        try:
            await self._ensure_dashboard_ready()
            rows = await self.page.evaluate(
                """
                () => {
                    const items = Array.from(document.querySelectorAll('#optionflow .data-body .item.option-flow'));
                    const pick = (el, sel) => { const n = el.querySelector(sel); return n ? (n.textContent||'').trim() : ''; };
                    const attr = (el, name) => el.getAttribute(name) || '';
                    return items.slice(0, 300).map(item => {
                        const timeEl = item.querySelector('.time');
                        const ts = timeEl ? (timeEl.getAttribute('data-time') || pick(item, '.time span')) : '';
                        const cpEl = item.querySelector('.contract-type span span:first-child');
                        const cp = cpEl ? (cpEl.textContent||'').trim() : '';
                        let algo = '';
                        const mag = item.querySelector('.magnitude i');
                        if (mag) {
                            algo = mag.getAttribute('aria-valuenow') || '';
                            if (!algo) {
                                const style = mag.getAttribute('style') || '';
                                const m = style.match(/width\s*:\s*([0-9.]+)/i);
                                if (m) algo = m[1];
                            }
                            if (!algo) algo = mag.getAttribute('data-original-title') || '';
                        }
                        const detEl = item.querySelector('.details span') || item.querySelector('.details');
                        const det = detEl ? (detEl.textContent||'').trim() : '';
const detTip = detEl ? ((detEl.getAttribute('data-original-title') || detEl.getAttribute('title') || '').trim()) : '';
                        return {
                            time: ts,
                            ticker: attr(item, 'data-ticker') || pick(item, '.ticker span'),
                            strike: pick(item, '.strike span'),
                            exp: pick(item, '.expiry span'),
                            cp: cp,
                            spot: pick(item, '.ref span'),
                            type: pick(item, '.type span'),
                            prem: pick(item, '.premium span'),
                            algo: algo,
                            details: det,
                            details_tip: detTip,
                        };
                    });
                }
                """
            )
        except Exception:
            rows = []
        # Only keep target ticker rows (as a safety net)
        rows = [r for r in (rows if isinstance(rows, list) else []) if str(r.get('ticker','')).strip().upper() == tk][:max_items]
        call_count = sum(1 for r in rows if str(r.get('cp','')).upper().startswith('C'))
        put_count = sum(1 for r in rows if str(r.get('cp','')).upper().startswith('P'))
        total = call_count + put_count
        summary = {
            'callCount': int(call_count),
            'putCount': int(put_count),
            'callPct': (float(call_count)/float(total)*100.0 if total>0 else 0.0),
            'putPct': (float(put_count)/float(total)*100.0 if total>0 else 0.0),
            'items': int(len(rows)),
        }
        try:
            dark_rows = await self.page.evaluate(
                """
                () => {
                    const panel = document.querySelector('#darkpool') || document.querySelector("[id*='darkpool']");
                    if (!panel) return [];
                    const items = Array.from(panel.querySelectorAll('.data-body .item'));
                    const pick = (el, sel) => { const n = el.querySelector(sel); return n ? (n.textContent||'').trim() : ''; };
                    const attr = (el, name) => el.getAttribute(name) || '';
                    return items.slice(0, 300).map(it => ({
                        time: pick(it, '.time span') || it.getAttribute('data-time') || '',
                        ticker: attr(it, 'data-ticker') || pick(it, '.ticker span'),
                        price: pick(it, '.price span') || pick(it, '.ref span'),
                        size: pick(it, '.size span') || pick(it, '.volume span'),
                        venue: pick(it, '.venue span') || pick(it, '.type span') || '',
                        raw: (it.innerText||'').replace(/\s+/g,' ').trim(),
                    }));
                }
                """
            )
        except Exception:
            dark_rows = []
        dark_rows = [d for d in (dark_rows if isinstance(dark_rows, list) else []) if str(d.get('ticker','')).strip().upper() == tk][:max_items]
        return {'summary': summary, 'optionFlow': rows, 'darkpool': dark_rows}

    async def scrape_tradingview_screener(self, cfg: dict) -> dict:
        """Open TradingView screener URL in a temporary tab, optionally set cookies/viewport,
        wait for page to be idle, then extract headers + rows from the main screener table/grid.
        Also optionally capture fullPage screenshot when cfg.options.fullPage is true.
        Returns a dict with {ok, headers, rows, symbols, screenshot_b64?} and also posts to webhook if configured.
        """
        url = str((cfg or {}).get('url') or '').strip()
        if not url:
            return {"ok": False, "error": "url required"}
        goto_opt = (cfg or {}).get('gotoOptions') or {}
        options = (cfg or {}).get('options') or {}
        viewport = (cfg or {}).get('viewport') or {}
        cookies = (cfg or {}).get('cookies') or []
        max_symbols = 0
        try:
            max_symbols = int(options.get('maxSymbols') or 0)
        except Exception:
            max_symbols = 0
        out_url = (os.getenv("OUT_WEBHOOK_TV", "").strip()
                   or os.getenv("OUT_WEBHOOK_PANEL", "").strip()
                   or os.getenv("OUT_WEBHOOK", "").strip())
        out_token = (os.getenv("OUT_TOKEN_TV", "").strip()
                     or os.getenv("OUT_TOKEN_PANEL", "").strip()
                     or os.getenv("OUT_TOKEN", "").strip() or None)
        page2 = None
        screenshot_b64 = ''
        try:
            if self.browser is None:
                await self._ensure_browser()
            page2 = await self.browser.newPage()
            # viewport
            try:
                if viewport and isinstance(viewport, dict):
                    vw = int(viewport.get('width') or 1920)
                    vh = int(viewport.get('height') or 1080)
                    await page2.setViewport({"width": vw, "height": vh})
            except Exception:
                pass
            # cookies
            try:
                let_env = False
                if cookies and isinstance(cookies, list):
                    # Ensure each cookie has at least name/value and domain or url
                    norm = []
                    for c in cookies:
                        if isinstance(c, dict) and c.get('name') and (c.get('value') is not None):
                            cc = {k: v for k, v in c.items() if k in ('name','value','domain','path','expires','httpOnly','secure','sameSite','url')}
                            # ensure domain/path/url for TradingView
                            if 'domain' in cc and 'path' not in cc:
                                cc['path'] = '/'
                            if 'url' not in cc:
                                cc['url'] = 'https://www.tradingview.com/'
                            norm.append(cc)
                    if norm:
                        await page2.setCookie(*norm)
                    else:
                        let_env = True
                else:
                    let_env = True
                # Fallback: if no cookies were supplied, read from environment
                if let_env:
                    env_cookies = []
                    s1 = os.getenv('TV_SESSIONID', '').strip()
                    s2 = os.getenv('TV_ECUID', '').strip()
                    s3 = os.getenv('TV_SESSIONID_SIGN', '').strip()
                    if s1:
                        env_cookies.append({"name": "sessionid", "value": s1, "url": "https://www.tradingview.com/", "path": "/"})
                    if s2:
                        env_cookies.append({"name": "tv_ecuid", "value": s2, "url": "https://www.tradingview.com/", "path": "/"})
                    if s3:
                        env_cookies.append({"name": "sessionid_sign", "value": s3, "url": "https://www.tradingview.com/", "path": "/"})
                    if env_cookies:
                        await page2.setCookie(*env_cookies)
                        log("TradingView cookies: using environment variables (TV_SESSIONID, TV_ECUID, TV_SESSIONID_SIGN)")
            except Exception:
                pass
            # goto
            try:
                wait_until = goto_opt.get('waitUntil') if isinstance(goto_opt, dict) else 'networkidle2'
                timeout = int(goto_opt.get('timeout') or 60000) if isinstance(goto_opt, dict) else 60000
            except Exception:
                wait_until = 'networkidle2'; timeout = 60000
            await page2.goto(url, {"waitUntil": wait_until, "timeout": timeout})
            # wait for screener grid/table to render
            try:
                await page2.waitForFunction("() => document.querySelector('thead tr, [data-row-index]') != null", {"timeout": 15000})
            except Exception:
                pass
            # brief extra wait for virtualized grid
            try:
                await page2.waitForTimeout(1200)
            except Exception:
                pass
            # extract headers/rows and best-effort symbols on-page (JS side first)
            result = await page2.evaluate(
                """
                () => {
                    const root = document.querySelector('[data-test="screener-content"]') || document.body;
                    let headers = [];
                    const thead = root.querySelector('thead');
                    if (thead) headers = Array.from(thead.querySelectorAll('th')).map(th => (th.innerText||'').trim());
                    let rows = [];
                    const tb = root.querySelector('tbody');
                    if (tb) {
                        rows = Array.from(tb.querySelectorAll('tr')).map(tr => {
                            const cells = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText||'').trim());
                            if (headers.length && headers.length===cells.length) {
                                const obj = {}; headers.forEach((h,i)=>obj[h||`col_${i}`]=cells[i]); return obj;
                            } else { return {cells}; }
                        });
                    } else {
                        const items = Array.from(root.querySelectorAll('[data-row-index]'));
                        rows = items.slice(0, 500).map(el => {
                            const cells = Array.from(el.querySelectorAll('[data-field]'));
                            const obj = {}; for (const c of cells) { const k=c.getAttribute('data-field')||''; const v=(c.innerText||'').trim(); if(k) obj[k]=v; }
                            if (!Object.keys(obj).length) obj.text = (el.innerText||'').trim();
                            return obj;
                        });
                    }
                    // Derive a symbols list directly in the page for higher fidelity
                    const headersLower = headers.map(h => (h||'').trim().toLowerCase());
                    const symIdx = (() => {
                        const cand = ['symbol','ticker','代码','代號','代号'];
                        for (const k of cand) { const i = headersLower.indexOf(k); if (i>=0) return i; } return -1;
                    })();
                    const seen = new Set();
                    const outSyms = [];
                    const tickerLike = (t) => {
                        if (!t) return '';
                        let s = String(t).trim();
                        // prefer NASDAQ:AAPL -> AAPL
                        const colon = s.lastIndexOf(':'); if (colon>0 && colon<s.length-1) s = s.slice(colon+1);
                        // take first token-like
                        const m = s.toUpperCase().match(/\b([A-Z][A-Z0-9.-]{0,7})\b/);
                        return m ? m[1] : '';
                    };
                    const tryAdd = (val) => { const sym = tickerLike(val); if (sym && !seen.has(sym)) { seen.add(sym); outSyms.push(sym); } };
                    if (tb && symIdx >= 0) {
                        for (const tr of Array.from(tb.querySelectorAll('tr'))) {
                            const tds = Array.from(tr.querySelectorAll('td'));
                            if (tds[symIdx]) {
                                // prefer link href
                                const a = tds[symIdx].querySelector('a[href*="/symbol/"] , a[href*="/symbols/"]');
                                if (a && a.getAttribute('href')) {
                                    tryAdd(a.getAttribute('href'));
                                } else {
                                    tryAdd(tds[symIdx].innerText||'');
                                }
                            }
                        }
                    } else {
                        const rowsEls = root.querySelectorAll('[data-row-index]');
                        if (rowsEls && rowsEls.length) {
                            for (const el of Array.from(rowsEls)) {
                                // prefer data-field cell keys
                                const nameCell = el.querySelector('[data-field="name"], [data-field="symbol"], [data-field="ticker"], [data-field="Symbol"], [data-field="Ticker"]');
                                if (nameCell) {
                                    const a = nameCell.querySelector('a[href*="/symbol/"], a[href*="/symbols/"]');
                                    if (a && a.getAttribute('href')) { tryAdd(a.getAttribute('href')); }
                                    tryAdd(nameCell.innerText||'');
                                    continue;
                                }
                                // fallback to any link
                                const a = el.querySelector('a[href*="/symbol/"], a[href*="/symbols/"]');
                                if (a && a.getAttribute('href')) { tryAdd(a.getAttribute('href')); continue; }
                                tryAdd(el.innerText||'');
                            }
                        }
                    }
                    return {headers, rows, symbols: outSyms};
                }
                """
            )
            # Optional: gently scroll to load more and retry symbol extraction if we have too few
            try:
                if isinstance(result, dict) and len(result.get('symbols') or []) < (max_symbols or 0):
                    await page2.evaluate("""
                        () => new Promise(resolve => {
                            const root = document.querySelector('[data-test="screener-content"]') || document.scrollingElement || document.body;
                            let y = 0; const step = 900; const max = 8; let n=0;
                            const timer = setInterval(()=>{ try { y += step; root.scrollTo(0, y); } catch(e){} n++; if(n>=max){ clearInterval(timer); resolve(); } }, 250);
                        })
                    """)
                    await page2.waitForTimeout(800)
                    more = await page2.evaluate("""
                        () => {
                            const root = document.querySelector('[data-test="screener-content"]') || document.body;
                            const tb = root.querySelector('tbody');
                            const headers = Array.from((root.querySelectorAll('thead th')||[])).map(th => (th.innerText||'').trim().toLowerCase());
                            const i = ['symbol','ticker'].map(k => headers.indexOf(k)).find(x => x>=0);
                            const out = new Set();
                            const add = (s) => { if(!s) return; const t = String(s).toUpperCase(); const m=t.match(/\b([A-Z][A-Z0-9.-]{0,7})\b/); if(m) out.add(m[1]); };
                            if (tb && i>=0) {
                                for (const tr of Array.from(tb.querySelectorAll('tr'))) {
                                    const tds = Array.from(tr.querySelectorAll('td'));
                                    if (tds[i]) { const a=tds[i].querySelector('a[href*="/symbol/"], a[href*="/symbols/"]'); if(a&&a.getAttribute('href')) add(a.getAttribute('href')); add(tds[i].innerText||''); }
                                }
                            } else {
                                const rowsEls = root.querySelectorAll('[data-row-index]');
                                for (const el of Array.from(rowsEls)) {
                                    const cell = el.querySelector('[data-field="name"], [data-field="symbol"], [data-field="ticker"]');
                                    if (cell) { const a=cell.querySelector('a[href*="/symbol/"], a[href*="/symbols/"]'); if(a&&a.getAttribute('href')) add(a.getAttribute('href')); add(cell.innerText||''); continue; }
                                    const a=el.querySelector('a[href*="/symbol/"], a[href*="/symbols/"]'); if(a&&a.getAttribute('href')) { add(a.getAttribute('href')); continue; }
                                    add(el.innerText||'');
                                }
                            }
                            return Array.from(out);
                        }
                    """)
                    try:
                        # merge
                        sy = list(dict.fromkeys(list((result.get('symbols') or [])) + list(more or [])))
                        result['symbols'] = sy
                    except Exception:
                        pass
            except Exception:
                pass
            # screenshot if requested
            try:
                if options and options.get('fullPage'):
                    shot = LOG_DIR / f"tv-screener-{arrow.utcnow().format('YYYYMMDDTHHmmss')}.png"
                    await page2.screenshot({"path": str(shot), "fullPage": True})
                    try:
                        with open(shot, 'rb') as fp:
                            import base64 as _b64
                            screenshot_b64 = _b64.b64encode(fp.read()).decode('utf-8')
                    except Exception:
                        pass
            except Exception:
                pass
            # Assemble payload and also derive symbols from rows on Python side as an extra safety
            headers_list = (result.get('headers') if isinstance(result, dict) else []) or []
            rows_list = (result.get('rows') if isinstance(result, dict) else []) or []
            symbols_js = (result.get('symbols') if isinstance(result, dict) else []) or []
            # Python-side symbol derivation
            def _ticker_like(val: str) -> str:
                try:
                    s = str(val or '').strip().upper()
                    if ':' in s:
                        s = s.split(':')[-1]
                    import re as _re
                    m = _re.search(r"\b([A-Z][A-Z0-9.-]{0,7})\b", s)
                    return m.group(1) if m else ''
                except Exception:
                    return ''
            syms_from_rows: list = []
            try:
                lower_headers = [str(h or '').strip().lower() for h in headers_list]
                sym_idx = -1
                for k in ['symbol','ticker','代码','代號','代号']:
                    if k in lower_headers:
                        sym_idx = lower_headers.index(k)
                        break
                for row in rows_list:
                    if isinstance(row, dict) and 'cells' in row and isinstance(row['cells'], list) and sym_idx >= 0:
                        v = row['cells'][sym_idx] if sym_idx < len(row['cells']) else ''
                        t = _ticker_like(v)
                        if t: syms_from_rows.append(t)
                    elif isinstance(row, dict):
                        # try keys
                        for key in list(row.keys()):
                            if str(key).strip().lower() in {'symbol','ticker'}:
                                t = _ticker_like(row.get(key))
                                if t: syms_from_rows.append(t)
                                break
                        else:
                            # maybe name contains "AAPL Apple Inc"
                            name_v = row.get('name') or row.get('Name') or row.get('名称') or row.get('股票')
                            if name_v:
                                t = _ticker_like(name_v)
                                if t: syms_from_rows.append(t)
            except Exception:
                pass
            # Deduplicate and apply optional max_symbols
            def _unique_keep_order(seq):
                seen=set(); out=[]
                for x in seq:
                    if x and x not in seen:
                        seen.add(x); out.append(x)
                return out
            symbols = _unique_keep_order(list(symbols_js) + syms_from_rows)
            if max_symbols and len(symbols) > max_symbols:
                symbols = symbols[:max_symbols]
            payload = {
                "type": "tv_screener",
                "url": url,
                "time": arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss[Z]'),
                "headers": headers_list,
                "rows": rows_list,
                "symbols": symbols,
            }
            if screenshot_b64:
                payload["screenshot_b64"] = screenshot_b64
            if out_url:
                self._post_json(out_url, payload, token=out_token)
            return {"ok": True, **payload}
        except Exception as e:
            try:
                log(f"TV screener scrape failed: {e}")
            except Exception:
                pass
            return {"ok": False, "error": str(e)}
        finally:
            try:
                if page2:
                    await page2.close()
            except Exception:
                pass

    async def clear_search_and_filters(self) -> None:
        """Clear the ticker search box and any applied filters so realtime watch is not impacted.
        Best-effort and safe to call even if elements are absent.
        """
        try:
            # Clear common search inputs (try multiple selectors)
            selectors = [
                "input[placeholder*='Filter by ticker' i]",
                "input[placeholder*='filter by' i]",
                "input[placeholder*='search' i]",
                "input[type='text'][aria-label*='search' i]",
            ]
            for sel in selectors:
                try:
                    await self.page.evaluate(
                        "(s)=>{const el=document.querySelector(s); if(el){el.focus(); el.value=''; el.dispatchEvent(new Event('input',{bubbles:true}));}}",
                        sel,
                    )
                except Exception:
                    pass
            # Click any visible "Clear" button near filters
            try:
                await self.page.evaluate(
                    """
                    () => {
                        const els = Array.from(document.querySelectorAll('button, a'));
                        for (const el of els) {
                            const t = (el.innerText||'').trim().toLowerCase();
                            if (t === 'clear' || t.startsWith('clear')) { el.click(); }
                        }
                    }
                    """
                )
            except Exception:
                pass
            # Wait for filters to disappear (best effort)
            try:
                await self.page.waitForFunction(
                    "() => !document.body.innerText.toLowerCase().includes('filters applied')",
                    {"timeout": 3000},
                )
            except Exception:
                pass
            # Small delay to let the realtime list repopulate
            await self.page.waitForTimeout(400)
        except Exception:
            pass

    async def close(self):
        try:
            if self.page:
                await self.page.close()
        finally:
            if self.browser:
                await self.browser.close()


class _TickerReceiver(BaseHTTPRequestHandler):
    queue_ref: Optional[queue.Queue] = None
    _agent_cached = None  # LangChain agent cache
    _db_cached_uri = None

    def _post_json(self, url: str, payload: dict, token: Optional[str] = None, timeout: float = 10.0) -> Optional[int]:
        try:
            data = json.dumps(payload).encode('utf-8')
            req = urlrequest.Request(url, data=data, headers={"Content-Type": "application/json"})
            if token:
                req.add_header("X-Webhook-Token", token)
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
                _ = resp.read()
                try:
                    log(f"TV callback POST {code} -> {url}")
                except Exception:
                    pass
                return int(code or 0)
        except Exception as e:
            try:
                log(f"TV callback POST failed: {e} -> {url}")
            except Exception:
                pass
            return None

    def _extract_tickers_from_text(self, text: str) -> List[str]:
        text = (text or '').upper()
        # common bullet separators
        lines = re.split(r"[\n\r]+", text)
        out: List[str] = []
        for ln in lines:
            # pick first token that looks like a ticker
            m = re.search(r"\b([A-Z][A-Z0-9.-]{0,7})\b", ln)
            if m:
                out.append(m.group(1))
        return out

    def _extract_tickers_from_payload(self, obj) -> List[str]:
        # Prefer explicit field
        out: List[str] = []
        try:
            if isinstance(obj, dict):
                if 'tickers' in obj and isinstance(obj['tickers'], list):
                    out.extend([str(t).strip().upper() for t in obj['tickers'] if str(t).strip()])
                if 'ticker' in obj and isinstance(obj['ticker'], str):
                    out.append(obj['ticker'].strip().upper())
                if 'symbol' in obj and isinstance(obj['symbol'], str):
                    out.append(obj['symbol'].strip().upper())
                # Gemini-like structure
                if not out and 'content' in obj:
                    parts = obj.get('content', {}).get('parts', [])
                    for p in parts:
                        t = (p.get('text') or '') if isinstance(p, dict) else ''
                        out.extend(self._extract_tickers_from_text(t))
            elif isinstance(obj, list):
                for it in obj:
                    out.extend(self._extract_tickers_from_payload(it))
        except Exception:
            pass
        # de-dup while preserving order
        seen = set()
        uniq = []
        for t in out:
            if t and t not in seen:
                seen.add(t)
                uniq.append(t)
        return uniq

    def _derive_batch_info(self, list_date_opt: Optional[str]) -> (str, str, str):
        """Return (list_date, batch_id, slot_code) derived from current local time
        if batchId not provided by client. Slots: 09:15 (01), 10:15 (02), 13:00 (03), 14:00 (04).
        We pick the slot with the minimal absolute difference within 60 minutes; otherwise fall back to 00.
        """
        now_local = arrow.now()
        list_date = (list_date_opt or now_local.format('YYYY-MM-DD'))
        # Minutes-of-day for now
        mod = now_local.hour * 60 + now_local.minute
        slots = [
            (9*60+15, '01'),
            (10*60+15, '02'),
            (13*60+0, '03'),
            (14*60+0, '04'),
        ]
        best = min(slots, key=lambda s: abs(s[0]-mod))
        if abs(best[0]-mod) <= 60:
            slot_code = best[1]
        else:
            slot_code = '00'
        batch_id = f"{list_date.replace('-','')}-{slot_code}"
        return list_date, batch_id, slot_code

    def _render_ask_page(self, q: str) -> str:
        title = 'Ask / 自然语言查询'
        q_safe = html.escape(q or '')
        body = ''
        if (q or '').strip():
            res = self._handle_ask(q, want_html=True)
            if res.get('ok'):
                body += '<h2>结果</h2>'
                if 'top10d' in res:
                    body += '<h3>近N天Top</h3>'
                    body += '<table border="1" cellspacing="0" cellpadding="4"><tr><th>#</th><th>ticker</th><th>hits</th><th>days</th></tr>'
                    for i, row in enumerate(res.get('top10d', []), start=1):
                        body += f"<tr><td>{i}</td><td>{html.escape(str(row.get('ticker')))}</td><td>{int(row.get('hits',0))}</td><td>{int(row.get('days',0))}</td></tr>"
                    body += '</table>'
                if 'todayTop' in res:
                    body += '<h3>今天前Top</h3>'
                    body += '<table border="1" cellspacing="0" cellpadding="4"><tr><th>#</th><th>ticker</th><th>hits</th></tr>'
                    for i, row in enumerate(res.get('todayTop', []), start=1):
                        body += f"<tr><td>{i}</td><td>{html.escape(str(row.get('ticker')))}</td><td>{int(row.get('hits',0))}</td></tr>"
                    body += '</table>'
                if 'analysis' in res:
                    body += '<h3>分析</h3>'
                    body += f"<pre>{html.escape(json.dumps(res.get('analysis'), ensure_ascii=False, indent=2))}</pre>"
                if 'answer' in res:
                    body += '<h3>总结</h3>'
                    body += f"<div style='white-space:pre-wrap'>{html.escape(str(res.get('answer') or ''))}</div>"
                if 'sql' in res:
                    body += '<h3>SQL</h3>'
                    body += f"<pre>{html.escape(str(res.get('sql') or ''))}</pre>"
            else:
                body += f"<div style='color:red'>查询失败：{html.escape(str(res.get('error') or 'unknown'))}</div>"
        return f"""
<!DOCTYPE html>
<html lang=\"zh-CN\">
<head>
<meta charset=\"utf-8\"/>
<title>{html.escape(title)}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, 'Noto Sans', 'PingFang SC', 'Hiragino Sans GB', sans-serif; margin: 20px; }}
input[type=text] {{ width: 560px; padding: 8px; }}
button {{ padding: 8px 14px; }}
</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
<form method=\"GET\" action=\"/ask\">
  <input type=\"text\" name=\"q\" placeholder=\"例如：近10天Top50；今天前10名；对比 NVDA, TSLA 近7天\" value=\"{q_safe}\"/>
  <button type=\"submit\">查询</button>
  <a href=\"/tv/stats\" style=\"margin-left:10px\">查看API</a>
</form>
{body}
</body>
</html>
"""

    def _handle_ask(self, q: str, want_html: bool = False) -> dict:
        q = (q or '').strip()
        if not q:
            return {"ok": True, "answer": "请输入你的问题，例如：近10天Top50 / 今天前10名 / NVDA, TSLA 近7天"}
        try:
            rb = self._answer_rule_based(q)
            if rb.get('ok') and (rb.get('top10d') or rb.get('todayTop') or rb.get('analysis')):
                return rb
        except Exception:
            pass
        try:
            if os.getenv('ASK_ENABLE_AGENT', '1').strip() == '1' and (os.getenv('OPENAI_API_KEY') or '').strip():
                agent = self._get_sql_agent()
                if agent is not None:
                    prompt = (
                        "你是一个只读SQLite分析助手。严格使用SELECT查询，禁止任何写操作、建表、建视图。"
                        "尽量在查询中加入 LIMIT 以限制结果行数（默认200）。问题：" + q
                    )
                    try:
                        out = agent.invoke({"input": prompt})
                        answer_text = ''
                        try:
                            answer_text = str(out.get('output') or '')
                        except Exception:
                            answer_text = str(out)
                        return {"ok": True, "answer": answer_text, "method": "agent"}
                    except Exception as e:
                        return {"ok": False, "error": f"Agent执行失败: {e}"}
        except Exception as e:
            return {"ok": False, "error": f"Agent初始化失败: {e}"}
        return {"ok": False, "error": "无法识别问题，且未启用/配置AI代理（请设置 OPENAI_API_KEY 或启用规则查询）"}

    def _answer_rule_based(self, q: str) -> dict:
        import re as _re
        from pool_db import ensure_db, top_stats, utc_today_str
        try:
            from pool_db import today_top, analyze_tickers
        except Exception:
            today_top = None  # type: ignore
            analyze_tickers = None  # type: ignore
        db_path = Path(os.getenv('POOL_DB', str(LOG_DIR / 'pool.db')))
        conn = ensure_db(db_path)
        txt = q.replace('，', ',').replace('；',';').replace('、', ',').strip()
        m = _re.search(r"今天.*?(?:前|TOP)?\s*(\d+)(?:名|个)?", txt, _re.I)
        if m:
            n = int(m.group(1) or '10')
            rows = []
            if today_top:
                rows = today_top(conn, day=None, limit=n)  # type: ignore
            else:
                d = arrow.now().format('YYYY-MM-DD')
                cur = conn.execute(
                    """
                    SELECT ticker, COUNT(1) AS hits
                    FROM ocr_observation
                    WHERE day = ?
                    GROUP BY ticker
                    ORDER BY hits DESC, ticker ASC
                    LIMIT ?
                    """,
                    (d, n),
                )
                rows = cur.fetchall()
            return {"ok": True, "todayTop": [{"ticker": t, "hits": int(h or 0)} for (t,h) in rows], "method": "rule"}
        m = _re.search(r"近\s*(\d+)\s*天.*?TOP\s*(\d+)", txt, _re.I)
        if m:
            days = int(m.group(1) or '10'); limit = int(m.group(2) or '50')
            rows = top_stats(conn, days=days, limit=limit)
            return {"ok": True, "top10d": [{"ticker": t, "hits": int(h or 0), "days": int(d or 0)} for (t,h,d) in rows], "method": "rule"}
        m = _re.search(r"(?:(?:对比|比较)\s*)?([A-Z0-9.,\-\s]+)\s*近\s*(\d+)\s*天", txt, _re.I)
        if m and analyze_tickers:
            syms = [s.strip().upper() for s in _re.split(r"[\s,]+", m.group(1)) if s.strip()]
            days = int(m.group(2) or '10')
            stats = analyze_tickers(conn, syms, ref_day=arrow.now().format('YYYY-MM-DD'), window_days=days)  # type: ignore
            return {"ok": True, "analysis": stats, "method": "rule"}
        if txt.strip() in {"近10天TOP50", "近10天Top50", "近十天Top50", "近10天top50"}:
            rows = top_stats(conn, days=10, limit=50)
            return {"ok": True, "top10d": [{"ticker": t, "hits": int(h or 0), "days": int(d or 0)} for (t,h,d) in rows], "method": "rule"}
        if txt.strip() in {"今天前10名", "今天Top10", "今日前10名", "今日Top10"}:
            rows = []
            if today_top:
                rows = today_top(conn, day=None, limit=10)  # type: ignore
            else:
                d = arrow.now().format('YYYY-MM-DD')
                cur = conn.execute(
                    """
                    SELECT ticker, COUNT(1) AS hits
                    FROM ocr_observation
                    WHERE day = ?
                    GROUP BY ticker
                    ORDER BY hits DESC, ticker ASC
                    LIMIT 10
                    """,
                    (d,),
                )
                rows = cur.fetchall()
            return {"ok": True, "todayTop": [{"ticker": t, "hits": int(h or 0)} for (t,h) in rows], "method": "rule"}
        return {"ok": True, "answer": "未匹配到规则，尝试AI代理（如已启用）", "method": "rule"}

    def _get_sql_agent(self):
        try:
            db_path = Path(os.getenv('POOL_DB', str(LOG_DIR / 'pool.db'))).resolve()
            sqlite_uri = f"sqlite+pysqlite:///file:{db_path}?mode=ro&uri=true"
            if (self._agent_cached is not None) and (self._db_cached_uri == sqlite_uri):
                return self._agent_cached
            try:
                from sqlalchemy import create_engine
            except Exception as e:
                log(f"SQLAlchemy import failed: {e}")
                return None
            try:
                from langchain_openai import ChatOpenAI
                from langchain_community.utilities.sql_database import SQLDatabase
                from langchain.agents.agent_toolkits import create_sql_agent
            except Exception as e:
                log(f"LangChain imports failed: {e}")
                return None
            try:
                engine = create_engine(sqlite_uri, pool_pre_ping=True)
            except Exception:
                engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            db = SQLDatabase(engine)
            model = os.getenv('ASK_OPENAI_MODEL', 'gpt-4o-mini')
            temperature = float(os.getenv('ASK_TEMPERATURE', '0'))
            llm = ChatOpenAI(model=model, temperature=temperature)
            agent = create_sql_agent(llm, db=db, verbose=False)
            self._agent_cached = agent
            self._db_cached_uri = sqlite_uri
            return agent
        except Exception as e:
            try:
                log(f"Agent init failed: {e}")
            except Exception:
                pass
            return None

    def do_GET(self):
        try:
            p = str(getattr(self, 'path', '/') or '/')
            if p.startswith('/tv/stats'):
                try:
                    from pool_db import ensure_db, top_stats, utc_today_str
                    try:
                        from pool_db import today_top  # type: ignore
                    except Exception:
                        today_top = None  # type: ignore
                    u = urlparse(p)
                    qs = parse_qs(u.query or '')
                    days = int((qs.get('days') or ['10'])[0] or '10')
                    limit10d = int((qs.get('limit10d') or ['50'])[0] or '50')
                    limitToday = int((qs.get('limitToday') or ['10'])[0] or '10')
                    day_override = (qs.get('day') or [None])[0]
                except Exception:
                    days = 10; limit10d = 50; limitToday = 10; day_override = None
                db_path = Path(os.getenv('POOL_DB', str(LOG_DIR / 'pool.db')))
                conn = ensure_db(db_path)
                rows10d = top_stats(conn, days=days, limit=limit10d)
                if today_top:
                    today_rows = today_top(conn, day=day_override, limit=limitToday)  # type: ignore
                else:
                    d = day_override or arrow.now().format('YYYY-MM-DD')
                    cur = conn.execute(
                        """
                        SELECT ticker, COUNT(1) AS hits
                        FROM ocr_observation
                        WHERE day = ?
                        GROUP BY ticker
                        ORDER BY hits DESC, ticker ASC
                        LIMIT ?
                        """,
                        (d, limitToday),
                    )
                    today_rows = cur.fetchall()
                resp = {
                    "ok": True,
                    "day": (day_override or arrow.now().format('YYYY-MM-DD')),
                    "daysWindow": int(days),
                    "top10d": [{"ticker": t, "hits": int(h or 0), "days": int(d or 0)} for (t,h,d) in rows10d],
                    "todayTop": [{"ticker": t, "hits": int(h or 0)} for (t,h) in today_rows],
                }
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(resp).encode('utf-8'))
                except Exception:
                    self.wfile.write(b'{"ok":true}')
                return
            if p.startswith('/ask.json') or p.startswith('/ask.json?'):
                u = urlparse(p)
                qs = parse_qs(u.query or '')
                q = (qs.get('q') or [''])[0]
                result = self._handle_ask(q, want_html=False)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))
                except Exception:
                    self.wfile.write(b'{"ok":true}')
                return
            if p.startswith('/ask'):
                u = urlparse(p)
                qs = parse_qs(u.query or '')
                q = (qs.get('q') or [''])[0]
                html_doc = self._render_ask_page(q)
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                try:
                    self.wfile.write(html_doc.encode('utf-8'))
                except Exception:
                    self.wfile.write(b'<html><body>ok</body></html>')
                return
            self.send_response(404)
            self.end_headers()
        except Exception:
            try:
                self.send_response(500)
                self.end_headers()
            except Exception:
                pass

    def do_POST(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
            body = self.rfile.read(length) if length > 0 else b''
            try:
                obj = json.loads(body.decode('utf-8') or '{}')
            except Exception:
                obj = {}
            # JSON ask endpoint
            if str(getattr(self, 'path', '/') or '/').startswith('/ask'):
                q = ''
                try:
                    if isinstance(obj, dict):
                        q = str(obj.get('q') or obj.get('question') or '').strip()
                except Exception:
                    pass
                result = self._handle_ask(q, want_html=False)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))
                except Exception:
                    self.wfile.write(b'{"ok":true}')
                return
            # TradingView screener scrape: /screener or /tv/screener
            p = str(getattr(self, 'path', '/') or '/')
            if p.startswith('/screener') or p.startswith('/tv/screener'):
                try:
                    if _TickerReceiver.queue_ref is not None:
                        _TickerReceiver.queue_ref.put_nowait({"task": "tv_screener", "payload": obj})
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"queued":"tv_screener"}')
                    return
                except Exception:
                    self.send_response(500)
                    self.end_headers()
                    return
            # Route by path: '/tv' -> ingest to pool DB, otherwise -> screenshot queue
            if str(getattr(self, 'path', '/') or '/').startswith('/tv'):
                # Lazy import to avoid hard dep when not used
                try:
                    from pool_db import ensure_db, add_observations
                except Exception:
                    ensure_db = add_observations = None  # type: ignore
                inserted = 0
                tickers = self._extract_tickers_from_payload(obj)
                try:
                    db_path = Path(os.getenv('POOL_DB', str(LOG_DIR / 'pool.db')))
                    if ensure_db and add_observations and tickers:
                        conn = ensure_db(db_path)
                        src = self.headers.get('X-Source', 'n8n-gemini')
                        # Optional extras and day override
                        list_date = None
                        try:
                            if isinstance(obj, dict) and obj.get('content') and not obj.get('tickers'):
                                pass
                            elif isinstance(obj, dict):
                                ld = str(obj.get('listDate') or '').strip()
                                if ld and re.match(r'^\d{4}-\d{2}-\d{2}$', ld):
                                    list_date = ld
                        except Exception:
                            pass
                        # Generate batchId if not provided by client, based on local time slots
                        client_batch = None
                        try:
                            if isinstance(obj, dict):
                                client_batch = (obj.get('batchId') or None)
                        except Exception:
                            pass
                        list_date_eff, batch_id_eff, slot_code = self._derive_batch_info(list_date)
                        batch_id = client_batch or batch_id_eff
                        # Assemble extras
                        extras = {"batchId": batch_id, "listDate": list_date_eff, "source": src, "slot": slot_code}
                        inserted = add_observations(conn, tickers, source=src, day_override=list_date_eff, extras=extras)
                        # Analysis: compute 10-day and same-day stats for provided tickers
                        try:
                            from pool_db import analyze_tickers
                            analysis = analyze_tickers(conn, tickers, ref_day=list_date_eff, window_days=int(os.getenv('ANALYZE_WINDOW_DAYS','10')))
                        except Exception:
                            analysis = []
                        log(f"TV ingest: received {len(tickers)} -> inserted {inserted} (day={list_date_eff} batch={batch_id})")
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.end_headers()
                        resp = {
                            "ok": True,
                            "received": len(tickers),
                            "inserted": inserted,
                            "listDate": list_date_eff,
                            "batchId": batch_id,
                            "slot": slot_code,
                            "analysis": analysis,
                            "sortedBy10d": [a.get('ticker') for a in analysis]
                        }
                        # Optional callback to n8n (header, body, or env)
                        cb_url = self.headers.get('X-Callback-Url') or (obj.get('callback') if isinstance(obj, dict) else None) or os.getenv('TV_CALLBACK_URL','').strip()
                        cb_token = self.headers.get('X-Callback-Token') or os.getenv('TV_CALLBACK_TOKEN','').strip() or None
                        if cb_url:
                            payload = {
                                "type": "tv_batch",
                                "source": src,
                                **resp
                            }
                            code = self._post_json(cb_url, payload, token=cb_token)
                            resp["callback"] = {"url": cb_url, "code": code}
                        try:
                            self.wfile.write(json.dumps(resp).encode('utf-8'))
                        except Exception:
                            self.wfile.write(b'{"ok":true}')
                        return
                    else:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.end_headers()
                        self.wfile.write(b'{"ok":true}')
                        return
                except Exception as e:
                    log(f"TV ingest error: {e}")
                    self.send_response(500)
                    self.end_headers()
                    return

            # default: screenshot path
            tickers = []
            if isinstance(obj, dict):
                if 'ticker' in obj and isinstance(obj['ticker'], str):
                    tickers.append(obj['ticker'])
                if 'symbol' in obj and isinstance(obj['symbol'], str):
                    tickers.append(obj['symbol'])
                if 'tickers' in obj and isinstance(obj['tickers'], list):
                    tickers.extend([str(t) for t in obj['tickers'] if isinstance(t, (str, int))])
            if _TickerReceiver.queue_ref is not None:
                for t in tickers:
                    try:
                        _TickerReceiver.queue_ref.put_nowait(str(t).strip())
                    except Exception:
                        pass
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
        except Exception:
            try:
                self.send_response(500)
                self.end_headers()
            except Exception:
                pass

async def amain() -> int:
    load_dotenv()
    email = os.getenv("FLOW_EMAIL")
    password = os.getenv("FLOW_PASS")
    headless = os.getenv("HEADLESS", "1").strip() == "1"

    if not email or not password:
        log("Missing credentials. Please set FLOW_EMAIL and FLOW_PASS (e.g., in .env)")
        return 2

    # Optional: load symbol whitelist (e.g., SP500 + NQ100)
    def _read_symbols_file(p: Path) -> Set[str]:
        out: Set[str] = set()
        try:
            if p.exists():
                txt = p.read_text(encoding='utf-8', errors='ignore')
                for line in txt.splitlines():
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    # Support CSV with header
                    if ',' in line and len(line.split(',')) > 1:
                        # try to find a ticker-like token (letters, digits, dots, dashes)
                        parts = [t.strip() for t in line.split(',')]
                        for t in parts:
                            t2 = t.strip().upper()
                            import re as _re
                            if t2 and _re.match(r'^[A-Z][A-Z0-9.-]{0,7}$', t2):
                                out.add(t2)
                                break
                    else:
                        # whitespace or single symbol per line
                        sym = line.split()[0].strip().upper()
                        import re as _re
                        # skip obvious header words
                        if sym in {"SYMBOL","TICKER","TICKERS"}:
                            continue
                        if _re.match(r'^[A-Z][A-Z0-9.-]{0,7}$', sym):
                            out.add(sym)
        except Exception:
            pass
        return out

    allowed_syms: Optional[Set[str]] = None
    # Enable by default per request; can be disabled by SYMBOL_FILTER=0
    sf_mode = os.getenv("SYMBOL_FILTER", "SP500,NQ100").strip()
    if sf_mode and sf_mode != "0":
        root = Path(__file__).resolve().parent.parent
        files: List[Path] = []
        if "SP500" in sf_mode.upper():
            files.append(Path(os.getenv("SP500_FILE", str(root / 'data' / 'sp500.txt'))))
        if "NQ100" in sf_mode.upper() or "NASDAQ100" in sf_mode.upper():
            files.append(Path(os.getenv("NQ100_FILE", str(root / 'data' / 'nq100.txt'))))
        tmp: Set[str] = set()
        for f in files:
            tmp |= _read_symbols_file(f)
        if tmp:
            allowed_syms = tmp
            log(f"Symbol whitelist enabled: {len(allowed_syms)} symbols (mode={sf_mode})")
        else:
            log(f"Symbol whitelist requested (mode={sf_mode}) but lists missing/empty; filter disabled")

    scraper = Scraper(email=email, password=password, headless=headless, allowed_symbols=allowed_syms)
    try:
        await scraper.login()
        if os.getenv("WATCH", "0").strip() == "1":
            # Default lower threshold for testing
            min_algo = float(os.getenv("ALGO_MIN", "10"))
            poll_s = float(os.getenv("WATCH_POLL_SECONDS", "2"))
            max_events = int(os.getenv("WATCH_MAX_EVENTS", "0")) or None
            out_file = os.getenv("WATCH_OUT", str(LOG_DIR / "flow.jsonl"))
            log(f"Starting watch mode: min_algo={min_algo}, poll={poll_s}s, out={out_file}")

            # Optional: start local inbound webhook for ticker commands
            inbound = os.getenv("IN_WEBHOOK", "0").strip() == "1"
            tasks = []
            if inbound:
                port = int(os.getenv("IN_WEBHOOK_PORT", "8787"))
                q = queue.Queue()
                _TickerReceiver.queue_ref = q
                httpd = HTTPServer(('127.0.0.1', port), _TickerReceiver)
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                log("Local inbound webhook listening on http://127.0.0.1:%s (POST {\"ticker\":\"NVDA\"} or /screener)" % port)

                async def consume():
                    # Screenshot endpoint (fallback to OUT_WEBHOOK for backward compatibility)
                    out_url_shot = (os.getenv("OUT_WEBHOOK_SHOT", "").strip()
                                     or os.getenv("OUT_WEBHOOK", "").strip())
                    out_token_shot = (os.getenv("OUT_TOKEN_SHOT", "").strip()
                                      or os.getenv("OUT_TOKEN", "").strip() or None)
                    out_url_panel = (os.getenv("OUT_WEBHOOK_PANEL", "").strip()
                                      or os.getenv("OUT_WEBHOOK", "").strip())
                    out_token_panel = (os.getenv("OUT_TOKEN_PANEL", "").strip()
                                      or os.getenv("OUT_TOKEN", "").strip() or None)
                    log(f"Inbound consumer started; OUT_WEBHOOK_SHOT={'set' if out_url_shot else 'unset'}")
                    while True:
                        try:
                            cmd = q.get_nowait()
                        except Exception:
                            await asyncio.sleep(0.2)
                            continue
                        try:
                            # Branch by command type
                            if isinstance(cmd, dict) and cmd.get('task') == 'tv_screener':
                                cfg = cmd.get('payload') or {}
                                log("Inbound screener task -> TradingView scrape ...")
                                res = await scraper.scrape_tradingview_screener(cfg)
                                log(f"Screener done ok={res.get('ok')} rows={len(res.get('rows',[]))}")
                                continue
                            ticker = cmd
                            log(f"Inbound got ticker='{ticker}' -> searching ...")
                            await scraper.search_ticker(ticker)
                            # Collect structured page data (option flow, darkpool, summary)
                            try:
                                data = await scraper.collect_ticker_data(str(ticker), max_items=int(os.getenv('SHOT_MAX_ITEMS','50')))
                            except Exception:
                                data = None
                            # small delay to ensure UI is stable for screenshot
                            log(f"Search complete for '{ticker}', taking screenshot ...")
                            await asyncio.sleep(0.8)
                            if data and out_url_panel:
                                try:
                                    payload = {
                                        "type": "ticker_data",
                                        "ticker": str(ticker),
                                        "time": arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss[Z]'),
                                        **data,
                                    }
                                    log(f"Posting ticker_data for {ticker}: flows={len(data.get('optionFlow',[]))} darkpool={len(data.get('darkpool',[]))}")
                                    scraper._post_json(out_url_panel, payload, token=out_token_panel)
                                except Exception as e:
                                    log(f"ticker_data post failed: {e}")
                            if out_url_shot:
                                await scraper.screenshot_and_push(ticker, out_url_shot, out_token_shot)
                            else:
                                log("OUT_WEBHOOK_SHOT/OUT_WEBHOOK not configured; screenshot push skipped")
                            # Always restore filters/search to keep realtime watch unfiltered
                            try:
                                await scraper.clear_search_and_filters()
                                log("Restored view after screenshot: cleared search and filters")
                            except Exception:
                                pass
                        except Exception as e:
                            log(f"Inbound task handling failed: {e}")
                tasks.append(asyncio.create_task(consume()))

            tasks.append(asyncio.create_task(scraper.watch(min_algo=min_algo, poll_seconds=poll_s, max_events=max_events, out_path=Path(out_file))))
            await asyncio.gather(*tasks)
            return 0
        options = await scraper.get_options()
        if not options:
            try:
                shot = LOG_DIR / "screenshot-no-rows.png"
                if scraper.page:
                    await scraper.page.screenshot({"path": str(shot), "fullPage": True})
                    log(f"Saved screenshot to {shot}")
            except Exception:
                pass
        # Print a small sample to stdout
        for i, opt in enumerate(options[:5], start=1):
            log(f"[{i}] {opt}")
        return 0
    except NetworkError as e:
        log(f"Network error: {e}")
        # Try to capture a screenshot for debugging
        try:
            if scraper.page:
                shot = LOG_DIR / "screenshot-error.png"
                await scraper.page.screenshot({"path": str(shot), "fullPage": True})
                log(f"Saved screenshot to {shot}")
        except Exception:
            pass
        return 1
    except Exception as e:
        log(f"Error: {e}")
        try:
            if scraper.page:
                shot = LOG_DIR / "screenshot-error.png"
                await scraper.page.screenshot({"path": str(shot), "fullPage": True})
                log(f"Saved screenshot to {shot}")
        except Exception:
            pass
        return 1
    finally:
        await scraper.close()


if __name__ == "__main__":
    try:
        exit_code = asyncio.get_event_loop().run_until_complete(amain())
    except KeyboardInterrupt:
        print("\nInterrupted by user")
        exit_code = 130
    sys.exit(exit_code)
