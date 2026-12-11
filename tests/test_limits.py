import asyncio

import pytest

from fulltext_search.limits import Limiter, Rejected, cost_of


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def mk(cfg, clock=None):
    return Limiter(cfg, clock or Clock())


def acq(lim, ident, cost=1, heavy=False):
    return asyncio.run(lim.acquire(ident, cost, heavy))


def test_identity_uses_xff_only_from_trusted_proxy(cfg):
    lim = mk(cfg)
    assert lim.identify("127.0.0.1", "8.8.8.8, 10.0.0.1").key == "8.8.8.8"
    assert lim.identify("9.9.9.9", "8.8.8.8").key == "9.9.9.9"       # spoof attempt ignored
    assert lim.identify("127.0.0.1", None).tier == "dev"
    assert lim.identify("8.8.8.8", None).tier == "anonymous"


def test_per_client_rate_limit_then_refill(cfg):
    clock = Clock()
    lim = mk(cfg, clock)
    me = lim.identify("1.2.3.4", None)
    for _ in range(3):
        acq(lim, me).release()
    with pytest.raises(Rejected) as e:
        acq(lim, me)
    assert e.value.status == 429 and e.value.code == "rate_limited" and "Retry-After" in e.value.headers
    clock.t += 1.1
    acq(lim, me).release()


def test_budget_makes_fulltext_cost_more(cfg):
    cfg.tiers["anonymous"].burst = 100
    lim = mk(cfg)
    me = lim.identify("1.2.3.4", None)
    cost = cost_of(("page",), False, False)            # 5 units against a 60/min budget
    for _ in range(12):
        acq(lim, me, cost).release()
    with pytest.raises(Rejected) as e:
        acq(lim, me, cost)
    assert e.value.code == "budget_exceeded"


def test_one_client_cannot_hold_more_than_its_concurrency(cfg):
    cfg.tiers["anonymous"].burst = 100

    async def go():
        lim = mk(cfg)
        me = lim.identify("1.2.3.4", None)
        a, b = await lim.acquire(me, 1, False), await lim.acquire(me, 1, False)
        with pytest.raises(Rejected) as e:
            await lim.acquire(me, 1, False)
        assert e.value.code == "too_many_concurrent"
        a.release()
        b.release()
        (await lim.acquire(me, 1, False)).release()
    asyncio.run(go())


def test_global_heavy_slots_shed_load(cfg):
    cfg.glob.heavy_concurrent, cfg.glob.queue_wait_ms = 1, 50
    for t in cfg.tiers.values():
        t.burst, t.max_concurrent = 100, 10

    async def go():
        lim = mk(cfg)
        a = await lim.acquire(lim.identify("1.1.1.1", None), 1, True)
        other = lim.identify("2.2.2.2", None)
        with pytest.raises(Rejected) as e:
            await lim.acquire(other, 1, True)
        assert e.value.status == 503 and e.value.code == "server_busy"
        (await lim.acquire(other, 1, False)).release()    # the light lane stays open
        a.release()
        (await lim.acquire(other, 1, True)).release()
    asyncio.run(go())


def test_rejection_does_not_leak_tokens(cfg):
    cfg.glob.rate_per_sec, cfg.glob.burst = 1, 1
    lim = mk(cfg)
    a, b = lim.identify("1.1.1.1", None), lim.identify("2.2.2.2", None)
    acq(lim, a).release()
    with pytest.raises(Rejected):
        acq(lim, b)                                      # global bucket is empty
    assert lim.clients[b.key].req.remaining == pytest.approx(3.0)   # b's own tokens were refunded


def test_network_block_shared_bucket(cfg):
    cfg.tiers["anonymous"].burst = 1                     # own bucket 1; shared /24 bucket 4
    lim = mk(cfg)
    ok = 0
    for i in range(1, 12):
        try:
            acq(lim, lim.identify(f"5.5.5.{i}", None)).release()
            ok += 1
        except Rejected:
            pass
    assert ok == 4
