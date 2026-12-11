"""HTTPRangeFile must never cache or return bytes the server did not actually send for the range."""
import re

import pytest

from opennav.data import s3http

BLOCK = 16
DATA = bytes(range(256)) * 2  # 512 bytes, every window distinguishable


class FakeResponse:
    def __init__(self, status_code=206, content=b"", headers=None):
        self.status_code, self.content, self.headers = status_code, content, headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise s3http.requests.HTTPError(f"HTTP {self.status_code}")


def good(headers, data=DATA):
    """A correct server: 206 + Content-Range for the requested window."""
    start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", headers["Range"]).groups())
    end = min(end, len(data) - 1)
    return FakeResponse(206, data[start:end + 1], {"Content-Range": f"bytes {start}-{end}/{len(data)}"})


class Script:
    """Stand-in for the requests session: each call pops the next behaviour, else behaves."""

    def __init__(self, *behaviours):
        self.behaviours, self.calls = list(behaviours), []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((headers or {}).get("Range"))
        make = self.behaviours.pop(0) if self.behaviours else good
        return make(headers or {})


@pytest.fixture
def file(monkeypatch):
    monkeypatch.setattr(s3http.HTTPRangeFile, "BLOCK", BLOCK)
    monkeypatch.setattr(s3http.time, "sleep", lambda s: None)

    def make(*behaviours, size=len(DATA)):
        script = Script(*behaviours)
        monkeypatch.setattr(s3http, "_session", script)
        return s3http.HTTPRangeFile("http://x/obj", size), script

    return make


# --- bad responses -----------------------------------------------------------------------------

def truncated(h):
    r = good(h)
    r.content = r.content[:-3]
    return r


def shifted(h):  # right length, but the window starts one byte early
    start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", h["Range"]).groups())
    return FakeResponse(206, DATA[start - 1:end], {"Content-Range": f"bytes {start - 1}-{end - 1}/{len(DATA)}"})


def ignored(h):  # server ignores Range and returns the whole object
    return FakeResponse(200, DATA)


def wrong_total(h):
    r = good(h)
    r.headers["Content-Range"] = r.headers["Content-Range"].rsplit("/", 1)[0] + "/9999"
    return r


def no_content_range(h):
    r = good(h)
    r.headers = {}
    return r


def star_total(h):
    r = good(h)
    r.headers["Content-Range"] = r.headers["Content-Range"].rsplit("/", 1)[0] + "/*"
    return r


BAD = [
    (truncated, "got"),
    (shifted, "instead"),
    (ignored, "ignored the Range header"),
    (wrong_total, "object size"),
    (no_content_range, "Content-Range"),
    (star_total, "Content-Range"),
]


@pytest.mark.parametrize("bad,msg", BAD)
def test_cached_read_rejects_bad_block_then_recovers(file, bad, msg):
    f, script = file(bad)
    f.seek(20)
    with pytest.raises(IOError, match=msg):
        f.read(4)
    assert f.tell() == 20  # position did not advance
    assert f._cache == {}  # nothing cached
    assert f.bytes_fetched == 0
    assert f.read(4) == DATA[20:24]  # same read succeeds against a healthy server
    assert f.tell() == 24
    assert set(f._cache) == {1}


@pytest.mark.parametrize("bad,msg", BAD)
def test_direct_read_rejects_bad_range_then_recovers(file, bad, msg):
    f, script = file(bad)
    n = 4 * BLOCK + 1  # over the threshold: one direct request, no cache
    f.seek(10)
    with pytest.raises(IOError, match=msg):
        f.read(n)
    assert f.tell() == 10
    assert f._cache == {} and f.bytes_fetched == 0
    assert f.read(n) == DATA[10:10 + n]
    assert f.tell() == 10 + n
    assert f.bytes_fetched == n


def test_bad_second_block_keeps_earlier_good_block_only(file):
    f, _ = file(good, truncated)
    with pytest.raises(IOError):
        f.read(BLOCK + 4)  # spans blocks 0 and 1; block 1 is truncated
    assert f.tell() == 0
    assert set(f._cache) == {0} and f._cache[0] == DATA[:BLOCK]
    assert f.read(BLOCK + 4) == DATA[:BLOCK + 4]


def test_short_payload_with_matching_content_range_is_rejected(file):
    # The body is short even though the headers claim the full window.
    def short(h):
        r = good(h)
        r.content = r.content[:-1]
        return r

    f, _ = file(short)
    with pytest.raises(IOError, match="got"):
        f.read(4)
    assert f._cache == {}


def test_5xx_is_still_retried(file):
    f, script = file(lambda h: FakeResponse(503), lambda h: FakeResponse(500))
    assert f.read(4) == DATA[:4]
    assert len(script.calls) == 3


# --- good responses ----------------------------------------------------------------------------

def test_valid_reads_and_final_short_block(file):
    size = 3 * BLOCK + 5  # last block is short
    data = DATA[:size]
    f, _ = file(lambda h: good(h, data), lambda h: good(h, data), lambda h: good(h, data),
                lambda h: good(h, data), size=size)
    assert f.read(size) == data
    assert f._cache[3] == data[3 * BLOCK:]
    assert f.tell() == size
    assert f.read(10) == b""


def test_direct_read_valid_partial_and_tail(file):
    f, _ = file()
    f.seek(len(DATA) - (4 * BLOCK + 1))
    assert f.read(10 ** 6) == DATA[-(4 * BLOCK + 1):]  # direct request ending exactly at EOF


def test_200_is_accepted_when_range_is_whole_object(file):
    data = DATA[:BLOCK - 3]  # object smaller than one block: request is bytes=0-(size-1)
    f, _ = file(lambda h: FakeResponse(200, data), size=len(data))
    assert f.read(len(data)) == data


def test_listing_still_accepts_200_without_content_range(monkeypatch):
    xml = (b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
           b"<Contents><Key>a.parquet</Key><Size>7</Size></Contents>"
           b"<IsTruncated>false</IsTruncated></ListBucketResult>")
    monkeypatch.setattr(s3http, "_session", Script(lambda h: FakeResponse(200, xml)))
    assert s3http.list_objects("http://bucket", "p") == [("a.parquet", 7)]
