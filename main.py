"""
CitaBot ⵣ — Backend API v2.0
Checks the public Spanish government appointment page.
Reads only the publicly accessible HTML — same as opening it in a browser.
"""

from fastapi import FastAPI, Query, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import httpx
import asyncio
import time
from datetime import datetime, timezone
from collections import defaultdict

app = FastAPI(title="CitaBot ⵣ API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)

# ── Simple in-memory rate limiter (per IP) ──
RATE_LIMIT = 12          # max requests per window
RATE_WINDOW = 60         # seconds
_rate_store: dict = defaultdict(list)

def is_rate_limited(ip: str) -> bool:
    now = time.time()
    _rate_store[ip] = [t for t in _rate_store[ip] if now - t < RATE_WINDOW]
    if len(_rate_store[ip]) >= RATE_LIMIT:
        return True
    _rate_store[ip].append(now)
    return False

# ── HTTP client headers (mimic a real browser) ──
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,ar;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control":   "no-cache",
    "Connection":      "keep-alive",
    "DNT":             "1",
}

BASE = "https://icp.administracionelectronica.gob.es/icpplus/citar"

# Phrases found in the HTML when NO slots exist
NO_SLOT = [
    "no hay citas disponibles",
    "no existen citas disponibles",
    "no quedan citas",
    "en este momento no hay",
    "no se puede obtener cita",
    "no hay ninguna cita",
    "actualmente no hay citas",
    "no hay cita",
    "sin citas",
]

# Phrases found when slots ARE available
HAS_SLOT = [
    "seleccione una fecha",
    "elija una fecha",
    "seleccione día",
    "fecha y hora",
    "horas disponibles",
    "siguiente disponible",
    "hora disponible",
    "elegir fecha",
    "seleccionar fecha",
]

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def _portal_code(code: str) -> str:
    """Tortosa shares Tarragona's portal (43)."""
    return "43" if code.upper() == "43T" else code

async def _fetch_one(city_code: str) -> dict:
    code = _portal_code(city_code)
    url  = f"{BASE}?p={code}"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=8.0, read=18.0, write=5.0, pool=5.0),
            follow_redirects=True,
            headers=HEADERS,
        ) as client:
            resp = await client.get(url)

        if resp.status_code != 200:
            return {"available": False, "status": "http_error",
                    "message": f"HTTP {resp.status_code}", "checked_at": _now()}

        html = resp.text.lower()

        for phrase in NO_SLOT:
            if phrase in html:
                return {"available": False, "status": "checked",
                        "message": "no_slots", "checked_at": _now()}

        for phrase in HAS_SLOT:
            if phrase in html:
                booking_url = f"{BASE}?p={code}"
                return {"available": True, "status": "checked",
                        "message": "slots_found",
                        "booking_url": booking_url,
                        "checked_at": _now()}

        return {"available": False, "status": "checked",
                "message": "unclear", "checked_at": _now()}

    except httpx.TimeoutException:
        return {"available": False, "status": "timeout",
                "message": "Request timed out", "checked_at": _now()}
    except httpx.RequestError as exc:
        return {"available": False, "status": "error",
                "message": str(exc), "checked_at": _now()}


# ══════════════════════════════
# ROUTES
# ══════════════════════════════

@app.get("/")
async def root():
    return {
        "service": "CitaBot ⵣ API",
        "version": "2.0.0",
        "status":  "running",
        "docs":    "/docs",
    }

@app.get("/health")
async def health():
    return {"ok": True, "time": _now()}

@app.get("/check")
async def check(
    request: Request,
    city: str = Query(..., description="Province code, e.g. 28 for Madrid"),
    proc: str = Query("huella", description="Procedure type (informational label)"),
):
    """Check appointment availability for one province."""
    ip = request.client.host
    if is_rate_limited(ip):
        raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")

    result = await _fetch_one(city)
    return {**result, "province": city, "procedure": proc}

@app.get("/check-multiple")
async def check_multiple(
    request: Request,
    cities: str = Query(..., description="Comma-separated province codes, max 8"),
    proc:   str = Query("huella"),
):
    """Check up to 8 provinces in parallel."""
    ip = request.client.host
    if is_rate_limited(ip):
        raise HTTPException(status_code=429, detail="Too many requests.")

    codes = [c.strip() for c in cities.split(",") if c.strip()][:8]
    if not codes:
        raise HTTPException(status_code=400, detail="No valid city codes provided.")

    tasks   = [_fetch_one(c) for c in codes]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    out = []
    for i, r in enumerate(results):
        if isinstance(r, Exception):
            out.append({"available": False, "status": "error",
                        "message": str(r), "province": codes[i], "procedure": proc,
                        "checked_at": _now()})
        else:
            out.append({**r, "province": codes[i], "procedure": proc})

    return {
        "results":       out,
        "any_available": any(r.get("available") for r in out),
        "checked_at":    _now(),
        "total":         len(out),
    }
