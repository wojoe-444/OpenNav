"""Thread routers (WP1.4, the API WP2.2 builds on): native calls release the GIL (`ctypes.CDLL`); routers made by
`NativeTileRouter.thread_router` share the bound graph, landmarks and weak components read-only and route in
parallel threads with results identical, bit for bit, to one router in one thread."""
import ctypes as ct
import random
import threading
from datetime import timedelta

import pytest

from opennav.tiles.native import NativeTileRouter
from test_native_wp1 import WHEN, island_point, islands, main_point, native_library, outcome  # noqa: F401 (fixtures)


def trips(n, seed=11):
    rng = random.Random(seed)
    out = []
    for k in range(n):
        o = main_point(rng)
        d = island_point(rng) if k % 6 == 5 else main_point(rng)
        out.append((o, d, WHEN + timedelta(minutes=37 * k)))
    return out


def run_threads(routers, work, repeat=3):
    results, errors = [None] * len(routers), []
    barrier = threading.Barrier(len(routers))

    def body(i):
        try:
            barrier.wait()
            got = []
            for _ in range(repeat):
                got.append([outcome(routers[i], o, d, w) for o, d, w in work])
            results[i] = got
        except BaseException as error:  # noqa: BLE001 (reported below)
            errors.append(error)

    threads = [threading.Thread(target=body, args=(i,)) for i in range(len(routers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    return results


def test_library_calls_release_the_gil(islands):
    router = NativeTileRouter(islands['store'], islands['params'], pages=islands['with_components'],
                              cache_bytes=300_000)
    assert isinstance(router.library, ct.CDLL) and not isinstance(router.library, ct.PyDLL)
    assert not router.library._func_flags_ & ct._FUNCFLAG_PYTHONAPI


def test_thread_routers_share_bounds_and_match_one_thread_bit_for_bit(islands):
    store, params = islands['store'], islands['params']
    work = trips(36)
    base = NativeTileRouter(store, params, pages=islands['with_components'], cache_bytes=300_000)
    want = [outcome(base, o, d, w) for o, d, w in work]
    assert sum(isinstance(x[0], float) for x in want) >= 20 and any(x[0] == 'NoRouteError' for x in want)
    workers = [base.thread_router() for _ in range(3)]
    for r in workers:
        assert r.shared_with is base and r.prepared is not base.prepared
        assert r.prepared.bounds_handle == base.prepared.bounds_handle != None  # noqa: E711 (ctypes handle)
        assert r.prepared.components is base.prepared.components
        assert r.page_budget > base.page_budget  # the shared bound graph is charged once, to `base`
    assert workers[0].thread_router().shared_with is base  # always the owner, never a chain
    for got in run_threads(workers, work):
        assert all(run == want for run in got)
    # one router used by several threads at once: calls wait for each other, results unchanged
    for got in run_threads([base, base], work, repeat=2):
        assert all(run == want for run in got)
    # the owner may go away first: the thread routers keep the shared graph alive
    survivor = workers[0]
    del base, workers
    import gc
    gc.collect()
    assert [outcome(survivor, o, d, w) for o, d, w in work] == want


def test_sharing_refuses_another_sidecar(islands):
    store, params = islands['store'], islands['params']
    base = NativeTileRouter(store, params, pages=islands['with_components'], cache_bytes=300_000)
    with pytest.raises(ValueError):
        NativeTileRouter(store, params, pages=islands['without'], cache_bytes=300_000, share=base)
