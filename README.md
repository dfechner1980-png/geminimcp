# Gemini-Recherche als MCP-Server (für Unraid)

Ein kleiner Server, über den Claude Webseiten von **Google Gemini** auslesen lässt.
Gemini holt die Seiten (URL-Context) bzw. sucht bei Google, Claude bekommt das Ergebnis direkt als JSON.

Werkzeuge, die Claude danach sieht:

| Werkzeug | Zweck |
|---|---|
| `gemini_extract` | liest bis zu 20 Webseiten und liefert genau die gewünschten Daten (Standard: JSON) |
| `gemini_search` | Google-Suche über Gemini, Antwort mit Quellen |

---

## 1. Gemini-Schlüssel und Token besorgen

1. **Gemini-API-Schlüssel:** in Google AI Studio (aistudio.google.com) → *Get API key* → Schlüssel erstellen.
2. **Zugangstoken** für den Server erzeugen (im Unraid-Terminal):
   ```
   openssl rand -hex 32
   ```
   Den Wert gut aufheben – ihn trägst du gleich im Container **und** in claude.ai ein.

## 2. Container auf Unraid starten

Das Repository nach `/mnt/user/appdata/gemini-mcp` holen, z. B. im Unraid-Terminal:

```
git clone https://github.com/dfechner1980-png/geminimcp /mnt/user/appdata/gemini-mcp
```

Später aktualisieren: `cd /mnt/user/appdata/gemini-mcp && git pull`, dann Bild neu bauen und Container neu starten.
Dann im Unraid-Terminal:

```
cd /mnt/user/appdata/gemini-mcp
docker build -t gemini-mcp .
docker run -d --name gemini-mcp --restart unless-stopped \
  -p 8765:8080 \
  -e GEMINI_API_KEY="DEIN_GEMINI_SCHLUESSEL" \
  -e MCP_TOKEN="DEIN_TOKEN" \
  gemini-mcp
```

Prüfen: `curl http://localhost:8765/health` → `ok`.

*(Mit dem Plugin „Docker Compose Manager“ geht es auch über `docker-compose.yml`; dort Schlüssel,
Token und ggf. den Port 8080 → 8765 anpassen.)*

Empfohlen: `-e GEMINI_MODEL="…"` mit den Modellen, für die dein Schlüssel Kontingent hat (AI Studio → Rate limit),
als kommagetrennte Liste in Wunschreihenfolge, z. B. `gemini-3.5-flash-lite,gemini-3.8-flash,gemini-3.6-flash,gemini-4-hydrogen`.
Ist ein Modell überlastet oder sein Kontingent erschöpft, nimmt der Server das nächste. Ohne Angabe wählt er selbst
(Werkzeug `gemini_models` zeigt, was dein Schlüssel kennt).

## 3. Von außen erreichbar machen (ohne Portfreigabe)

Claude ruft den Server aus Anthropics Cloud auf, nicht von deinem PC aus. Er braucht daher eine
öffentliche **HTTPS**-Adresse. Mit Starlink gehen Portfreigaben meist nicht – deshalb ein Tunnel:

**Variante A – Tailscale Funnel** (kostenlos, keine eigene Domain nötig)
1. Tailscale auf Unraid einrichten (Unraid 7 hat es eingebaut, sonst Plugin „Tailscale“) und anmelden.
2. In der Tailscale-Verwaltung für den Unraid-Rechner *Funnel* erlauben (HTTPS-Zertifikate aktivieren).
3. Im Unraid-Terminal:
   ```
   tailscale funnel --bg 8765
   ```
4. Die angezeigte Adresse merken, z. B. `https://tower.dein-tailnet.ts.net`.

**Variante B – Cloudflare Tunnel** (wenn du eine eigene Domain bei Cloudflare hast)
Container `cloudflared` anlegen, Tunnel auf `http://UNRAID-IP:8765` zeigen lassen, z. B. als `gemini.deinedomain.de`.

## 4. In claude.ai als Connector eintragen

1. claude.ai → **Anpassen → Connectors** → **+** → **Eigenen Connector hinzufügen**.
2. **URL:** deine Tunnel-Adresse mit `/mcp` am Ende, z. B. `https://tower.dein-tailnet.ts.net/mcp`
3. Unter **Request headers** einen Header anlegen:
   - Name: `Authorization`
   - Wert: `Bearer DEIN_TOKEN`
4. Speichern, dann im Chat den Connector aktivieren.

Danach kann Claude `gemini_extract` und `gemini_search` direkt aufrufen.

## Sicherheit

- Ohne das richtige Token antwortet der Server nur mit `401`. Nur `/health` ist offen (liefert „ok“).
- Der Gemini-Schlüssel bleibt im Container; Claude sieht ihn nie.
- Token oder Schlüssel ändern: Container mit neuen Werten neu starten (`docker rm -f gemini-mcp`, dann Schritt 2).
- Kosten: Gemini rechnet über deinen Schlüssel ab; im kostenlosen Kontingent gelten Tageslimits.
