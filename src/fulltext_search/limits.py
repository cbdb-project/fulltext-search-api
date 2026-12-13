"""Rate limiting: per searcher *and* global, no token required.

Design (see docs/RATE_LIMITING.md):

per searcher   token bucket (req/s)  +  cost budget (units/min)  +  concurrency cap
               + a looser shared bucket for the searcher's network block (/24, /56)
global         token bucket  +  cost budget  +  in-flight cap  +  separate cap for heavy
               (full-text) searches, with a short bounded wait before answering 503

A searcher is identified by ``identify()``.  Today that is the client IP (``X-Forwarded-For``
is honoured only from ``trusted_proxies``).  Adding tokens later means returning a different
``Identity.key`` / ``tier`` from that one function; nothing else changes.
"""
from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from .config import Config, Tier

Clock = Callable[[], float]


class Rejected(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: float, headers: dict[str, str]):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retry_after, self.headers = retry_after, headers


class Bucket:
    """Continuous-refill token bucket."""

    __slots__ = ("rate", "cap", "level", "t", "clock")

    def __init__(self, rate: float, cap: float, clock: Clock):
        self.rate, self.cap, self.clock = rate, float(cap), clock
        self.level, self.t = float(cap), clock()

    def _refill(self) -> None:
        now = self.clock()
        self.level = min(self.cap, self.level + (now - self.t) * self.rate)
        self.t = now

    def take(self, n: float = 1.0) -> bool:
        self._refill()
        if self.level >= n:
            self.level -= n
            return True
        return False

    def refund(self, n: float = 1.0) -> None:
        self.level = min(self.cap, self.level + n)

    def wait_for(self, n: float = 1.0) -> float:
        self._refill()
        return 0.0 if self.level >= n else (n - self.level) / self.rate

    @property
    def remaining(self) -> float:
        self._refill()
        return self.level


@dataclass
class Identity:
    key: str            # who is being limited (ip today; token id tomorrow)
    block: str          # shared network block key
    tier: str


@dataclass
class Ticket:
    """Held while a search runs; ``release()`` frees the concurrency slots."""
    limiter: "Limiter"
    client: "_Client"
    heavy: bool
    headers: dict[str, str]
    released: bool = False

    def release(self) -> None:
        if not self.released:
            self.released = True
            self.limiter._release(self)


class _Client:
    __slots__ = ("req", "budget", "inflight", "seen")

    def __init__(self, tier: Tier, clock: Clock):
        self.req = Bucket(tier.rate_per_sec, tier.burst, clock)
        self.budget = Bucket(tier.budget_per_min / 60.0, tier.budget_per_min, clock)
        self.inflight = 0
        self.seen = clock()


def _nets(cidrs: list[str]):
    return [ipaddress.ip_network(c, strict=False) for c in cidrs]


class Limiter:
    MAX_CLIENTS = 50_000

    def __init__(self, cfg: Config, clock: Clock = time.monotonic):
        self.cfg, self.clock, g = cfg, clock, cfg.glob
        self.g_req = Bucket(g.rate_per_sec, g.burst, clock)
        self.g_budget = Bucket(g.budget_per_min / 60.0, g.budget_per_min, clock)
        self.slots = asyncio.Semaphore(g.max_concurrent)
        self.heavy_slots = asyncio.Semaphore(g.heavy_concurrent)
        self.clients: "OrderedDict[str, _Client]" = OrderedDict()
        self.blocks: "OrderedDict[str, Bucket]" = OrderedDict()
        self.trusted = _nets(cfg.trusted_proxies)
        self.tier_nets = [(n, t.name) for t in cfg.tiers.values() for n in _nets(t.cidrs)]

    # ---- identity -------------------------------------------------------
    def identify(self, peer: str, xff: str | None, authorization: str | None = None) -> Identity:
        """Future: if ``authorization`` carries a known token, return its id and tier."""
        ip = peer
        if xff and self._is_trusted(peer):
            ip = xff.split(",")[0].strip() or peer
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            addr = ipaddress.ip_address("0.0.0.0")
        block = (ipaddress.ip_network(f"{addr}/24", strict=False) if addr.version == 4
                 else ipaddress.ip_network(f"{addr}/56", strict=False))
        tier = "anonymous"
        for net, name in self.tier_nets:
            if addr in net:
                tier = name
                break
        return Identity(key=str(addr), block=str(block), tier=tier)

    def _is_trusted(self, peer: str) -> bool:
        try:
            a = ipaddress.ip_address(peer)
        except ValueError:
            return False
        return any(a in n for n in self.trusted)

    # ---- bookkeeping ----------------------------------------------------
    def _client(self, ident: Identity, tier: Tier) -> _Client:
        c = self.clients.get(ident.key)
        if c is None:
            if len(self.clients) >= self.MAX_CLIENTS:
                self.clients.popitem(last=False)          # evict least recently seen
            c = self.clients[ident.key] = _Client(tier, self.clock)
        self.clients.move_to_end(ident.key)
        c.seen = self.clock()
        return c

    def _block(self, ident: Identity, tier: Tier) -> Bucket:
        b = self.blocks.get(ident.block)
        if b is None:
            if len(self.blocks) >= self.MAX_CLIENTS:
                self.blocks.popitem(last=False)
            f = self.cfg.glob.subnet_factor
            b = self.blocks[ident.block] = Bucket(tier.rate_per_sec * f, tier.burst * f, self.clock)
        self.blocks.move_to_end(ident.block)
        return b

    @staticmethod
    def _hdr(c: _Client, tier: Tier) -> dict[str, str]:
        rem = max(0, int(c.budget.remaining))
        reset = int(max(1, (tier.budget_per_min - c.budget.remaining) / (tier.budget_per_min / 60.0)))
        return {"RateLimit-Limit": f"{int(tier.budget_per_min)};w=60",
                "RateLimit-Remaining": str(rem), "RateLimit-Reset": str(reset)}

    # ---- the gate -------------------------------------------------------
    async def acquire(self, ident: Identity, cost: float, heavy: bool) -> Ticket:
        tier = self.cfg.tiers.get(ident.tier) or self.cfg.tiers["anonymous"]
        c, blk, g = self._client(ident, tier), self._block(ident, tier), self.cfg.glob
        cost = min(cost, tier.budget_per_min)          # a single request must be able to fit

        def reject(status, code, msg, wait):
            h = self._hdr(c, tier)
            h["Retry-After"] = str(max(1, int(wait + 0.999)))
            raise Rejected(status, code, msg, wait, h)

        taken: list[tuple[Bucket, float]] = []

        def take(b: Bucket, n: float) -> bool:
            if b.take(n):
                taken.append((b, n))
                return True
            return False

        def undo():
            for b, n in taken:
                b.refund(n)

        if not take(c.req, 1):
            reject(429, "rate_limited", "Too many requests from this client.", c.req.wait_for(1))
        if not take(blk, 1):
            undo(); reject(429, "rate_limited", "Too many requests from this network.", blk.wait_for(1))
        if not take(c.budget, cost):
            undo(); reject(429, "budget_exceeded",
                           "Search budget for this client is used up; heavier searches cost more.",
                           c.budget.wait_for(cost))
        if c.inflight >= tier.max_concurrent:
            undo(); reject(429, "too_many_concurrent", "Too many simultaneous searches from this client.", 1)
        if not take(self.g_req, 1) or not take(self.g_budget, cost):
            undo(); reject(503, "server_busy", "The service is at capacity; retry shortly.",
                           max(self.g_req.wait_for(1), self.g_budget.wait_for(cost), 1))

        # global in-flight slots: wait a bounded time, then shed load
        c.inflight += 1
        got_heavy = got_slot = False
        try:
            wait = g.queue_wait_ms / 1000
            if heavy:
                await asyncio.wait_for(self.heavy_slots.acquire(), wait)
                got_heavy = True
            await asyncio.wait_for(self.slots.acquire(), wait)
            got_slot = True
        except asyncio.TimeoutError:
            c.inflight -= 1
            if got_heavy:
                self.heavy_slots.release()
            undo()
            reject(503, "server_busy", "All search slots are busy; retry shortly.", 2)
        return Ticket(self, c, heavy, self._hdr(c, tier))

    def _release(self, t: Ticket) -> None:
        t.client.inflight -= 1
        self.slots.release()
        if t.heavy:
            self.heavy_slots.release()

    def policy(self, ident: Identity) -> dict:
        tier = self.cfg.tiers.get(ident.tier) or self.cfg.tiers["anonymous"]
        g = self.cfg.glob
        c = self.clients.get(ident.key)
        return {
            "you": {"id": ident.key, "tier": tier.name,
                    "budget_remaining": int(c.budget.remaining) if c else int(tier.budget_per_min)},
            "per_client": {"rate_per_sec": tier.rate_per_sec, "burst": tier.burst,
                           "budget_per_min": tier.budget_per_min,
                           "max_concurrent": tier.max_concurrent, "max_window": tier.max_window},
            "global": {"rate_per_sec": g.rate_per_sec, "budget_per_min": g.budget_per_min,
                       "max_concurrent": g.max_concurrent, "heavy_concurrent": g.heavy_concurrent},
            "costs": COSTS,
        }


COSTS = {"database": 0, "book": 1, "section": 2, "page": 5,
         "single_character_term": 3, "exact_total": 5, "minimum": 1,
         # lookups: one section or page = 1; section text = 1 per started block of 10 requested pages
         "lookup": 1, "section_pages_per_10": 1}


def cost_of(scopes: tuple[str, ...], single_char: bool, exact_total: bool) -> float:
    c = sum(COSTS[s] for s in scopes) or COSTS["minimum"]
    if "page" in scopes and single_char:
        c += COSTS["single_character_term"]
    if "page" in scopes and exact_total:
        c += COSTS["exact_total"]
    return max(c, COSTS["minimum"])
