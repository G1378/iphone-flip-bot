"""The small HTTP API the Chrome extension talks to. It runs inside the bot process (aiohttp is already installed
as a dependency of discord.py), so there is no extra container, and it shares the bot's database connection and
services: an import here goes through exactly the code `/buy` uses.

Endpoints (all need `Authorization: Bearer <EXTENSION_API_KEY>`):
  GET  /ext/v1/ping      check the address and the key
  GET  /ext/v1/catalog   phone models (with storage sizes and colours) and part types, for the panel's dropdowns
  POST /ext/v1/analyse   {url, title, description} -> duplicate warning, a best guess at the form, faults the text mentions
  POST /ext/v1/estimate  the profit estimate (sell value, selling costs, repair, profit, ROI, pay-up-to), read-only
  POST /ext/v1/price/refresh  {phone_model_id, storage} add to the price watchlist and fetch a price from eBay
  POST /ext/v1/import    the Bought button

Security: a single shared key (this is a one-person tool), compared in constant time; 10 wrong keys from one
address locks that address out for 5 minutes; request bodies are capped at 256 KB; photo downloads refuse
addresses on your own network. It speaks plain HTTP, so keep it to your home network or put it behind
Tailscale (see docs/BROWSER_EXTENSION.md) before using it away from home.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import time
from typing import Any, Awaitable, Callable, Optional

import httpx
from aiohttp import web
from pydantic import ValidationError

from app.db import session_scope
from app.integrations.ebay.interface import EbayApiError, EbayNotConfiguredError
from app.models.config_models import PhoneModelConfig
from app.services import config_service, listing_estimate, listing_imports, listing_photos, pricing
from app.services.listing_imports import DuplicateListingError, ImportRequest, ImportResult, ListingImportError
from app.services.orders import OrderError

logger = logging.getLogger(__name__)

API_VERSION = 1


def _error(status: int, code: str, message: str, **extra: Any) -> web.Response:
    return web.json_response({"ok": False, "code": code, "error": message, **extra}, status=status)


def _readable(err: ValidationError) -> str:
    first = err.errors()[0]
    field = ".".join(str(p) for p in first["loc"])
    return f"{field}: {first['msg']}" if field else first["msg"]


class _AuthThrottle:
    def __init__(self, limit: int = 10, window: float = 300.0):
        self.limit, self.window = limit, window
        self._fails: dict[str, list[float]] = {}

    def _recent(self, ip: str, now: float) -> list[float]:
        recent = [t for t in self._fails.get(ip, []) if now - t < self.window]
        self._fails[ip] = recent
        return recent

    def blocked(self, ip: str, now: Optional[float] = None) -> bool:
        return len(self._recent(ip, now or time.monotonic())) >= self.limit

    def record_failure(self, ip: str, now: Optional[float] = None) -> None:
        now = now or time.monotonic()
        self._recent(ip, now).append(now)


class ExtensionApi:
    def __init__(
        self, *, api_key: str, actor_id: int, host: str = "0.0.0.0", port: int = 8787,
        scope: Callable[[], Any] = session_scope,
        on_imported: Optional[Callable[[ImportResult], Awaitable[None]]] = None,
        on_deal_closed: Optional[Callable[[int], Awaitable[None]]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        ebay_client: Any = None,
    ) -> None:
        self.api_key, self.actor_id, self.host, self.port = api_key, actor_id, host, port
        self.scope = scope
        self.on_imported, self.on_deal_closed = on_imported, on_deal_closed
        self.http_client = http_client            # tests pass a mock transport here; None = a normal client per import
        self.ebay_client = ebay_client            # for price lookups; None / unconfigured = "fetch price" is unavailable
        self._price_refreshed: dict[tuple, float] = {}   # (model, storage) -> when last fetched (a 60s cooldown)
        self.throttle = _AuthThrottle()
        self._runner: Optional[web.AppRunner] = None
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- app
    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024, middlewares=[self._auth])
        app.add_routes([
            web.get("/ext/v1/ping", self.ping),
            web.get("/ext/v1/catalog", self.catalog),
            web.post("/ext/v1/analyse", self.analyse),
            web.post("/ext/v1/estimate", self.estimate),
            web.post("/ext/v1/price/refresh", self.refresh_price),
            web.post("/ext/v1/import", self.import_listing),
        ])
        return app

    @web.middleware
    async def _auth(self, request: web.Request, handler):
        ip = request.remote or "unknown"
        if self.throttle.blocked(ip):
            return _error(429, "too_many_attempts", "Too many wrong keys from this address. Wait a few minutes.")
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        if not token or not hmac.compare_digest(token.encode(), self.api_key.encode()):
            self.throttle.record_failure(ip)
            return _error(401, "unauthorised", "Wrong or missing API key.")
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except DuplicateListingError as e:
            return _error(409, "duplicate", str(e), existing=e.existing)
        except config_service.UnknownPhoneModelError as e:
            return _error(422, "unknown_model", str(e), suggestions=e.suggestions,
                          hint="Add it in Discord first with /config phone-models add, then reload the panel.")
        except EbayNotConfiguredError as e:
            return _error(422, "ebay_not_configured", str(e) or "eBay price lookups aren't set up (EBAY_CLIENT_ID / EBAY_CLIENT_SECRET).")
        except EbayApiError as e:
            return _error(502, "ebay_error", f"eBay said no: {e}")
        except (ListingImportError, OrderError, ValueError) as e:
            return _error(422, "invalid", str(e))
        except ValidationError as e:
            return _error(422, "invalid", _readable(e))
        except Exception:  # noqa: BLE001 - never leak a stack trace to the browser
            logger.exception("Extension API error on %s", request.path)
            return _error(500, "server", "Something went wrong in the bot. It has been logged.")

    # ---------------------------------------------------------------- handlers
    async def ping(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "api": API_VERSION, "app": "iphone-flip-bot"})

    async def catalog(self, request: web.Request) -> web.Response:
        async with self.scope() as session:
            data = await listing_imports.build_catalog(session)
        return web.json_response({"ok": True, **data})

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except web.HTTPException:
            raise                      # e.g. 413 body too large: keep the right status
        except Exception:  # noqa: BLE001
            raise ListingImportError("The request wasn't valid JSON.")
        if not isinstance(data, dict):
            raise ListingImportError("The request body must be a JSON object.")
        return data

    async def analyse(self, request: web.Request) -> web.Response:
        data = await self._json(request)
        url = str(data.get("url") or "")
        title = str(data.get("title") or "")[:300]
        description = str(data.get("description") or "")[:6000]
        async with self.scope() as session:
            out = await listing_imports.analyse(session, url, title, description)
        return web.json_response({"ok": True, **out})

    async def estimate(self, request: web.Request) -> web.Response:
        req = listing_estimate.EstimateRequest.model_validate(await self._json(request))
        async with self.scope() as session:
            out = await listing_estimate.estimate(session, req)
        return web.json_response({"ok": True, **out})

    PRICE_COOLDOWN = 60.0

    async def refresh_price(self, request: web.Request) -> web.Response:
        """Put this model and storage on the price watchlist and fetch its price now. Note it's the same watchlist the
        buy page scans, so the model is watched for deals from here on (that's what /pricing watch does too)."""
        data = await self._json(request)
        ebay = self.ebay_client
        if ebay is None or not getattr(ebay, "buy_apis_configured", False):
            return _error(422, "ebay_not_configured",
                          "eBay price lookups aren't set up (EBAY_CLIENT_ID and EBAY_CLIENT_SECRET in the bot's .env).")
        try:
            model_id = int(data.get("phone_model_id"))
        except (TypeError, ValueError):
            raise ListingImportError("phone_model_id: required")
        storage = config_service.normalise_storage(str(data["storage"])) if data.get("storage") else None
        key = (model_id, storage)
        async with self.scope() as session:
            model = await session.get(PhoneModelConfig, model_id)
            if model is None or not model.active:
                raise ListingImportError("That phone model isn't in the catalog any more. Reload the panel.")
            last = self._price_refreshed.get(key)
            if last is None or time.monotonic() - last > self.PRICE_COOLDOWN:
                entry = await pricing.add_to_watchlist(session, model, storage, self.actor_id)
                created = await pricing.refresh_entry(session, entry, ebay, self.actor_id)
                if not created:
                    raise ListingImportError("eBay didn't return any prices for that model and storage. Type a sell value instead.")
                self._price_refreshed[key] = time.monotonic()
            rv = await pricing.resale_value(session, model.id, storage, strict=True)
        return web.json_response({"ok": True, "amount": listing_estimate.money(rv.amount), "source": rv.source})

    async def import_listing(self, request: web.Request) -> web.Response:
        req = ImportRequest.model_validate(await self._json(request))
        async with self.scope() as session:
            result = await listing_imports.import_listing(session, req, self.actor_id)
        logger.info("Extension import: %s %s from %s", result.kind, result.internal_id, result.site_label)
        self._spawn(self._announce(result))
        self._spawn(self._save_photos(result))
        return web.json_response({"ok": True, **result.as_dict()}, status=201)

    # ---------------------------------------------------------------- after the answer has gone back
    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)          # keep a reference so it isn't garbage collected mid-run
        task.add_done_callback(self._tasks.discard)

    async def _announce(self, result: ImportResult) -> None:
        try:
            if self.on_imported:
                await self.on_imported(result)
            if self.on_deal_closed and result.closed_deal_id:
                await self.on_deal_closed(result.closed_deal_id)
        except Exception:  # noqa: BLE001 - the import already succeeded; a Discord hiccup must not look like a failure
            logger.exception("Could not announce import %s in Discord", result.internal_id)

    async def _save_photos(self, result: ImportResult) -> None:
        if not result.photo_urls:
            return
        try:
            files = await listing_photos.download_photos(result.photo_urls, result.internal_id,
                                                         referer=result.url, client=self.http_client)
            if files:
                async with self.scope() as session:
                    await listing_imports.record_photos(session, result.import_id, files)
        except Exception:  # noqa: BLE001
            logger.exception("Saving photos for %s failed", result.internal_id)

    async def wait_idle(self) -> None:
        """Wait for the background work of imports already answered (used by tests and at shutdown)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self._runner = web.AppRunner(self.build_app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        logger.info("Browser-extension API listening on %s:%s", self.host, self.port)

    async def stop(self) -> None:
        try:
            await asyncio.wait_for(self.wait_idle(), timeout=20)
        except asyncio.TimeoutError:
            pass
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
