"""Параллельное чтение срезов через локальную подмену 1С и управляемые ожидания."""

import asyncio
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
import unittest

from services.onec_data.balances import BalanceSlice, BalanceSliceCache
from services.onec_data.models import BALANCES_METRIC_ID, SUPPLIER_BALANCES_METRIC_ID
from services.onec_data.query import BalanceQuery
from tests.test_onec_cash_balance import CashBalanceFixture
from tests.test_onec_sales import A, ORG, OTHER
from tools import BackendError


class ParallelBalanceTests(CashBalanceFixture):
    async def test_eight_simultaneous_requests_read_each_page_once(self):
        context = await self.context()
        for calculate, paths, pages, total in (
            (self.calculate_balance, self.balance_paths, 3, "20.00"),
            (self.calculate_supplier, self.supplier_paths, 3, "42.00"),
            (self.calculate_cash, self.cash_paths, 2, "85.25"),
        ):
            with self.subTest(operation=calculate.__name__):
                results = await asyncio.gather(*(calculate(context=context) for _ in range(8)))
                self.assertEqual(len(paths), pages)
                self.assertEqual(sum(r.stats["cache_hit"] for r in results), 7)
                self.assertEqual({r.data["total"] for r in results}, {total})
                self.assertEqual(len({r.sources[0]["retrieved_at"] for r in results}), 1)


QUERY = BalanceQuery(BALANCES_METRIC_ID, datetime(2025, 2, 1), ORG)


class SliceCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settings = SimpleNamespace(onec_base_id="base1", onec_balance_ttl_seconds=60)
        self.cache = BalanceSliceCache(SimpleNamespace(settings=settings))
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.budgets = []

    async def read(self, reader, query, budget):
        self.budgets.append(budget)
        number = len(self.budgets)
        if number == 1:
            self.started.set()
            await self.release.wait()
        if budget < 2:
            raise BackendError("ROW_LIMIT", "Превышен бюджет строк.")
        return BalanceSlice({}, Decimal(number), 2, 1, "2025-02-01T10:00:00+00:00")

    async def get(self, *, query=QUERY, version="v1", budget=10):
        return await self.cache.get_slice(version, query, budget, self.read)

    async def start_first(self, **kwargs):
        first = asyncio.create_task(self.get(**kwargs))
        await asyncio.wait_for(self.started.wait(), 2)
        return first

    async def test_independent_slices_and_bases_do_not_wait(self):
        first = await self.start_first()
        async with asyncio.timeout(2):
            for changes in ({"metric_id": SUPPLIER_BALANCES_METRIC_ID}, {"organization_id": OTHER},
                            {"point": datetime(2025, 2, 2)}, {"counterparty_ids": (A,)}):
                _, cached = await self.get(query=replace(QUERY, **changes))
                self.assertFalse(cached)
            self.assertFalse((await self.get(version="v2"))[1])
            self.cache.reader.settings.onec_base_id = "base2"
            self.assertFalse((await self.get())[1])
        self.assertFalse(first.done())
        self.release.set()
        await first
        self.assertEqual(len(self.budgets), 7)
        self.assertFalse(self.cache._pending)

    async def test_waiters_apply_their_own_budget(self):
        first = await self.start_first()
        small = asyncio.create_task(self.get(budget=1))
        enough = asyncio.create_task(self.get(budget=2))
        await asyncio.sleep(0)
        self.release.set()
        async with asyncio.timeout(2):
            original, _ = await first
            with self.assertRaises(BackendError) as error:
                await small
            self.assertEqual(error.exception.code, "ROW_LIMIT")
            self.assertEqual(await enough, (original, True))
        self.assertEqual(self.budgets, [10])
        self.assertFalse(self.cache._pending)

    async def test_failed_or_cancelled_reader_releases_waiters(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.cache.clear_cache()
                self.started.clear()
                self.release.clear()
                self.budgets.clear()
                first = await self.start_first(budget=1)
                waiting = [asyncio.create_task(self.get()) for _ in range(3)]
                await asyncio.sleep(0)
                if cancel:
                    first.cancel()
                else:
                    self.release.set()
                async with asyncio.timeout(2):
                    with self.assertRaises(asyncio.CancelledError if cancel else BackendError):
                        await first
                    results = await asyncio.gather(*waiting)
                self.assertEqual(self.budgets, [1, 10])
                self.assertEqual(sum(hit for _, hit in results), 2)
                self.assertEqual({r.total for r, _ in results}, {Decimal(2)})
                self.assertFalse(self.cache._pending)

    async def test_cancelling_a_waiter_does_not_cancel_reader_or_other_waiters(self):
        first = await self.start_first()
        cancelled = asyncio.create_task(self.get())
        waiting = asyncio.create_task(self.get())
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.assertFalse(first.done() or waiting.done())
        self.release.set()
        async with asyncio.timeout(2):
            original, _ = await first
            self.assertEqual(await waiting, (original, True))
        self.assertEqual(self.budgets, [10])
        self.assertFalse(self.cache._pending)

    async def test_refresh_wakes_waiters_and_prevents_stale_write(self):
        first = await self.start_first()
        waiting = asyncio.create_task(self.get())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.cache.clear_cache()
        fresh, cached = await asyncio.wait_for(waiting, 2)
        self.assertFalse(cached)
        self.release.set()
        old, _ = await first
        self.assertNotEqual(old.total, fresh.total)
        self.assertEqual(await self.get(), (fresh, True))
        self.assertEqual(len(self.budgets), 2)
        self.assertFalse(self.cache._pending)

    async def test_disabled_cache_never_shares_requests(self):
        self.cache.reader.settings.onec_balance_ttl_seconds = 0
        first = await self.start_first()
        second, cached = await asyncio.wait_for(self.get(), 2)
        self.assertFalse(cached)
        self.release.set()
        original, _ = await first
        self.assertNotEqual(original.total, second.total)
        self.assertFalse(self.cache.cache or self.cache._pending)

    async def test_finished_keys_do_not_accumulate(self):
        self.release.set()
        for n in range(100):
            await self.get(version=f"v{n}")
        self.assertEqual(len(self.cache.cache), 32)
        self.assertFalse(self.cache._pending)
