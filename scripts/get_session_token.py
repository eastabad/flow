#!/usr/bin/env python3
import os
import sys
import asyncio
from pathlib import Path

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from cheddarflow import CheddarFlowScraper, log


async def amain() -> int:
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('ERR: missing CHEDDAR_EMAIL/CHEDDAR_PASS (or FLOW_*)', file=sys.stderr)
        return 2

    headless = (os.getenv('HEADLESS','1').strip() == '1')
    user_data_dir = str((Path(os.getenv('LOG_DIR','logs')).expanduser().resolve() / 'chrome-profile-token').resolve())
    sc = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=user_data_dir)
    try:
        await sc.login()
        # 访问 dash 页面以便后续跨域 fetch 时带上正确的 cookie
        try:
            await sc.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
        except Exception:
            pass
        # 页面上下文内调用 GraphQL，取 session.token
        js = """
        async () => {
          try {
            const res = await fetch('https://app.cheddarflow.com/api', {
              method: 'POST',
              credentials: 'include',
              headers: { 'content-type': 'application/json' },
              body: JSON.stringify({
                operationName: 'GetUserSessionAndMarketStatus',
                variables: {},
                query: 'query GetUserSessionAndMarketStatus { session { token } }'
              })
            });
            if (!res.ok) { return ''; }
            const j = await res.json();
            return (j && j.data && j.data.session && j.data.session.token) || '';
          } catch (e) {
            return '';
          }
        }
        """
        tok = await sc.page.evaluate(js)
        if not tok:
            print('ERR: token not found', file=sys.stderr)
            return 3
        # 仅输出 token 本身，便于外部脚本捕获
        print(tok)
        return 0
    finally:
        try:
            await sc.close()
        except Exception:
            pass


if __name__ == '__main__':
    try:
        rc = asyncio.run(amain())
    except KeyboardInterrupt:
        rc = 130
    sys.exit(rc)
