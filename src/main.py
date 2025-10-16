#!/usr/bin/env python3
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
except Exception:
    # dotenv is optional; environment variables can be set via shell
    load_dotenv = None

try:
    import websockets
except Exception as e:
    print("websockets package is required. Install with: pip install -r requirements.txt", file=sys.stderr)
    raise


def getenv_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def ts() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ")


async def stream_once(ws_url: str, token: Optional[str], message_limit: int, timeout_s: int, log_dir: Path, send_test_message: bool) -> int:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    # Ensure log directory exists
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"flowalgo-{datetime.utcnow().strftime('%Y-%m-%d')}.log"

    received = 0
    print(f"[{ts()}] Connecting to {ws_url} ...")

    try:
        async with websockets.connect(
            ws_url,
            extra_headers=headers if headers else None,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=10 * 1024 * 1024,  # 10MB per message
        ) as ws:
            print(f"[{ts()}] Connected")

            # Optionally send a test message (useful for echo servers)
            if send_test_message:
                payload = {"type": "hello", "client": "flowalgo-realtime-test", "time": ts()}
                try:
                    await ws.send(json.dumps(payload))
                    print(f"[{ts()}] Sent test message: {payload}")
                except Exception as e:
                    print(f"[{ts()}] Failed to send test message: {e}")

            while received < message_limit:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
                except asyncio.TimeoutError:
                    print(f"[{ts()}] Receive timeout after {timeout_s}s; continuing to wait...")
                    continue

                received += 1

                # Try to pretty print JSON if applicable
                pretty = None
                try:
                    pretty = json.dumps(json.loads(msg), ensure_ascii=False)
                except Exception:
                    pass

                line = pretty if pretty is not None else (msg if isinstance(msg, str) else str(msg))
                print(f"[{ts()}] [{received}/{message_limit}] {line}")
                try:
                    with log_file.open("a", encoding="utf-8") as fp:
                        fp.write(f"{ts()}\t{line}\n")
                except Exception as e:
                    print(f"[{ts()}] Warning: failed to write log: {e}")

            print(f"[{ts()}] Reached message limit ({message_limit}).")
            return received
    except Exception as e:
        print(f"[{ts()}] Connection error: {e}")
        return received


async def main() -> int:
    if load_dotenv:
        load_dotenv()  # load .env if present

    ws_url = os.getenv("FLOWALGO_WS_URL")
    token = os.getenv("FLOWALGO_TOKEN") or None
    message_limit = getenv_int("MESSAGE_LIMIT", 5)
    timeout_s = getenv_int("TIMEOUT_SECONDS", 30)
    send_test_message = os.getenv("SEND_TEST_MESSAGE", "0").strip() == "1"

    if not ws_url:
        print("ENV FLOWALGO_WS_URL is required (e.g., wss://echo.websocket.events for connectivity test).", file=sys.stderr)
        return 2

    log_dir = Path(os.getenv("LOG_DIR", "logs")).expanduser().resolve()

    # Simple reconnect policy: try up to 2 attempts total
    total_received = 0
    attempts = 2
    for attempt in range(1, attempts + 1):
        print(f"[{ts()}] Attempt {attempt}/{attempts}")
        received = await stream_once(ws_url, token, message_limit, timeout_s, log_dir, send_test_message)
        total_received += received
        if received >= message_limit:
            break
        if attempt < attempts:
            await asyncio.sleep(2)
            print(f"[{ts()}] Retrying...")

    return 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user")
        rc = 130
    sys.exit(rc)
