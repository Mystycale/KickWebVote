import asyncio
import json
import sys
from typing import Optional, Tuple, List

if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

from playwright.async_api import async_playwright


def extract_from_inner(inner: dict) -> Optional[Tuple[str, str, str]]:
    if not isinstance(inner, dict):
        return None
    created = inner.get("created_at") or ""
    content = inner.get("content")
    if content is None:
        return None
    sender = inner.get("sender") or {}
    username = None
    if isinstance(sender, dict):
        username = sender.get("username") or sender.get("slug") or sender.get("name")
    elif isinstance(sender, str):
        username = sender
    if username:
        return str(created), str(username), str(content)
    return None


def extract_message(obj) -> Optional[Tuple[str, str, str]]:
    if not isinstance(obj, dict):
        return None

    # Caso 1: Formato Centrifugo / Kick Realtime Platform (kick.com moderno)
    # {"push": {"channel": "chatrooms....v2", "pub": {"data": ...}}}
    if "push" in obj and isinstance(obj["push"], dict):
        pub = obj["push"].get("pub", {})
        if isinstance(pub, dict) and "data" in pub:
            sub = pub["data"]
            if isinstance(sub, str):
                try:
                    sub = json.loads(sub)
                except Exception:
                    pass
            if isinstance(sub, dict):
                res = extract_message(sub)
                if res:
                    return res

    # Caso 2: Objeto con "pub" en la raíz
    if "pub" in obj and isinstance(obj["pub"], dict):
        sub = obj["pub"].get("data")
        if isinstance(sub, str):
            try:
                sub = json.loads(sub)
            except Exception:
                pass
        if isinstance(sub, dict):
            res = extract_message(sub)
            if res:
                return res

    # Caso 3: Evento ChatMessageEvent (Pusher o Centrifugo anidado)
    ev = obj.get("event") or obj.get("type")
    if isinstance(ev, str) and "ChatMessageEvent" in ev:
        raw = obj.get("data")
        inner = None
        if isinstance(raw, str):
            try:
                inner = json.loads(raw)
            except Exception:
                inner = None
        elif isinstance(raw, dict):
            inner = raw
        if isinstance(inner, dict):
            return extract_from_inner(inner)

    # Caso 4: Objeto directo con content y sender
    if "content" in obj and "sender" in obj:
        return extract_from_inner(obj)

    return None


def parse_payload_frames(payload) -> List[Tuple[str, str, str]]:
    text = None
    if isinstance(payload, (bytes, bytearray)):
        try:
            text = payload.decode("utf-8", errors="ignore")
        except Exception:
            return []
    elif isinstance(payload, str):
        text = payload
    else:
        return []

    messages = []
    # Permite manejar frames con múltiples líneas JSON separadas por \n
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except Exception:
            continue

        if isinstance(parsed, list):
            for item in parsed:
                msg = extract_message(item)
                if msg:
                    messages.append(msg)
        elif isinstance(parsed, dict):
            msg = extract_message(parsed)
            if msg:
                messages.append(msg)
    return messages


async def kick_ws_listener(
    streamer: str,
    out_queue: asyncio.Queue,
    headless: bool = True,
    stop_event: Optional[asyncio.Event] = None,
):
    """
    Connects to kick.com/{streamer} via Playwright, intercepts the
    WebSocket chat frames and puts (created_at, username, content)
    tuples into out_queue.
    """
    async with async_playwright() as p:
        try:
            print(f"[Listener] Intentando lanzar Google Chrome local (headless={headless})...", flush=True)
            browser = await p.chromium.launch(
                channel="chrome",
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"]
            )
            print("[Listener] Google Chrome lanzado con éxito.", flush=True)
        except Exception as e_chrome:
            print(f"[Listener] Chrome no disponible ({e_chrome}). Intentando con Microsoft Edge...", flush=True)
            try:
                browser = await p.chromium.launch(
                    channel="msedge",
                    headless=headless,
                    args=["--disable-blink-features=AutomationControlled"]
                )
                print("[Listener] Microsoft Edge lanzado con éxito.", flush=True)
            except Exception as e_edge:
                print(f"[Listener] Edge no disponible ({e_edge}). Intentando con Chromium de Playwright...", flush=True)
                try:
                    browser = await p.chromium.launch(
                        headless=headless,
                        args=["--disable-blink-features=AutomationControlled"]
                    )
                    print("[Listener] Chromium de Playwright lanzado con éxito.", flush=True)
                except Exception as e_all:
                    print(f"\n[ERROR CRÍTICO] No se pudo lanzar ningún navegador: {e_all}", flush=True)
                    print("Asegúrate de tener Google Chrome, Microsoft Edge o Chromium instalados.\n", flush=True)
                    return

        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        print("[Listener] Contexto de navegación creado.", flush=True)
        page = await context.new_page()

        async def handle_frame_raw(raw):
            try:
                payload = raw.payload if hasattr(raw, "payload") else raw
                messages = parse_payload_frames(payload)
                for created, username, content in messages:
                    print(f"[Listener] Chat message from {username}: {content}", flush=True)
                    await out_queue.put((created or "", username, content))
            except Exception as e:
                print(f"[Listener] Error procesando frame: {e}", flush=True)

        def on_ws(ws):
            ws.on(
                "framereceived",
                lambda frame: asyncio.create_task(handle_frame_raw(frame)),
            )
            ws.on(
                "framesent",
                lambda frame: asyncio.create_task(handle_frame_raw(frame)),
            )

        page.on("websocket", on_ws)
        print(f"[Listener] Navigating to https://kick.com/{streamer}...", flush=True)
        await page.goto(
            f"https://kick.com/{streamer}",
            wait_until="domcontentloaded",
            timeout=60_000,
        )
        print("[Listener] Page loaded. Listening for messages...", flush=True)
        try:
            while True:
                if stop_event and stop_event.is_set():
                    break
                if not browser.is_connected():
                    print("[Listener] El navegador se ha cerrado.", flush=True)
                    break
                await asyncio.sleep(1)
        finally:
            try:
                await browser.close()
            except Exception:
                pass
