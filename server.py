"""Gemini-Recherche als MCP-Server (Streamable HTTP) für den eigenen claude.ai-Connector.

Werkzeuge:
  gemini_extract  – Gemini liest die angegebenen Webseiten (URL-Context, optional Google-Suche)
                    und liefert genau die gewünschten Daten, auf Wunsch als JSON.
  gemini_search   – Google-Suche über Gemini, Antwort mit Quellen.

Umgebung:
  GEMINI_API_KEY  (Pflicht)  Schlüssel aus Google AI Studio
  MCP_TOKEN       (Pflicht)  geheimes Token; Claude schickt es als "Authorization: Bearer <Token>"
  GEMINI_MODEL    (optional) Standard: gemini-flash-latest
  PORT            (optional) Standard: 8080
"""
import json
import os
import secrets
import sys

import uvicorn
from google import genai
from google.genai import types
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

API_KEY = os.environ.get("GEMINI_API_KEY", "")
TOKEN = os.environ.get("MCP_TOKEN", "").strip().strip('"').strip("'")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
PORT = int(os.environ.get("PORT", "8080"))

if not API_KEY or not TOKEN or len(TOKEN) < 24:
    print("GEMINI_API_KEY und MCP_TOKEN (mind. 24 Zeichen) müssen gesetzt sein.", file=sys.stderr)
    sys.exit(1)

client = genai.Client(api_key=API_KEY)
mcp = MCPServer(
    name="gemini-recherche",
    instructions="Recherche im Web über Google Gemini. Für Daten aus bestimmten Webseiten gemini_extract nutzen, "
                 "für offene Fragen gemini_search.",
)


def _sources(resp):
    out = []
    try:
        gm = resp.candidates[0].grounding_metadata
        for ch in (gm.grounding_chunks or []) if gm else []:
            if ch.web and ch.web.uri:
                out.append({"title": ch.web.title, "url": ch.web.uri})
    except Exception:
        pass
    try:
        um = resp.candidates[0].url_context_metadata
        for m in (um.url_metadata or []) if um else []:
            out.append({"url": m.retrieved_url, "status": str(m.url_retrieval_status)})
    except Exception:
        pass
    return out


async def _ask(prompt, use_urls, use_search):
    tools = []
    if use_urls:
        tools.append(types.Tool(url_context=types.UrlContext()))
    if use_search:
        tools.append(types.Tool(google_search=types.GoogleSearch()))
    try:
        resp = await client.aio.models.generate_content(
            model=MODEL, contents=prompt, config=types.GenerateContentConfig(tools=tools or None, temperature=0.1))
    except Exception as e:  # Fehler an Claude weitergeben statt nur "Error executing tool"
        return f"Gemini-Fehler ({type(e).__name__}): {e}", []
    return resp.text or "", _sources(resp)


@mcp.tool()
async def gemini_extract(urls: list[str], task: str, output_format: str = "json", allow_search: bool = False) -> str:
    """Gemini liest die Webseiten in `urls` (max. 20) und erledigt `task`, z. B. "Liste alle Quests mit ID,
    Stufe, Questgeber und Koordinaten". `output_format`: "json" (nur JSON zurück) oder "text".
    `allow_search`: Gemini darf zusätzlich Google durchsuchen."""
    urls = [u for u in urls if u.startswith(("http://", "https://"))][:20]
    if not urls:
        return "Fehler: keine gültigen URLs."
    fmt = ("Antworte ausschließlich mit gültigem JSON, ohne Markdown-Codeblock und ohne Erklärtext."
           if output_format == "json" else "Antworte knapp und sachlich.")
    prompt = (f"Aufgabe: {task}\n\nWebseiten:\n" + "\n".join(urls) +
              f"\n\nNutze nur Informationen von diesen Seiten. Fehlt etwas, setze null statt zu raten. {fmt}")
    text, src = await _ask(prompt, True, allow_search)
    if output_format == "json":
        t = text.strip()
        if t.startswith("```"):
            t = t.strip("`")
            t = t[t.find("\n") + 1:] if "\n" in t else t
        text = t
    return json.dumps({"model": MODEL, "result": text, "sources": src}, ensure_ascii=False)


@mcp.tool()
async def gemini_search(question: str) -> str:
    """Google-Suche über Gemini: beantwortet `question` mit aktuellen Webergebnissen und gibt die Quellen zurück."""
    text, src = await _ask(question, False, True)
    return json.dumps({"model": MODEL, "result": text, "sources": src}, ensure_ascii=False)


app = mcp.streamable_http_app(
    stateless_http=True, json_response=True, host="0.0.0.0",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


async def _plain(send, status, body, extra=None):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain")] + (extra or [])})
    await send({"type": "http.response.body", "body": body})


class TokenGuard:
    """Lässt nur Anfragen mit dem richtigen Token durch (Header Authorization: Bearer … oder X-API-Key)."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            h = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            path = scope.get("path", "")
            if path == "/health":
                await _plain(send, 200, b"ok")
                return
            # OAuth-Erkennung: kein OAuth hier -> 404, damit der Client beim API-Schlüssel bleibt
            if path.startswith("/.well-known/") or path == "/favicon.ico":
                await _plain(send, 404, b"not found")
                return
            given = h.get("x-api-key", "").strip()
            auth = h.get("authorization", "").strip()
            if auth.lower().startswith("bearer "):
                given = auth[7:].strip()
            if not given or not secrets.compare_digest(given.encode(), TOKEN.encode()):
                why = "kein Token im Header" if not given else (
                    f"falsches Token (Länge {len(given)} statt {len(TOKEN)})")
                print(f"401 für {path}: {why}", file=sys.stderr, flush=True)
                await _plain(send, 401, b"unauthorized", [(b"www-authenticate", b'Bearer realm="gemini-mcp"')])
                return
        await self.inner(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(TokenGuard(app), host="0.0.0.0", port=PORT, proxy_headers=True, forwarded_allow_ips="*")
