"""WP4.1: with transit cores, `prepare_pages` reads every page once for both the bound graph and the transit
cores. The sidecar must be byte-identical to the two passes it replaces, in one process or several, and when
the bound graph is skipped part-way (too many arcs)."""
import pytest

from opennav.tiles import native_pages
from opennav.tiles.native_pages import _build_transit_cores, _overlay, prepare_pages
from test_native_wp1 import islands, native_library  # noqa: F401 (fixtures)


def two_passes(store, groups, directory, params, pages, stats, limits=None, library=None, workers=1, log=None,
               compact_pages=False):
    overlay = _overlay(store, groups, directory, params, pages, stats, limits, workers, log, compact_pages)
    return overlay, _build_transit_cores(store, directory, params, pages, stats, library, log=log, workers=workers,
                                         compact_pages=compact_pages)


def files(directory):
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir())}


@pytest.mark.parametrize('workers, limits, compact', [(1, None, False), (2, None, False), (1, {'max_arcs': 40}, False),
                                                      (1, None, True), (2, {'max_arcs': 40}, True)])
def test_one_pass_sidecar_is_byte_identical_to_two_passes(islands, tmp_path, monkeypatch, workers, limits, compact):
    store, params = islands['store'], islands['params']
    kw = dict(transit_core=True, workers=workers, bounds_limits=limits, compact_pages=compact)
    one = prepare_pages(store, tmp_path / 'one', params, **kw)
    monkeypatch.setattr(native_pages, '_overlay_and_transit', two_passes)
    two = prepare_pages(store, tmp_path / 'two', params, **kw)
    got, want = files(tmp_path / 'one'), files(tmp_path / 'two')
    assert got.keys() == want.keys() and 'transit.bin' in got
    assert ('bounds.bin' in got) == (limits is None)
    assert got == want
    reads = {k: v for k, v in one.items() if k.startswith('page')}
    assert reads['page_reads'] == store.n_tiles < two['page_reads']  # one read per page, not two
    assert {k: v for k, v in one.items() if not k.startswith('page')} == \
        {k: v for k, v in two.items() if not k.startswith('page')}
