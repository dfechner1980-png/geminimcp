"""Gemini-Recherche als MCP-Server (Streamable HTTP) für den eigenen claude.ai-Connector.

Werkzeuge:
  gemini_extract  – Gemini liest die angegebenen Webseiten (URL-Context, optional Google-Suche)
                    und liefert genau die gewünschten Daten, auf Wunsch als JSON.
  gemini_search   – Google-Suche über Gemini, Antwort mit Quellen.

Umgebung:
  GEMINI_API_KEY  (Pflicht)  Schlüssel aus Google AI Studio
  MCP_TOKEN       (Pflicht)  geheimes Token; Claude schickt es als "Authorization: Bearer <Token>"
  GEMINI_MODEL    (optional) Modell oder kommagetrennte Liste in Wunschreihenfolge; leer = automatisch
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
# ein Modell oder eine Liste in Wunschreihenfolge, z. B. "gemini-3.5-flash-lite,gemini-3.8-flash"
MODELS = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
MODEL = MODELS[0] if MODELS else ""
PORT = int(os.environ.get("PORT", "8080"))

if not API_KEY or not TOKEN or len(TOKEN) < 24:
    print("GEMINI_API_KEY und MCP_TOKEN (mind. 24 Zeichen) müssen gesetzt sein.", file=sys.stderr)
    sys.exit(1)

TIMEOUT_S = int(os.environ.get("GEMINI_TIMEOUT", "70"))
client = genai.Client(api_key=API_KEY, http_options=types.HttpOptions(timeout=TIMEOUT_S * 1000))
mcp = MCPServer(
    name="gemini-recherche",
    instructions="Recherche im Web über Google Gemini. Für Daten aus bestimmten Webseiten gemini_extract nutzen, "
                 "für offene Fragen gemini_search.",
)


import asyncio
import html as _html
import re as _re
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
PAGE_LIMIT = int(os.environ.get("PAGE_CHARS", "60000"))


def _fetch_sync(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "de,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read(3_000_000).decode(r.headers.get_content_charset() or "utf-8", "replace")
    raw = _re.sub(r"(?is)<(style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    title = _re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    # Skripte behalten (viele Seiten wie Wowhead liefern ihre Daten als JSON im Skript), Tags entfernen
    txt = _re.sub(r"(?s)<[^>]+>", " ", raw)
    txt = _html.unescape(_re.sub(r"\s+", " ", txt)).strip()
    return (title.group(1).strip() if title else url), txt[:PAGE_LIMIT]


async def _fetch(url):
    try:
        return await asyncio.to_thread(_fetch_sync, url)
    except Exception as e:
        return url, f"[Seite nicht abrufbar: {type(e).__name__}: {e}]"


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


_chosen = {"model": MODEL or None, "ranked": []}


def _rank(name):
    """Bevorzugt die neueste Generation, stabile Modelle (kein lite/preview/image/tts/embedding)."""
    import re
    n = name.lower()
    bad = any(w in n for w in ("image", "tts", "audio", "embed", "live", "thinking", "exp", "learnlm", "gemma", "nano", "robotics", "computer"))
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
    ver = float(m.group(1)) if m else 0.0
    # neueste Generation zuerst (z. B. gemini-4-…), innerhalb einer Generation flash vor pro, lite zuletzt
    return (not bad, int(ver), "lite" not in n, "preview" not in n, "flash" in n or "pro" not in n, ver)


async def _ranked_models():
    if _chosen["ranked"]:
        return _chosen["ranked"]
    names = []
    async for m in await client.aio.models.list():
        acts = getattr(m, "supported_actions", None) or []
        if "generateContent" in acts and "gemini" in (m.name or ""):
            names.append(m.name.split("/", 1)[-1])
    names.sort(key=_rank, reverse=True)
    _chosen["ranked"] = [n for n in names if _rank(n)[0]][:6]
    print(f"Modell-Reihenfolge: {', '.join(_chosen['ranked'])}", file=sys.stderr, flush=True)
    return _chosen["ranked"]


TEMP = ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "404", "NOT_FOUND", "overloaded")


async def _ask(prompt, use_urls, use_search, models=None):
    """Probiert das gemerkte Modell, dann der Reihe nach weitere, bis eins antwortet."""
    try:
        order = list(models) if models else (list(MODELS) if MODELS else await _ranked_models())
    except Exception as e:
        return f"Gemini-Fehler beim Modell-Abruf ({type(e).__name__}): {e}", []
    if not models and _chosen["model"] in order:
        order = [_chosen["model"]] + [m for m in order if m != _chosen["model"]]
    errors = []
    for model in order:
        try:
            text, src = await _ask_model(model, prompt, use_urls, use_search)
            if not models:
                if _chosen["model"] != model:
                    print(f"Modell gewählt: {model}", file=sys.stderr, flush=True)
                _chosen["model"] = model
            return text, src
        except Exception as e:
            msg = str(e)
            errors.append(f"{model}: {msg[:160]}")
            if not any(t in msg for t in TEMP):
                break
    return "Gemini-Fehler, alle Modelle versucht:\n" + "\n".join(errors), []


async def _ask_model(model, prompt, use_urls, use_search):
    tools = []
    if use_urls:
        tools.append(types.Tool(url_context=types.UrlContext()))
    if use_search:
        tools.append(types.Tool(google_search=types.GoogleSearch()))
    cfg = dict(tools=tools or None, temperature=0.1)
    try:
        resp = await client.aio.models.generate_content(
            model=model, contents=prompt,
            config=types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="LOW"), **cfg))
    except Exception as e:
        if "thinking" not in str(e).lower():
            raise
        resp = await client.aio.models.generate_content(model=model, contents=prompt, config=types.GenerateContentConfig(**cfg))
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
    pages = await asyncio.gather(*[_fetch(u) for u in urls])
    ok = [(u, t, txt) for u, (t, txt) in zip(urls, pages) if not txt.startswith("[Seite nicht abrufbar")]
    blocked = [u for u, (t, txt) in zip(urls, pages) if txt.startswith("[Seite nicht abrufbar")]
    body = "\n\n".join(f"=== Seite: {u}\nTitel: {t}\n{txt}" for u, t, txt in ok)
    rule = f"Fehlt etwas, setze null statt zu raten. {fmt}"
    src = [{"url": u, "title": t, "chars": len(txt), "via": "server"} for u, t, txt in ok]
    text = None
    if blocked:
        # Seiten, die den Server sperren (z. B. 403): Gemini holt sie selbst über URL-Context
        p = (f"Aufgabe: {task}\n\nLies diese Webseiten selbst:\n" + "\n".join(blocked)
             + (f"\n\nZusätzlich liegen diese Seiteninhalte vor:\n\n{body}" if body else "")
             + f"\n\nNutze nur Informationen aus diesen Seiten. {rule}")
        text, s2 = await _ask(p, True, allow_search)
        if text.startswith("Gemini-Fehler"):
            src += [{"url": u, "fetch_error": "vom Server gesperrt, URL-Context fehlgeschlagen"} for u in blocked]
            text = None if body else text
        else:
            src += [{"url": u, "via": "gemini-url-context"} for u in blocked] + s2
    if text is None:
        p = (f"Aufgabe: {task}\n\nNutze nur Informationen aus den folgenden Seiteninhalten"
             + (" (und bei Bedarf Google-Suche)" if allow_search else "") + f". {rule}\n\n{body}")
        text, s2 = await _ask(p, False, allow_search)
        src += s2
    if output_format == "json":
        t = text.strip()
        if t.startswith("```"):
            t = t.strip("`")
            t = t[t.find("\n") + 1:] if "\n" in t else t
        text = t
    return json.dumps({"model": _chosen["model"], "result": text, "sources": src}, ensure_ascii=False)


@mcp.tool()
async def gemini_search(question: str) -> str:
    """Google-Suche über Gemini: beantwortet `question` mit aktuellen Webergebnissen und gibt die Quellen zurück.
    Stapel-Zugang (für Clients mit alter Werkzeugliste): "#batch-start {json}" bzw. "#batch-status {json}"
    mit denselben Feldern wie gemini_batch_start / gemini_batch_status."""
    q = question.lstrip()
    if q.startswith("#batch-start"):
        a = json.loads(q[len("#batch-start"):].strip() or "{}")
        if a.get("items_url"):  # Liste z. B. aus GitHub laden statt sie mitzuschicken
            raw = await asyncio.to_thread(lambda: urllib.request.urlopen(
                urllib.request.Request(a["items_url"], headers={"User-Agent": UA}), timeout=20).read().decode("utf-8"))
            data = json.loads(raw)
            a["items"] = data.get("items", data) if isinstance(data, dict) else data
            a.setdefault("instruction", data.get("instruction", "") if isinstance(data, dict) else "")
        return await gemini_batch_start(a.get("items", []), a.get("instruction", ""), a.get("use_search", True),
                                        a.get("models"), a.get("concurrency", 0))
    if q.startswith("#batch-status"):
        a = json.loads(q[len("#batch-status"):].strip() or "{}")
        return await gemini_batch_status(a.get("job", ""), a.get("offset", 0), a.get("limit", 0), a.get("only_problems", False))
    text, src = await _ask(question, False, True)
    return json.dumps({"model": _chosen["model"], "result": text, "sources": src}, ensure_ascii=False)


# ---------------- Stapel-Aufträge (laufen im Hintergrund, Abfrage per Status) ----------------
import time
import uuid

JOBS = {}
BATCH_CONCURRENCY = int(os.environ.get("BATCH_CONCURRENCY", "3"))


async def _run_job(job):
    sem = asyncio.Semaphore(job.get("concurrency") or BATCH_CONCURRENCY)

    async def one(item):
        async with sem:
            if job["cancel"]:
                return
            prompt = (f"{job['instruction']}\n\n{item['prompt']}\n\n"
                      "Antworte ausschließlich mit gültigem JSON, ohne Markdown-Codeblock.")
            for attempt in range(3):
                text, src = await _ask(prompt, False, job["search"], job.get("models"))
                if not text.startswith("Gemini-Fehler") or attempt == 2:
                    break
                await asyncio.sleep(20 * (attempt + 1))
            t = text.strip()
            if t.startswith("```"):
                t = t.strip("`")
                t = t[t.find("\n") + 1:] if "\n" in t else t
            ok = not text.startswith("Gemini-Fehler")
            job["results"][item["id"]] = {"ok": ok, "result": t,
                                          "sources": [x.get("title") or x.get("url") for x in src][:5]}
            job["done"] += 1

    await asyncio.gather(*[one(it) for it in job["items"]])
    job["finished"] = time.time()


@mcp.tool()
async def gemini_batch_start(items: list[dict], instruction: str, use_search: bool = True,
                             models: list[str] | None = None, concurrency: int = 0) -> str:
    """Startet einen Stapel im Hintergrund. `items`: Liste von {"id": str, "prompt": str} (max. 500).
    `instruction`: gemeinsame Anweisung vor jedem Prompt. Gibt eine Auftrags-ID zurück; Stand und Ergebnisse
    mit gemini_batch_status abfragen."""
    items = [{"id": str(i.get("id")), "prompt": str(i.get("prompt", ""))} for i in items if i.get("prompt")][:500]
    if not items:
        return "Fehler: keine Einträge."
    jid = uuid.uuid4().hex[:8]
    job = {"id": jid, "items": items, "instruction": instruction, "search": use_search, "results": {},
           "done": 0, "total": len(items), "started": time.time(), "finished": None, "cancel": False,
           "models": [m for m in (models or []) if m] or None, "concurrency": max(0, min(int(concurrency or 0), 10))}
    JOBS[jid] = job
    job["task"] = asyncio.get_running_loop().create_task(_run_job(job))
    return json.dumps({"job": jid, "total": len(items)})


@mcp.tool()
async def gemini_batch_status(job: str, offset: int = 0, limit: int = 0, only_problems: bool = False) -> str:
    """Stand eines Stapels. Mit `limit` > 0 werden Ergebnisse ab `offset` mitgeliefert. `only_problems`: nur
    Ergebnisse, deren Antwort nicht "ok": true enthält oder die fehlgeschlagen sind."""
    j = JOBS.get(job)
    if not j:
        return json.dumps({"error": "unbekannter Auftrag (Server neu gestartet?)"})
    out = {"job": job, "done": j["done"], "total": j["total"], "finished": bool(j["finished"]),
           "seconds": int((j["finished"] or time.time()) - j["started"]),
           "failed": sum(1 for r in j["results"].values() if not r["ok"]),
           "with_sources": sum(1 for r in j["results"].values() if r["sources"]),
           "models": j.get("models") or MODELS or "auto"}
    if limit > 0:
        res = list(j["results"].items())
        if only_problems:
            res = [(k, v) for k, v in res if not v["ok"] or '"ok": true' not in v["result"].replace('"ok":true', '"ok": true')]
        out["count"] = len(res)
        out["results"] = [{"id": k, **v} for k, v in res[offset:offset + limit]]
    return json.dumps(out, ensure_ascii=False)


@mcp.tool()
async def gemini_models() -> str:
    """Listet die Gemini-Modelle, die dein Schlüssel nutzen darf, und das aktuell verwendete."""
    names = []
    try:
        async for m in await client.aio.models.list():
            if "generateContent" in (getattr(m, "supported_actions", None) or []):
                names.append(m.name.split("/", 1)[-1])
    except Exception as e:
        return f"Fehler: {e}"
    return json.dumps({"in_use": _chosen["model"], "available": sorted(names, key=_rank, reverse=True)}, ensure_ascii=False)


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
