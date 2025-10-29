from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from deep_translator import GoogleTranslator
import logging
import json
from typing import Optional

# ------------------------------------------------------------------
# Logging
# ------------------------------------------------------------------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# App + CORS
# ------------------------------------------------------------------
app = FastAPI(title="Translation Chat Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # open for dev/testing
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ------------------------------------------------------------------
# deep-translator compatibility helpers
# ------------------------------------------------------------------
_supported_langs_cache: Optional[dict[str, str]] = None  # {name_lower: code}

def get_supported_languages_dict() -> dict[str, str]:
    """
    Returns {"english": "en", "french": "fr", ...} with lowercase names.
    Works across deep-translator versions where get_supported_languages
    may be a class method or instance method.
    """
    global _supported_langs_cache
    if _supported_langs_cache is not None:
        return _supported_langs_cache

    try:
        langs = GoogleTranslator.get_supported_languages(as_dict=True)  # newer versions
    except TypeError:
        langs = GoogleTranslator(source="auto", target="en").get_supported_languages(as_dict=True)  # older versions

    _supported_langs_cache = {name.lower(): code for name, code in langs.items()}
    return _supported_langs_cache

def normalize_lang(user_input: Optional[str]) -> Optional[str]:
    """
    Accepts a language code or a language name.
    Returns an ISO code if recognized, otherwise None.
    """
    if not user_input:
        return None
    text = user_input.strip().lower()
    if not text:
        return None

    try:
        name_to_code = get_supported_languages_dict()
        codes = set(name_to_code.values())
    except Exception:
        name_to_code = {}
        codes = {"en", "fr", "es", "de", "it", "pt", "ar", "hi", "ja", "ko", "ru", "sw"}

    if text in codes:
        return text
    if text in name_to_code:
        return name_to_code[text]
    return None

# ------------------------------------------------------------------
# Simple HTTP testing endpoints
# ------------------------------------------------------------------
@app.get("/languages")
async def languages():
    try:
        return {"supported_languages": get_supported_languages_dict()}
    except Exception as e:
        logger.error(f"/languages error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/translate")
async def translate_http(
    text: str = Query(..., description="Text to translate"),
    target: str = Query("fr", description="Target language code or name"),
    source: Optional[str] = Query(None, description="Optional source (code or name). Default: auto")
):
    try:
        name_to_code = get_supported_languages_dict()
        codes = set(name_to_code.values())

        tgt = target.lower()
        if tgt in name_to_code:
            tgt = name_to_code[tgt]
        if tgt not in codes:
            return JSONResponse({"error": f"Unknown target '{target}'"}, status_code=400)

        src = (source or "auto").lower()
        if src in name_to_code:
            src = name_to_code[src]

        translated = GoogleTranslator(source=src, target=tgt).translate(text)
        return {"source": src, "target": tgt, "original": text, "translated": translated}
    except Exception as e:
        logger.error(f"/translate error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)

# ------------------------------------------------------------------
# WebSocket translation chat (per-user target language)
# ------------------------------------------------------------------
class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self.target_lang_by_ws: dict[WebSocket, str] = {}
        self.translator_cache: dict[str, GoogleTranslator] = {}

    async def connect(self, websocket: WebSocket, initial_target: Optional[str]):
        await websocket.accept()
        self.active_connections.append(websocket)
        if initial_target:
            self.target_lang_by_ws[websocket] = initial_target

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        self.target_lang_by_ws.pop(websocket, None)

    async def send_personal(self, websocket: WebSocket, payload: dict):
        await websocket.send_text(json.dumps(payload, ensure_ascii=False))

    def set_target_language(self, websocket: WebSocket, lang_code: str):
        self.target_lang_by_ws[websocket] = lang_code

    def get_target_language(self, websocket: WebSocket) -> Optional[str]:
        return self.target_lang_by_ws.get(websocket)

    def translator(self, target: str) -> GoogleTranslator:
        key = target.lower()
        tr = self.translator_cache.get(key)
        if tr is None:
            tr = GoogleTranslator(source="auto", target=key)
            self.translator_cache[key] = tr
        return tr

    async def broadcast_translated(self, original: str, sender: str):
        stale: list[WebSocket] = []
        for ws in list(self.active_connections):
            try:
                target = self.get_target_language(ws)
                if not target:
                    await self.send_personal(ws, {"info": "Set language with '/lang <code-or-name>' or connect with ?target=fr"})
                    continue
                translated = self.translator(target).translate(original)
                await ws.send_text(json.dumps({
                    "type": "chat",
                    "sender": sender,
                    "original": original,
                    "target": target,
                    "translated": translated
                }, ensure_ascii=False))
            except Exception as e:
                logger.warning(f"Broadcast/send failed: {e}")
                stale.append(ws)
                try:
                    await ws.close()
                except Exception:
                    pass
        for ws in stale:
            self.disconnect(ws)

manager = ConnectionManager()

HELP = "Send '/lang <code-or-name>' to set your target language (e.g., /lang fr, /lang spanish)."

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # Optional testing parameter: ws://host/ws?target=fr
    initial = normalize_lang(websocket.query_params.get("target"))
    await manager.connect(websocket, initial_target=initial)
    try:
        await manager.send_personal(websocket, {"info": "Welcome to Translation Chat!"})
        await manager.send_personal(websocket, {"info": HELP})
        if initial:
            await manager.send_personal(websocket, {"info": f"Target language set to '{initial}'"})

        while True:
            data = await websocket.receive_text()

            # Language command
            if data.strip().lower().startswith("/lang"):
                parts = data.split(maxsplit=1)
                if len(parts) != 2:
                    await manager.send_personal(websocket, {"error": "Usage: /lang <code-or-name>"})
                    continue
                lang = normalize_lang(parts[1])
                if not lang:
                    await manager.send_personal(websocket, {"error": "Unknown language"})
                    continue
                manager.set_target_language(websocket, lang)
                await manager.send_personal(websocket, {"info": f"Target language set to '{lang}'"})
                continue

            # First message as language attempt if none set
            if not manager.get_target_language(websocket):
                maybe = normalize_lang(data)
                if maybe:
                    manager.set_target_language(websocket, maybe)
                    await manager.send_personal(websocket, {"info": f"Target language set to '{maybe}'"})
                else:
                    await manager.send_personal(websocket, {"error": "Please set your language with '/lang <code-or-name>'"})
                continue

            # Broadcast translated to everyone, each in their chosen language
            await manager.broadcast_translated(original=data, sender="user")

    except WebSocketDisconnect:
        manager.disconnect(websocket)
        # Inform remaining clients someone left (info-only)
        for ws in list(manager.active_connections):
            try:
                await ws.send_text(json.dumps({"info": "A client has left the chat."}))
            except Exception:
                manager.disconnect(ws)