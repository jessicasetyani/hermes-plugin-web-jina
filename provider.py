"""Jina (Search + Reader) web backend for Hermes — tuned build.

v1.5.0 fallback chain (10 Dec 2026): Jina -> You.com (keyed, via the enabled
`web-you` plugin) -> Hermes' own keyless ring. You.com is tried inside this
provider so a Jina failure (401/402/429/5xx/timeout/bot-wall/thin) still returns
content, annotated with `fallback_from` + `backend_error` (search) or
`metadata.fallback_from` + `metadata.jina_error` (extract). When You.com also
fails, the ORIGINAL Jina error is returned so Hermes' keyless rescue still runs.
Disable the whole rung by disabling the `web-you` plugin.

v1.4.0 tuning (measured 10 Dec 2026, real calls against the live key):
  * extract() fans out across URLs (bounded pool) — 13.6s -> 5.0s on 4 URLs.
  * one shared keep-alive httpx.Client instead of a fresh TLS handshake per call.
  * thin-output recovery ladder: fresh re-fetch (X-No-Cache), then X-Engine: browser,
    before reporting failure — iso.org/standard/27001 went 454 -> 9,047 chars on the
    fresh fetch, i.e. a stale cached copy was the whole problem.
  * bot-wall classification: Cloudflare/anti-bot pages report `blocked_by_bot_wall`
    instead of a misleading "too thin". A challenge served on the FIRST call is
    re-fetched once with X-No-Cache (Jina's cache can hold a challenge while the live
    page is fine — iso.org: 454 chars cached vs 9,047 fresh); only a challenge that
    survives the fresh fetch stops the ladder. Measured on peraturan.bpk.go.id:
    298 / 496 / 605 chars across default, browser, browser+timeout30 — all
    "Just a moment...", so that page ends as blocked_by_bot_wall, not retried again.
  * 429 honours Retry-After; 5xx and transport errors retry once with backoff+jitter.
  * connect/read timeouts split so a dead route fails in ~10s, not a flat 60s.

Official usage (https://jina.ai/reader; entry docs https://s.jina.ai/docs
and https://r.jina.ai/docs):
  search : GET {search_base}/search?q={query}&num={n}  (Accept: application/json)
           -> {code, status, data: [{title, url, description, content, usage}], meta}
  reader : GET {reader_base}/{url}  (Authorization: Bearer ***) -> markdown text

Env (JINA_ prefix; JINA_API_KEY matches the existing BWS secret name):
  JINA_API_KEY          (required — via BWS or .env, whichever the machine uses)
  JINA_SEARCH_BASE_URL  (optional override, default https://s.jina.ai)
  JINA_READER_BASE_URL  (optional override, default https://r.jina.ai)
Two vars (not one) because Jina runs two distinct services on two hosts,
unlike You.com's single host. Plugin appends paths itself.

Rate limits (jina.ai/reader, keyed): s.jina.ai 100 RPM, r.jina.ai 500 RPM on the
free-key tier (paid/premium higher). Search bills from 10k tokens per call and
measured ~20k; _EXTRACT_WORKERS=4 keeps one operator well inside both caps.
Every new API key starts with 10M free tokens, so token burn (not RPM) is the
real ceiling — the search path logs "Jina search tokens=... hits=..." each call.

Reader best-practice options (https://jina.ai/reader) are opt-in via
`extract(urls, **kwargs)`; defaults stay minimal except X-Retain-Images: none
(text research does not need image tokens — pass retain_images=True to keep them).
Supported kwargs (unknown kwargs ignored per ABC contract):
  target_selector  -> X-Target-Selector (e.g. "article, .main-content")
  wait_for_selector -> X-Wait-For-Selector (JS-heavy pages)
  remove_selector  -> X-Remove-Selector (e.g. "nav, footer, .sidebar")
  timeout          -> X-Timeout (server-side seconds; httpx gets +30s buffer)
  token_budget     -> X-Token-Budget (guardrail, request fails if exceeded)
  no_cache         -> X-No-Cache: true (bypass cache; default uses cache)
  cache_tolerance  -> X-Cache-Tolerance (seconds; 0 = fresh)
  locale           -> X-Locale (e.g. "id" — do NOT default, generic backend)
  engine           -> X-Engine (default/quality — leave default normally)
  user_agent       -> X-User-Agent | referer -> X-Referer
  retain_images    -> True keeps images; default strips them (hemat token)
  with_links_summary / with_images_summary -> X-With-Links-Summary/-Images
  respond_with     -> X-Respond-With (e.g. "jina-ocr-v1" — 40x token, pakai
                      hanya untuk dokumen kompleks; biaya tinggi)
"""

from __future__ import annotations

import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import httpx

from agent.web_search_provider import WebSearchProvider, get_provider_env

logger = logging.getLogger(__name__)

_DEFAULT_SEARCH_BASE = "https://s.jina.ai"
_DEFAULT_READER_BASE = "https://r.jina.ai"
_MIN_EXTRACT_CHARS = 500
_SEARCH_CAP = 10
_KEY_DOC_URL = "https://jina.ai/reader"

# Timeouts split so a dead route fails in ~10s instead of hanging a flat 60s.
_SEARCH_TIMEOUT = httpx.Timeout(connect=10.0, read=45.0, write=15.0, pool=10.0)
_READER_TIMEOUT = httpx.Timeout(connect=10.0, read=90.0, write=15.0, pool=10.0)

# Bounded fan-out: 4 keeps one operator inside s.jina.ai 100 RPM / r.jina.ai 500 RPM.
_EXTRACT_WORKERS = 4
_MAX_ATTEMPTS = 3  # initial + 2 retries, only for 429 / 5xx / transport

# A page answering with one of these is behind a bot wall: a different engine or a
# fresh fetch does not help (measured: peraturan.bpk.go.id, all variants ~300-600 chars).
_BOT_WALL_MARKERS = (
    "just a moment",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "checking your browser before accessing",
    "verify you are human",
    "cf-browser-verification",
    "access denied",
)


try:  # scoped-secret gate: in a multiplexed gateway, worker threads lose the profile scope
    from agent.secret_scope import UnscopedSecretError as _UnscopedSecretError
except Exception:  # older builds without the scoped gate — stay permissive
    _UnscopedSecretError = Exception  # type: ignore[assignment,misc]

_OPTIONAL_ENV_ERRORS: "tuple[type[BaseException], ...]" = (
    _UnscopedSecretError if isinstance(_UnscopedSecretError, type) else Exception,
)


def _optional_env(name: str, default: str) -> str:
    """Optional override lookup that never raises.

    `get_provider_env` consults the profile secret scope first. In a multiplexed
    gateway a ThreadPoolExecutor worker has no scope bound, so it raises
    UnscopedSecretError *before* the .env fallback is reached. A base-URL override
    is optional by definition: a scoped miss must degrade to the built-in default,
    not fail the extract. Credentials stay strict — see _api_key().
    """
    try:
        val = (get_provider_env(name) or "").strip()
    except _OPTIONAL_ENV_ERRORS as exc:
        logger.debug("optional env %s unavailable (%s); using default", name, type(exc).__name__)
        return default
    return val or default


def _search_base() -> str:
    return _optional_env("JINA_SEARCH_BASE_URL", _DEFAULT_SEARCH_BASE).rstrip("/")


def _reader_base() -> str:
    return _optional_env("JINA_READER_BASE_URL", _DEFAULT_READER_BASE).rstrip("/")


def _api_key() -> str:
    return (get_provider_env("JINA_API_KEY") or "").strip()


def _missing_key_error() -> str:
    return "JINA_API_KEY is not set (BWS secret or ~/.hermes/.env)"


_client_singleton: Optional[httpx.Client] = None


def _client() -> httpx.Client:
    """One keep-alive client for the whole process (httpx.Client is thread-safe)."""
    global _client_singleton
    if _client_singleton is None:
        _client_singleton = httpx.Client(
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6, keepalive_expiry=30.0),
            follow_redirects=True,
        )
    return _client_singleton


def _retry_after(resp: httpx.Response) -> float:
    """Seconds from Retry-After (numeric form only); 0 when absent or garbled."""
    try:
        return max(0.0, float(str(resp.headers.get("retry-after", "")).strip()))
    except (TypeError, ValueError):
        return 0.0


def _backoff(attempt: int) -> float:
    """Exponential backoff with jitter: ~1.5s, 3s, 6s — capped at 8s."""
    return min(8.0, 1.5 * (2 ** (attempt - 1))) * (0.75 + random.random() / 2)


def _request(
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]],
    timeout: httpx.Timeout,
) -> httpx.Response:
    """GET with retries on 429 (honouring Retry-After), 5xx and transport errors."""
    last_exc: Optional[Exception] = None
    resp: Optional[httpx.Response] = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            resp = _client().get(url, headers=headers, params=params, timeout=timeout)
        except httpx.HTTPError as exc:  # transport / timeout: one extra try only
            last_exc = exc
            if attempt >= 2:
                raise
            time.sleep(_backoff(attempt))
            continue
        if resp.status_code == 429 and attempt < _MAX_ATTEMPTS:
            wait = _retry_after(resp) or _backoff(attempt)
            logger.warning("Jina 429; sleeping %.1fs (attempt %d)", wait, attempt)
            time.sleep(wait)
            continue
        if resp.status_code >= 500 and attempt < _MAX_ATTEMPTS:
            time.sleep(_backoff(attempt))
            continue
        return resp
    if last_exc:
        raise last_exc
    assert resp is not None
    return resp


# --- reader kwargs -> Jina headers (best-practice opt-in, defaults minimal) ---

_READER_KWARG_HEADERS = {
    "target_selector": "X-Target-Selector",
    "wait_for_selector": "X-Wait-For-Selector",
    "remove_selector": "X-Remove-Selector",
    "timeout": "X-Timeout",
    "token_budget": "X-Token-Budget",
    "cache_tolerance": "X-Cache-Tolerance",
    "locale": "X-Locale",
    "engine": "X-Engine",
    "user_agent": "X-User-Agent",
    "referer": "X-Referer",
    "respond_with": "X-Respond-With",
    "with_links_summary": "X-With-Links-Summary",
    "with_images_summary": "X-With-Images-Summary",
}


def _reader_headers(
    api_key: str,
    kwargs: Dict[str, Any],
    *,
    no_cache: bool = False,
    engine: Optional[str] = None,
) -> Dict[str, str]:
    """Build Reader headers: auth + opt-in best-practice headers.

    Unknown kwargs are ignored (ABC contract). Explicit `X-...` keys in kwargs
    pass through verbatim. Images are stripped by default (text research does
    not need them); pass retain_images=True to keep them.
    """
    headers: Dict[str, str] = {"Authorization": f"Bearer {api_key}"}
    for kw, header in _READER_KWARG_HEADERS.items():
        if kw in kwargs and kwargs[kw] not in (None, ""):
            headers[header] = str(kwargs[kw])
    for k, v in kwargs.items():
        if k.startswith("X-") and v not in (None, ""):
            headers[k] = str(v)
    if kwargs.get("retain_images") is not True and "X-Retain-Images" not in headers:
        headers["X-Retain-Images"] = "none"
    if no_cache or kwargs.get("no_cache") is True:
        headers["X-No-Cache"] = "true"
    if engine:
        headers["X-Engine"] = engine
    return headers


def _reader_http_timeout(kwargs: Dict[str, Any]) -> httpx.Timeout:
    try:
        server_timeout = int(str(kwargs.get("timeout", "") or "0"))
    except (TypeError, ValueError):
        server_timeout = 0
    if server_timeout > 0:
        return httpx.Timeout(connect=10.0, read=float(server_timeout + 30), write=15.0, pool=10.0)
    return _READER_TIMEOUT


def _looks_bot_walled(text: str) -> bool:
    low = (text or "")[:2000].lower()
    return any(marker in low for marker in _BOT_WALL_MARKERS)


def _classify_error(status: int, body: str) -> str:
    snippet = (body or "").strip()[:300]
    if _looks_bot_walled(body):
        return (
            f"Jina blocked_by_bot_wall: target answered an anti-bot/Cloudflare challenge (HTTP {status}) "
            f"— retrying Jina immediately will not help; retry later or route through browser_exec. Body: {snippet[:160]}"
        )
    return f"Jina reader failed: HTTP {status} {snippet}".strip()


_you_provider_cache: Optional[Any] = None


def _you_provider() -> Optional[Any]:
    """You.com provider (the `web-you` plugin) — fallback #1 when a Jina call fails.

    Resolved through the search registry so it is the same instance Hermes uses,
    and only when that plugin is enabled AND YDC_API_KEY is present. The keyless
    ring stays below this in Hermes' own one-shot rescue.
    """
    global _you_provider_cache
    if _you_provider_cache is not None:
        return _you_provider_cache
    try:
        from agent.web_search_registry import get_provider

        cand = get_provider("you")
        _you_provider_cache = cand if (cand is not None and cand.is_available()) else None
    except Exception as exc:  # plugin disabled or registry not ready
        logger.debug("You.com fallback unavailable: %s", exc)
        _you_provider_cache = None
    return _you_provider_cache


class JinaProvider(WebSearchProvider):
    """Jina Search + Reader backend (v1.5.0 — tuned, You.com fallback #1)."""

    name = "jina"

    def is_available(self) -> bool:
        return bool(_api_key())

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return True

    # --- search ---

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        """Jina first; You.com (keyed) as fallback #1 when Jina fails this call."""
        res = self._search_jina(query, limit)
        if res.get("success"):
            return res
        you = _you_provider()
        if you is None:
            return res
        try:
            alt = you.search(query, limit)
        except Exception as exc:  # noqa: BLE001 — fallback must never mask the original error
            logger.warning("You.com fallback search failed: %s", exc)
            return res
        if not alt.get("success"):
            return res  # original Jina error is the one worth showing
        data = alt.setdefault("data", {})
        data["fallback_from"] = "jina"
        data["backend_error"] = (
            f"Jina failed this call ({(res.get('error') or 'unknown error')[:200]}); result served by You.com"
        )
        logger.warning("web_search via you (jina failed: %s)", (res.get("error") or "")[:120])
        return alt

    def _search_jina(self, query: str, limit: int = 5) -> Dict[str, Any]:
        api_key = _api_key()
        if not api_key:
            return {"success": False, "error": _missing_key_error()}
        count = max(1, min(int(limit or 5), _SEARCH_CAP))
        try:
            resp = _request(
                f"{_search_base()}/search",
                {"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                {"q": query, "num": count},
                _SEARCH_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            logger.warning("Jina search transport error: %s", exc)
            return {"success": False, "error": f"Jina search failed: {exc}"}
        if resp.status_code >= 400:
            return {"success": False, "error": (resp.text or "").strip()[:300] or f"HTTP {resp.status_code}"}
        try:
            payload = resp.json()
        except ValueError:
            return {"success": False, "error": f"Jina search returned non-JSON (HTTP {resp.status_code})"}
        result = _normalize_search(payload, count)
        usage = payload.get("meta", {}).get("usage", {}) if isinstance(payload, dict) else {}
        if usage:
            logger.info("Jina search tokens=%s hits=%d", usage.get("tokens"), len(result["data"]["web"]))
        return result

    # --- extract (Reader) ---

    def extract(self, urls: List[str], **kwargs: Any) -> List[Dict[str, Any]]:
        api_key = _api_key()
        if not api_key:
            return [{"url": u, "title": "", "content": "", "error": _missing_key_error()} for u in urls]
        kw = {k: v for k, v in kwargs.items() if k != "format"}  # Hermes passes format=; unused here
        if not urls:
            return []
        workers = min(_EXTRACT_WORKERS, len(urls))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jina-extract") as pool:
            return list(pool.map(lambda u: self._extract_one(u, api_key, kw), urls))

    def _fetch_reader(self, url: str, api_key: str, kw: Dict[str, Any], timeout: httpx.Timeout) -> Tuple[int, str]:
        headers = _reader_headers(api_key, kw)
        resp = _request(f"{_reader_base()}/{url}", headers, None, timeout)
        return resp.status_code, resp.text or ""

    def _extract_one(self, url: str, api_key: str, kw: Dict[str, Any]) -> Dict[str, Any]:
        """Jina ladder first; You.com contents as fallback #1 for that URL."""
        doc = self._extract_jina_one(url, api_key, kw)
        if doc.get("content"):
            return doc
        you = _you_provider()
        if you is None:
            return doc
        try:
            alt = you.extract([url])
        except Exception as exc:  # noqa: BLE001 — keep the Jina verdict when the fallback breaks
            logger.warning("You.com fallback extract failed on %s: %s", url, exc)
            return doc
        if alt and alt[0].get("content"):
            served = alt[0]
            logger.warning("web_extract via you on %s (jina: %s)", url, (doc.get("error") or "")[:120])
            if doc.get("error"):
                served.setdefault("metadata", {})
                if isinstance(served["metadata"], dict):
                    served["metadata"]["fallback_from"] = "jina"
                    served["metadata"]["jina_error"] = doc["error"][:300]
            return served
        return doc

    def _extract_jina_one(self, url: str, api_key: str, kw: Dict[str, Any]) -> Dict[str, Any]:
        """Fetch one URL with the recovery ladder.

        Order matters: a Cloudflare challenge can come from Jina's *cache* while the
        live page is fine (measured: iso.org/standard/27001 returned a 454-char
        challenge from cache and 9,047 chars on a fresh fetch), so the fresh re-fetch
        runs BEFORE a bot-wall verdict. Only a challenge that survives a fresh fetch
        is treated as a real bot wall — and then Jina is not retried further.
        """
        timeout = _reader_http_timeout(kw)
        try:
            status, body = self._fetch_reader(url, api_key, kw, timeout)
            if status < 400 and len(body.strip()) >= _MIN_EXTRACT_CHARS:
                return {"url": url, "title": "", "content": body}

            # Rung 1: a cached copy can be stale / a cached challenge — force a fresh render.
            if kw.get("no_cache") is not True:
                logger.info("Jina short (%d chars) on %s — retrying fresh", len(body.strip()), url)
                status2, body2 = self._fetch_reader(url, api_key, {**kw, "no_cache": True}, timeout)
                if status2 < 400 and len(body2.strip()) >= _MIN_EXTRACT_CHARS:
                    return {"url": url, "title": "", "content": body2}
                if len(body2.strip()) > len(body.strip()):
                    body, status = body2, status2

            # A challenge that survives a fresh fetch will not improve — stop, classify, save calls.
            if _looks_bot_walled(body):
                logger.info("Jina bot wall on %s — no further retry", url)
                return {"url": url, "title": "", "content": "", "error": _classify_error(status, body)}

            # Rung 2: let Jina run the full browser engine for JS-only pages.
            if str(kw.get("engine", "")).lower() != "browser":
                logger.info("Jina still thin (%d chars) on %s — retrying engine=browser", len(body.strip()), url)
                status3, body3 = self._fetch_reader(url, api_key, {**kw, "no_cache": True, "engine": "browser"}, timeout)
                if status3 < 400 and len(body3.strip()) >= _MIN_EXTRACT_CHARS:
                    return {"url": url, "title": "", "content": body3}
                if _looks_bot_walled(body3):
                    return {"url": url, "title": "", "content": "", "error": _classify_error(status3, body3)}
                if len(body3.strip()) > len(body.strip()):
                    body, status = body3, status3

            if status >= 400 and not body.strip():
                return {"url": url, "title": "", "content": "", "error": _classify_error(status, body)}
            return {
                "url": url,
                "title": "",
                "content": "",
                "error": (
                    f"Jina reader too thin ({len(body.strip())} chars < {_MIN_EXTRACT_CHARS}) after "
                    "fresh fetch + browser engine — treated as failure, not success"
                ),
            }
        except httpx.HTTPError as exc:
            logger.warning("Jina extract transport error on %s: %s", url, exc)
            return {"url": url, "title": "", "content": "", "error": f"Jina reader failed: {exc}"}
        except Exception as exc:  # noqa: BLE001 — one URL must never kill the batch
            logger.warning("Jina extract error on %s: %s", url, exc)
            return {"url": url, "title": "", "content": "", "error": f"Jina reader failed: {exc}"}

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": "Jina",
            "badge": "paid",
            "tag": "Jina Search + Reader. Requires JINA_API_KEY.",
            "env_vars": [
                {"key": "JINA_API_KEY", "prompt": "Jina API key", "url": _KEY_DOC_URL},
                {"key": "JINA_SEARCH_BASE_URL", "prompt": "Search base override (optional)", "url": _KEY_DOC_URL},
                {"key": "JINA_READER_BASE_URL", "prompt": "Reader base override (optional)", "url": _KEY_DOC_URL},
            ],
            "docs_url": _KEY_DOC_URL,
        }


def _normalize_search(payload: Dict[str, Any], count: int) -> Dict[str, Any]:
    """Map {data: [{title,url,description}]} to the tool envelope.

    `content` (measured ~40KB/hit) is deliberately dropped: forwarding it would
    cost ~10k tokens per hit for text the tool never surfaces.
    """
    web = []
    items = payload.get("data", []) if isinstance(payload, dict) else []
    for i, item in enumerate(items[:count] or []):
        if not isinstance(item, dict):
            continue
        web.append(
            {
                "title": str(item.get("title", "") or ""),
                "url": str(item.get("url", "") or ""),
                "description": str(item.get("description", "") or ""),
                "position": i + 1,
            }
        )
    return {"success": True, "data": {"web": web}}
