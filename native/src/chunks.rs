//! Native checked chunk store for compact sidecars (review 2, WP-C): search cores, unpack blocks and detail
//! blocks read, checked, parsed and cached in Rust, so a query sweeps, unpacks and reads edge details without
//! a round trip to Python per chunk.
//!
//! * **Reads** are one positioned read (`pread` / `seek_read`) per chunk, or per run of consecutive blocks,
//!   with `fileio.BoundedReader`'s page-cache policy on Linux (random access, the clean pages dropped right
//!   after the read). The caller is never holding the GIL (ctypes `CDLL`).
//! * **Checks** are those of the Python readers they replace, so a sidecar fails closed exactly as before:
//!   every chunk and block is SHA-256 checked against the index or its core's directory before it is used,
//!   and every header, column type, count and block span is checked before a pointer is formed.
//! * **The cache** is one byte-bounded LRU for all three kinds, shared by the thread routers of one page cache
//!   (`Mutex`; no read, check or parse happens under it). An entry is an `Arc`: a query keeps what it uses
//!   alive while another thread evicts it, so eviction never frees memory under a sweep.
//!
//! **One budget.** Python keeps the decoded pages and the live queries' bytes ("outside"); it publishes them
//! here (`opennav_chunks_publish_v1`) every time they change, under its lock. This store admits a chunk only
//! when `resident + size <= budget - outside`, evicting its own LRU entries to get there. When the eviction
//! order says a decoded page goes first (`pages-first`: always; `lru`: when the oldest evictable page is older
//! than this store's oldest entry), or when only the query's own weighted pages could make room, it does not
//! decide: it returns to Python with the size it needs (`ChunkCtx::need_*`), Python makes room exactly as
//! before (`_QueryCache._make_room`), and the call is repeated with `force` set (no second return for the
//! first chunk). So the budget, the eviction order and every admission are those of the Python cache.
//!
//! Core formats: v2 (`OTILE001` with a JSON header, `compact.compact_transit`) and v3 (`ONC3`, a 32-byte
//! binary header and narrowed columns, `compact.encode_core_v3`). Both sweep through
//! `QueryV2::sweep_cols` with the same values, so routes are bit-identical.

use crate::snap::{fadvise, read_at, sha256};
use crate::transit::{
    parse_unpack_block, status, CoreCols, QueryV2, ReportV2, StepV2, UnpackBlock, INVALID, NONE, STEP_CORE,
};
use std::collections::{BTreeMap, HashMap};
use std::fs::File;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;
use std::sync::atomic::{AtomicU64, Ordering::SeqCst};
use std::sync::{Arc, Mutex};

/// A chunk failed its check or could not be read: `ChunkCtx::err_*` says which.
const CHUNK_ERROR: i32 = -5;
/// Python must make room first (`ChunkCtx::need_*`), then repeat the call with `force`.
const NEED_ROOM: i32 = -8;
const CAPACITY: i32 = -4;

const ERR_DIGEST: u32 = 1;
const ERR_IO: u32 = 2;
const ERR_FORMAT: u32 = 3;
const ERR_SPAN: u32 = 4;

const KIND_CORE: u32 = 1;
const KIND_BLOCK: u32 = 2;
const KIND_DETAIL: u32 = 3;

const POLICY_PAGES_FIRST: u32 = 0;
const POLICY_LRU: u32 = 1;

/// Consecutive blocks are read together while the run stays within this many bytes (`QueryPages._RUN_BYTES`).
const RUN_BYTES: u64 = 256 * 1024;

const CORE_V3_MAGIC: &[u8; 4] = b"ONC3";
const CORE_V3_HEADER: usize = 32;
const TILE_MAGIC: &[u8; 8] = b"OTILE001";

// ------------------------------------------------------------------------------------------------ context
/// One caller's (one `QueryPages`, one thread's) view of a call: counters it accumulates, inputs, and what a
/// return to Python means. Mirrored by `native_pages._ChunkCtx`.
#[repr(C)]
pub struct ChunkCtx {
    /// Core and unpack-block hits (`transit_hits`).
    hits: u64,
    /// Core and unpack-block reads and bytes (`transit_reads`, `transit_bytes_read`).
    reads: u64,
    bytes: u64,
    /// Entries this caller evicted (`transit_evictions`).
    evictions: u64,
    detail_hits: u64,
    detail_reads: u64,
    detail_bytes: u64,
    /// Chunks another thread admitted while this one read them (the read is kept, the copy is not).
    duplicates: u64,
    /// Page-cache drops after reads (Linux).
    drops: u64,
    /// Chunks used without being cached (no room).
    transient: u64,
    /// In: bytes of this query's own weighted pages (Python may evict them to make room).
    own_weighted: u64,
    /// In: 1 = the first admission of this call does not return for room (Python just made it).
    force: u32,
    /// Out (NEED_ROOM): what to make room for.
    need_kind: u32,
    need_bytes: u64,
    need_tile: u32,
    /// Out (CHUNK_ERROR): ERR_*, KIND_*, tile, block.
    err: u32,
    err_kind: u32,
    err_tile: u32,
    err_block: u32,
    _pad: u32,
}

struct Fail;

impl ChunkCtx {
    fn fail(&mut self, err: u32, kind: u32, tile: u32, block: u32) -> Fail {
        self.err = err;
        self.err_kind = kind;
        self.err_tile = tile;
        self.err_block = block;
        Fail
    }
}

// ------------------------------------------------------------------------------------------------ buffers
/// Bytes of one chunk, 8-byte aligned (every column of both core formats is aligned to 8 within the chunk).
pub(crate) struct Buf {
    words: Vec<u64>,
    len: usize,
}

impl Buf {
    fn zeroed(len: usize) -> Buf {
        Buf { words: vec![0u64; (len + 7) / 8], len }
    }

    fn bytes(&self) -> &[u8] {
        unsafe { slice::from_raw_parts(self.words.as_ptr() as *const u8, self.len) }
    }

    fn bytes_mut(&mut self) -> &mut [u8] {
        unsafe { slice::from_raw_parts_mut(self.words.as_mut_ptr() as *mut u8, self.len) }
    }

    /// `count` values of `T` at byte `offset` (checked: in bounds and aligned).
    fn view<T>(&self, offset: usize, count: usize) -> Option<&[T]> {
        let size = std::mem::size_of::<T>();
        let end = offset.checked_add(count.checked_mul(size)?)?;
        if end > self.len || offset % std::mem::align_of::<T>() != 0 {
            return None;
        }
        if count == 0 {
            return Some(&[]);
        }
        Some(unsafe { slice::from_raw_parts(self.bytes().as_ptr().add(offset) as *const T, count) })
    }
}

// ------------------------------------------------------------------------------------------------ JSON (v2 headers)
/// The subset of JSON that `format.encode_tile` writes: objects, arrays, strings, integers, booleans, null.
#[derive(Debug, PartialEq)]
enum Json {
    Null,
    Bool(bool),
    Int(i64),
    Num,
    Str(String),
    Arr(Vec<Json>),
    Obj(Vec<(String, Json)>),
}

impl Json {
    fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    fn int(&self) -> Option<i64> {
        match self {
            Json::Int(v) => Some(*v),
            _ => None,
        }
    }

    fn uint(&self) -> Option<u64> {
        self.int().and_then(|v| u64::try_from(v).ok())
    }
}

struct Parser<'a> {
    s: &'a [u8],
    at: usize,
    depth: usize,
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.at < self.s.len() && matches!(self.s[self.at], b' ' | b'\t' | b'\n' | b'\r') {
            self.at += 1;
        }
    }

    fn eat(&mut self, c: u8) -> Option<()> {
        self.ws();
        if self.s.get(self.at) == Some(&c) {
            self.at += 1;
            Some(())
        } else {
            None
        }
    }

    fn value(&mut self) -> Option<Json> {
        self.ws();
        self.depth += 1;
        if self.depth > 32 {
            return None;
        }
        let out = match *self.s.get(self.at)? {
            b'{' => {
                self.at += 1;
                let mut items = Vec::new();
                if self.eat(b'}').is_none() {
                    loop {
                        self.ws();
                        let Json::Str(key) = self.string()? else { return None };
                        self.eat(b':')?;
                        items.push((key, self.value()?));
                        if self.eat(b',').is_some() {
                            continue;
                        }
                        self.eat(b'}')?;
                        break;
                    }
                }
                Json::Obj(items)
            }
            b'[' => {
                self.at += 1;
                let mut items = Vec::new();
                if self.eat(b']').is_none() {
                    loop {
                        items.push(self.value()?);
                        if self.eat(b',').is_some() {
                            continue;
                        }
                        self.eat(b']')?;
                        break;
                    }
                }
                Json::Arr(items)
            }
            b'"' => self.string()?,
            b't' if self.s[self.at..].starts_with(b"true") => {
                self.at += 4;
                Json::Bool(true)
            }
            b'f' if self.s[self.at..].starts_with(b"false") => {
                self.at += 5;
                Json::Bool(false)
            }
            b'n' if self.s[self.at..].starts_with(b"null") => {
                self.at += 4;
                Json::Null
            }
            b'-' | b'0'..=b'9' => self.number()?,
            _ => return None,
        };
        self.depth -= 1;
        Some(out)
    }

    fn string(&mut self) -> Option<Json> {
        if self.s.get(self.at) != Some(&b'"') {
            return None;
        }
        self.at += 1;
        let mut out = Vec::new();
        loop {
            let c = *self.s.get(self.at)?;
            self.at += 1;
            match c {
                b'"' => break,
                b'\\' => {
                    let e = *self.s.get(self.at)?;
                    self.at += 1;
                    match e {
                        b'"' | b'\\' | b'/' => out.push(e),
                        b'b' => out.push(8),
                        b'f' => out.push(12),
                        b'n' => out.push(b'\n'),
                        b'r' => out.push(b'\r'),
                        b't' => out.push(b'\t'),
                        b'u' => {
                            let hex = std::str::from_utf8(self.s.get(self.at..self.at + 4)?).ok()?;
                            let code = u32::from_str_radix(hex, 16).ok()?;
                            self.at += 4;
                            let ch = char::from_u32(code)?;
                            let mut tmp = [0u8; 4];
                            out.extend_from_slice(ch.encode_utf8(&mut tmp).as_bytes());
                        }
                        _ => return None,
                    }
                }
                c if c < 0x20 => return None,
                c => out.push(c),
            }
        }
        Some(Json::Str(String::from_utf8(out).ok()?))
    }

    fn number(&mut self) -> Option<Json> {
        let start = self.at;
        let mut integer = true;
        while let Some(&c) = self.s.get(self.at) {
            match c {
                b'0'..=b'9' | b'-' | b'+' => {}
                b'.' | b'e' | b'E' => integer = false,
                _ => break,
            }
            self.at += 1;
        }
        let text = std::str::from_utf8(&self.s[start..self.at]).ok()?;
        if integer {
            text.parse::<i64>().ok().map(Json::Int)
        } else {
            text.parse::<f64>().ok().map(|_| Json::Num)
        }
    }
}

fn parse_json(s: &[u8]) -> Option<Json> {
    let mut p = Parser { s, at: 0, depth: 0 };
    let v = p.value()?;
    p.ws();
    if p.at != s.len() {
        return None;
    }
    Some(v)
}

/// (offset, count) of a 1-D column of `format.tile_layout`, checked like `tile_layout` and
/// `native_pages._column_address`: the dtype string, a single dimension, `nbytes`, and inside the chunk.
fn layout_column(columns: &Json, name: &str, dtype: &str, itemsize: usize, len: usize) -> Option<(usize, usize)> {
    let m = columns.get(name)?;
    let Some(Json::Str(dt)) = m.get("dtype") else { return None };
    let Some(Json::Arr(shape)) = m.get("shape") else { return None };
    let offset = m.get("offset")?.uint()? as usize;
    let nbytes = m.get("nbytes")?.uint()? as usize;
    if dt != dtype {
        return None;
    }
    let count = match shape.as_slice() {
        [n] => n.uint()? as usize,
        [n, w] if name == "ub_sha" && w.uint()? == 32 => n.uint()? as usize * 32,
        _ => return None,
    };
    if count.checked_mul(itemsize)? != nbytes || offset.checked_add(nbytes)? > len || offset % itemsize != 0 {
        return None;
    }
    Some((offset, count))
}

// ------------------------------------------------------------------------------------------------ cores
#[derive(Clone, Copy)]
enum Width {
    /// v2: i64 offsets, u32 ids.
    Wide,
    /// v3: u32 offsets, u32 ids.
    Offsets32,
    /// v3: u32 offsets, u16 ids (0xFFFF for NONE).
    Narrow,
}

/// Where a block's bytes are: absolute (v2: `ub_off` u64 + `ub_size` u32) or relative to the tile's span (v3:
/// `ub_off` u32[n + 1]).
#[derive(Clone, Copy)]
enum BlockDir {
    Absolute { off: usize, size: usize },
    Relative { off: usize },
}

/// A checked, parsed search core (either format), with its unpack block directory.
pub(crate) struct Core {
    buf: Buf,
    tile: u32,
    orig_edges: u32,
    core_edges: u32,
    ghosts: u32,
    arcs: usize,
    n_blocks: usize,
    width: Width,
    affine: bool,
    o_offsets: usize,
    o_out: usize,
    o_c0: usize,
    o_ca: usize,
    o_cb: usize,
    o_heads: usize,
    o_slots: usize,
    o_root: usize,
    dir: BlockDir,
    o_sha: usize,
}

impl Core {
    fn slots(&self) -> usize {
        self.core_edges as usize + self.ghosts as usize
    }

    fn cols<'a, O, I>(&'a self) -> Option<CoreCols<'a, O, I>> {
        let b = &self.buf;
        let (arcs, ce) = (self.arcs, self.core_edges as usize);
        Some(CoreCols {
            tile: self.tile,
            orig_edges: self.orig_edges,
            core_edges: self.core_edges,
            ghosts: self.ghosts,
            offsets: b.view::<O>(self.o_offsets, self.slots() + 1)?,
            outgoing: b.view::<I>(self.o_out, arcs)?,
            c0: b.view::<f64>(self.o_c0, arcs)?,
            ca: if self.affine { b.view::<f64>(self.o_ca, arcs)? } else { &[] },
            cb: if self.affine { b.view::<f64>(self.o_cb, arcs)? } else { &[] },
            heads: b.view::<I>(self.o_heads, ce)?,
            slots: b.view::<I>(self.o_slots, ce)?,
        })
    }

    fn sweep(&self, q: &mut QueryV2, alpha: f64, beta: f64) -> Result<(), i32> {
        match self.width {
            Width::Wide => q.sweep_cols(&self.cols::<i64, u32>().ok_or(INVALID)?, alpha, beta),
            Width::Offsets32 => q.sweep_cols(&self.cols::<u32, u32>().ok_or(INVALID)?, alpha, beta),
            Width::Narrow => q.sweep_cols(&self.cols::<u32, u16>().ok_or(INVALID)?, alpha, beta),
        }
    }

    fn roots(&self) -> &[u32] {
        self.buf.view::<u32>(self.o_root, self.n_blocks + 1).unwrap_or(&[])
    }

    /// Block `b`'s file range and digest; `span` is the tile's (first byte, bytes) of blocks.
    fn block(&self, b: usize, span: (u64, u64)) -> Option<(u64, u64, [u8; 32])> {
        if b >= self.n_blocks {
            return None;
        }
        let (lo, hi) = match self.dir {
            BlockDir::Absolute { off, size } => {
                let lo = self.buf.view::<u64>(off, self.n_blocks)?[b];
                (lo, lo.checked_add(self.buf.view::<u32>(size, self.n_blocks)?[b] as u64)?)
            }
            BlockDir::Relative { off } => {
                let rel = self.buf.view::<u32>(off, self.n_blocks + 1)?;
                (span.0 + rel[b] as u64, span.0.checked_add(rel[b + 1] as u64)?)
            }
        };
        if !(span.0 <= lo && lo <= hi && hi <= span.0 + span.1) {
            return None;
        }
        let sha: [u8; 32] = self.buf.bytes().get(self.o_sha + 32 * b..self.o_sha + 32 * b + 32)?.try_into().ok()?;
        Some((lo, hi - lo, sha))
    }

    /// Parse a v2 core (`OTILE001`, JSON header), with the checks of `native_pages._TransitCoreEntry`.
    fn parse_v2(buf: Buf, owner: u32) -> Option<Core> {
        let data = buf.bytes();
        if data.len() < 12 || &data[..8] != TILE_MAGIC {
            return None;
        }
        let hlen = u32::from_le_bytes(data[8..12].try_into().ok()?) as usize;
        let header = parse_json(data.get(12..12usize.checked_add(hlen)?)?)?;
        let len = data.len();
        if header.get("schema")?.int()? != 1
            || header.get("tile_id")?.uint()? != owner as u64
            || header.get("kind")? != &Json::Str("core".into())
            || header.get("core_format")?.int()? != 2
        {
            return None;
        }
        let Some(&Json::Bool(is_static)) = header.get("static") else { return None };
        let columns = header.get("columns")?;
        let core_edges = u32::try_from(header.get("core_edges")?.uint()?).ok()?;
        let ghosts = u32::try_from(header.get("ghosts")?.uint()?).ok()?;
        let orig_edges = u32::try_from(header.get("orig_edges")?.uint()?).ok()?;
        let has = |name: &str| columns.get(name).is_some();
        if is_static == has("ca") || has("ca") != has("cb") {
            return None;
        }
        let (o_out, arcs) = layout_column(columns, "arc_out", "<u4", 4, len)?;
        let slots = core_edges as usize + ghosts as usize;
        let col = |name: &str, dt: &str, size: usize, count: usize| -> Option<usize> {
            let (o, n) = layout_column(columns, name, dt, size, len)?;
            (n == count && n <= NONE as usize).then_some(o)
        };
        let o_offsets = col("arc_off", "<i8", 8, slots + 1)?;
        let o_c0 = col("c0", "<f8", 8, arcs)?;
        let (o_ca, o_cb) = if is_static { (0, 0) } else { (col("ca", "<f8", 8, arcs)?, col("cb", "<f8", 8, arcs)?) };
        let o_heads = col("dst_tile", "<u4", 4, core_edges as usize)?;
        let o_slots = col("dst_slot", "<u4", 4, core_edges as usize)?;
        let (o_root, n_root) = layout_column(columns, "ub_root", "<u4", 4, len)?;
        let n_blocks = n_root.checked_sub(1)?;
        let o_off = col("ub_off", "<u8", 8, n_blocks)?;
        let o_size = col("ub_size", "<u4", 4, n_blocks)?;
        let (o_sha, n_sha) = layout_column(columns, "ub_sha", "|u1", 1, len)?;
        if n_sha != 32 * n_blocks || arcs > NONE as usize {
            return None;
        }
        let core = Core {
            buf,
            tile: owner,
            orig_edges,
            core_edges,
            ghosts,
            arcs,
            n_blocks,
            width: Width::Wide,
            affine: !is_static,
            o_offsets,
            o_out,
            o_c0,
            o_ca,
            o_cb,
            o_heads,
            o_slots,
            o_root,
            dir: BlockDir::Absolute { off: o_off, size: o_size },
            o_sha,
        };
        core.check_roots().then_some(core)
    }

    /// `ub_root` starts at 0, ends at the arc count and strictly increases (a block holds at least one root).
    fn check_roots(&self) -> bool {
        let r = self.roots();
        r.len() == self.n_blocks + 1 && r[0] == 0 && r[self.n_blocks] as usize == self.arcs && r.windows(2).all(|w| w[0] < w[1])
    }

    /// Parse a v3 core (`ONC3`, see `compact.encode_core_v3`): exact length, aligned arrays.
    fn parse_v3(buf: Buf, owner: u32, span_total: u64) -> Option<Core> {
        let data = buf.bytes();
        if data.len() < CORE_V3_HEADER || &data[..4] != CORE_V3_MAGIC {
            return None;
        }
        let u16_at = |o: usize| u16::from_le_bytes([data[o], data[o + 1]]);
        let u32_at = |o: usize| u32::from_le_bytes(data[o..o + 4].try_into().unwrap());
        let (version, flags) = (u16_at(4), u16_at(6));
        if version != 1 || flags & !3 != 0 || u32_at(8) != owner {
            return None;
        }
        let affine = flags & 1 != 0;
        let narrow = flags & 2 != 0;
        let (orig_edges, core_edges, ghosts) = (u32_at(12), u32_at(16), u32_at(20));
        let (arcs, n_blocks) = (u32_at(24) as usize, u32_at(28) as usize);
        let slots = core_edges as usize + ghosts as usize;
        let ce = core_edges as usize;
        let id = if narrow { 2 } else { 4 };
        let mut off = CORE_V3_HEADER;
        let len = data.len();
        let mut take = |bytes: usize| -> Option<usize> {
            let at = (off + 7) & !7;
            let end = at.checked_add(bytes)?;
            if end > len {
                return None;
            }
            off = end;
            Some(at)
        };
        let o_c0 = take(arcs.checked_mul(8)?)?;
        let (o_ca, o_cb) = if affine { (take(arcs * 8)?, take(arcs * 8)?) } else { (0, 0) };
        let o_offsets = take((slots + 1).checked_mul(4)?)?;
        let o_root = take((n_blocks + 1).checked_mul(4)?)?;
        let o_rel = take((n_blocks + 1).checked_mul(4)?)?;
        let o_out = take(arcs.checked_mul(id)?)?;
        let o_heads = take(ce.checked_mul(id)?)?;
        let o_slots = take(ce.checked_mul(id)?)?;
        let o_sha = take(n_blocks.checked_mul(32)?)?;
        if off != len || arcs > NONE as usize || slots > NONE as usize {
            return None;
        }
        let core = Core {
            buf,
            tile: owner,
            orig_edges,
            core_edges,
            ghosts,
            arcs,
            n_blocks,
            width: if narrow { Width::Narrow } else { Width::Offsets32 },
            affine,
            o_offsets,
            o_out,
            o_c0,
            o_ca,
            o_cb,
            o_heads,
            o_slots,
            o_root,
            dir: BlockDir::Relative { off: o_rel },
            o_sha,
        };
        let rel = core.buf.view::<u32>(o_rel, n_blocks + 1)?;
        if rel[0] != 0 || rel[n_blocks] as u64 != span_total || rel.windows(2).any(|w| w[0] > w[1]) {
            return None;
        }
        core.check_roots().then_some(core)
    }
}

// ------------------------------------------------------------------------------------------------ store
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
enum Key {
    Core(u32),
    Block(u32, u32),
    Detail(u32, u32),
}

#[derive(Clone)]
enum Item {
    Core(Arc<Core>),
    Bytes(Arc<Buf>),
}

struct Slot {
    item: Item,
    size: u64,
    stamp: u64,
}

struct State {
    budget: u64,
    resident: u64,
    map: HashMap<Key, Slot>,
    order: BTreeMap<u64, Key>,
    duplicates: u64,
    evictions: u64,
    counts: [u64; 3],
}

/// Where a tile's chunks are: its core chunk (offset, size, SHA-256) and the span of its unpack blocks.
#[derive(Clone, Copy)]
struct CoreRef {
    offset: u64,
    size: u64,
    digest: [u8; 32],
    span: (u64, u64),
}

pub struct Store {
    transit: File,
    details: Option<File>,
    cores: Vec<CoreRef>,
    format: u32,
    policy: u32,
    drop_cache: bool,
    state: Mutex<State>,
    clock: AtomicU64,
    /// Python's bytes on the same budget (decoded pages, live queries' bytes); see the module notes.
    outside: AtomicU64,
    /// 1 if some decoded page could be evicted (not pinned by a live query).
    evictable: AtomicU64,
    /// The oldest evictable page's stamp (`lru` order; from `opennav_chunks_tick_v1`).
    page_stamp: AtomicU64,
}

enum Room {
    Fit,
    Transient,
    Bail,
}

impl Store {
    fn lock(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn tick(&self) -> u64 {
        self.clock.fetch_add(1, SeqCst) + 1
    }

    fn touch(&self, st: &mut State, key: Key) -> Option<Item> {
        let stamp = self.tick();
        let slot = st.map.get_mut(&key)?;
        st.order.remove(&slot.stamp);
        slot.stamp = stamp;
        st.order.insert(stamp, key);
        Some(slot.item.clone())
    }

    fn evict_oldest(&self, st: &mut State) -> u64 {
        let Some((&stamp, &key)) = st.order.iter().next() else { return 0 };
        st.order.remove(&stamp);
        let size = st.map.remove(&key).map_or(0, |s| s.size);
        st.resident -= size;
        st.evictions += 1;
        st.counts[kind_index(key)] -= 1;
        size
    }

    /// Make room for `size` bytes (see the module notes), evicting this store's oldest entries.
    fn make_room(&self, st: &mut State, size: u64, ctx: &mut ChunkCtx, may_bail: bool) -> Room {
        if size > st.budget {
            return Room::Transient;
        }
        loop {
            let avail = st.budget.saturating_sub(self.outside.load(SeqCst));
            if st.resident + size <= avail {
                return Room::Fit;
            }
            let oldest = st.order.keys().next().copied();
            if may_bail && self.evictable.load(SeqCst) != 0 {
                let page_first = self.policy == POLICY_PAGES_FIRST
                    || oldest.map_or(true, |t| self.page_stamp.load(SeqCst) < t);
                if page_first {
                    return Room::Bail;
                }
            }
            if oldest.is_none() {
                return if may_bail && ctx.own_weighted > 0 { Room::Bail } else { Room::Transient };
            }
            self.evict_oldest(st);
            ctx.evictions += 1;
        }
    }

    /// Admit a checked chunk after its read: cached if another thread did meanwhile (that copy is used), else
    /// kept when it still fits.
    fn admit(&self, key: Key, item: Item, size: u64, ctx: &mut ChunkCtx) -> Item {
        let mut st = self.lock();
        if let Some(existing) = self.touch(&mut st, key) {
            ctx.duplicates += 1;
            st.duplicates += 1;
            return existing;
        }
        let avail = st.budget.saturating_sub(self.outside.load(SeqCst));
        if st.resident + size <= avail {
            let stamp = self.tick();
            st.map.insert(key, Slot { item: item.clone(), size, stamp });
            st.order.insert(stamp, key);
            st.resident += size;
            st.counts[kind_index(key)] += 1;
        } else {
            ctx.transient += 1;
        }
        item
    }

    fn read(&self, file: &File, offset: u64, size: u64, ctx: &mut ChunkCtx, kind: u32, tile: u32, block: u32) -> Result<Buf, Fail> {
        let mut buf = Buf::zeroed(size as usize);
        if read_at(file, offset, buf.bytes_mut()).is_err() {
            return Err(ctx.fail(ERR_IO, kind, tile, block));
        }
        if self.drop_cache && fadvise::drop(file, offset, size) {
            ctx.drops += 1;
        }
        Ok(buf)
    }

    /// The search core of `tile` (cached, or read, checked and admitted); None when Python must make room.
    fn core(&self, tile: u32, ctx: &mut ChunkCtx, may_bail: &mut bool) -> Result<Option<Arc<Core>>, Fail> {
        let r = *self.cores.get(tile as usize).ok_or_else(|| ctx.fail(ERR_FORMAT, KIND_CORE, tile, NONE))?;
        if r.size == 0 {
            return Err(ctx.fail(ERR_FORMAT, KIND_CORE, tile, NONE));
        }
        {
            let mut st = self.lock();
            if let Some(Item::Core(c)) = self.touch(&mut st, Key::Core(tile)) {
                ctx.hits += 1;
                return Ok(Some(c));
            }
            let room = self.make_room(&mut st, r.size, ctx, *may_bail);
            *may_bail = true;
            if let Room::Bail = room {
                ctx.need_kind = KIND_CORE;
                ctx.need_tile = tile;
                ctx.need_bytes = r.size;
                return Ok(None);
            }
        }
        let buf = self.read(&self.transit, r.offset, r.size, ctx, KIND_CORE, tile, NONE)?;
        if sha256::digest(buf.bytes()) != r.digest {
            return Err(ctx.fail(ERR_DIGEST, KIND_CORE, tile, NONE));
        }
        ctx.reads += 1;
        ctx.bytes += r.size;
        let core = match self.format {
            3 => Core::parse_v3(buf, tile, r.span.1),
            _ => Core::parse_v2(buf, tile),
        }
        .ok_or_else(|| ctx.fail(ERR_FORMAT, KIND_CORE, tile, NONE))?;
        match self.admit(Key::Core(tile), Item::Core(Arc::new(core)), r.size, ctx) {
            Item::Core(c) => Ok(Some(c)),
            Item::Bytes(_) => Err(ctx.fail(ERR_FORMAT, KIND_CORE, tile, NONE)),
        }
    }

    /// Checked bytes of the blocks `wanted` ((tile, block, file offset, size, digest), sorted by tile then block)
    /// into `out` (same order): hits from the cache, the rest read in runs of consecutive blocks and admitted
    /// together (one room-making for all of them, as `QueryPages._admit_many`). False when Python must make room.
    fn blocks(
        &self,
        kind: u32,
        wanted: &[(u32, u32, u64, u64, [u8; 32])],
        out: &mut Vec<Arc<Buf>>,
        ctx: &mut ChunkCtx,
        may_bail: &mut bool,
    ) -> Result<bool, Fail> {
        let file = if kind == KIND_DETAIL {
            self.details.as_ref().ok_or_else(|| ctx.fail(ERR_IO, kind, NONE, NONE))?
        } else {
            &self.transit
        };
        let key = |t: u32, b: u32| if kind == KIND_DETAIL { Key::Detail(t, b) } else { Key::Block(t, b) };
        let mut got: Vec<Option<Arc<Buf>>> = Vec::with_capacity(wanted.len());
        let mut missing = Vec::new();
        {
            let mut st = self.lock();
            let mut total = 0u64;
            for (i, w) in wanted.iter().enumerate() {
                match self.touch(&mut st, key(w.0, w.1)) {
                    Some(Item::Bytes(b)) => {
                        if kind == KIND_DETAIL {
                            ctx.detail_hits += 1;
                        } else {
                            ctx.hits += 1;
                        }
                        got.push(Some(b));
                    }
                    _ => {
                        got.push(None);
                        missing.push(i);
                        total += w.3;
                    }
                }
            }
            if !missing.is_empty() {
                let room = self.make_room(&mut st, total, ctx, *may_bail);
                *may_bail = true;
                if let Room::Bail = room {
                    ctx.need_kind = kind;
                    ctx.need_tile = wanted[missing[0]].0;
                    ctx.need_bytes = total;
                    return Ok(false);
                }
            }
        }
        // runs: consecutive blocks of one tile whose file ranges touch, up to RUN_BYTES
        let mut at = 0;
        while at < missing.len() {
            let first = &wanted[missing[at]];
            let mut end = at + 1;
            while end < missing.len() {
                let (prev, next) = (&wanted[missing[end - 1]], &wanted[missing[end]]);
                if next.0 != first.0 || next.1 != prev.1 + 1 || next.2 != prev.2 + prev.3
                    || next.2 + next.3 - first.2 > RUN_BYTES
                {
                    break;
                }
                end += 1;
            }
            let last = &wanted[missing[end - 1]];
            let run = self.read(file, first.2, last.2 + last.3 - first.2, ctx, kind, first.0, first.1)?;
            if kind == KIND_DETAIL {
                ctx.detail_reads += 1;
                ctx.detail_bytes += last.2 + last.3 - first.2;
            } else {
                ctx.reads += 1;
                ctx.bytes += last.2 + last.3 - first.2;
            }
            for &i in &missing[at..end] {
                let w = &wanted[i];
                let lo = (w.2 - first.2) as usize;
                let piece = &run.bytes()[lo..lo + w.3 as usize];
                if sha256::digest(piece) != w.4 {
                    return Err(ctx.fail(ERR_DIGEST, kind, w.0, w.1));
                }
                let mut buf = Buf::zeroed(piece.len());
                buf.bytes_mut().copy_from_slice(piece);
                got[i] = Some(match self.admit(key(w.0, w.1), Item::Bytes(Arc::new(buf)), w.3, ctx) {
                    Item::Bytes(b) => b,
                    Item::Core(_) => return Err(ctx.fail(ERR_FORMAT, kind, w.0, w.1)),
                });
            }
            at = end;
        }
        out.clear();
        out.extend(got.into_iter().map(|b| b.expect("every block resolved")));
        Ok(true)
    }
}

fn kind_index(key: Key) -> usize {
    match key {
        Key::Core(_) => 0,
        Key::Block(..) => 1,
        Key::Detail(..) => 2,
    }
}

/// A chunk call's status: 0, NEED_ROOM, CHUNK_ERROR, or a kernel status.
fn chunk_status(call: impl FnOnce() -> Result<i64, Result<Fail, i32>>) -> i64 {
    match catch_unwind(AssertUnwindSafe(call)) {
        Ok(Ok(n)) => n,
        Ok(Err(Ok(Fail))) => CHUNK_ERROR as i64,
        Ok(Err(Err(code))) => code as i64,
        Err(_) => INVALID as i64,
    }
}

// ------------------------------------------------------------------------------------------------ API
unsafe fn path_of(ptr: *const u8, len: usize) -> Option<std::path::PathBuf> {
    if ptr.is_null() {
        return None;
    }
    let raw = slice::from_raw_parts(ptr, len);
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        Some(std::path::PathBuf::from(std::ffi::OsStr::from_bytes(raw)))
    }
    #[cfg(not(unix))]
    {
        std::str::from_utf8(raw).ok().map(std::path::PathBuf::from)
    }
}

/// Open a store over `transit.bin` (and `details.bin`, if given) of a compact sidecar. Per tile `t`: core chunk
/// at `core_off[t]`, `core_size[t]` bytes (0: no core), SHA-256 `core_sha[32 t..]`, unpack blocks in
/// `[span_first[t], span_first[t] + span_total[t])`. `format`: 2 or 3 (core format). `policy`: 0 pages-first,
/// 1 lru. Returns 0, or -1 (invalid arguments, an entry outside its file), -6 (cannot open).
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_open_v1(
    transit_path: *const u8,
    transit_len: usize,
    details_path: *const u8,
    details_len: usize,
    n_tiles: usize,
    core_off: *const u64,
    core_size: *const u64,
    core_sha: *const u8,
    span_first: *const u64,
    span_total: *const u64,
    format: u32,
    budget: u64,
    policy: u32,
    drop_cache: i32,
    out: *mut *mut Store,
) -> i32 {
    status(|| {
        if out.is_null() || !(format == 2 || format == 3) || policy > POLICY_LRU || n_tiles >= NONE as usize {
            return Err(INVALID);
        }
        *out = std::ptr::null_mut();
        let transit = path_of(transit_path, transit_len).ok_or(INVALID)?;
        let transit = File::open(transit).map_err(|_| -6)?;
        let details = match path_of(details_path, details_len) {
            Some(p) => Some(File::open(p).map_err(|_| -6)?),
            None => None,
        };
        let size = transit.metadata().map_err(|_| -6)?.len();
        if drop_cache != 0 {
            fadvise::random(&transit);
            if let Some(d) = &details {
                fadvise::random(d);
            }
        }
        let n = n_tiles;
        let (off, sz, first, total) = if n == 0 {
            (&[][..], &[][..], &[][..], &[][..])
        } else {
            (
                slice::from_raw_parts(core_off, n),
                slice::from_raw_parts(core_size, n),
                slice::from_raw_parts(span_first, n),
                slice::from_raw_parts(span_total, n),
            )
        };
        let sha = if n == 0 { &[][..] } else { slice::from_raw_parts(core_sha, 32 * n) };
        let mut cores = Vec::with_capacity(n);
        for t in 0..n {
            let r = CoreRef {
                offset: off[t],
                size: sz[t],
                digest: sha[32 * t..32 * t + 32].try_into().unwrap(),
                span: (first[t], total[t]),
            };
            let core_end = r.offset.checked_add(r.size).ok_or(INVALID)?;
            let span_end = r.span.0.checked_add(r.span.1).ok_or(INVALID)?;
            if r.size > 0 && (core_end > size || span_end > size) {
                return Err(INVALID);
            }
            cores.push(r);
        }
        let store = Store {
            transit,
            details,
            cores,
            format,
            policy,
            drop_cache: drop_cache != 0,
            state: Mutex::new(State {
                budget,
                resident: 0,
                map: HashMap::new(),
                order: BTreeMap::new(),
                duplicates: 0,
                evictions: 0,
                counts: [0; 3],
            }),
            clock: AtomicU64::new(0),
            outside: AtomicU64::new(0),
            evictable: AtomicU64::new(0),
            page_stamp: AtomicU64::new(u64::MAX),
        };
        *out = Box::into_raw(Box::new(store));
        Ok(())
    })
}

#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_free_v1(store: *mut Store) {
    if !store.is_null() {
        drop(Box::from_raw(store));
    }
}

/// The byte budget shared with Python (`PageCache.budget`); entries beyond it are evicted at the next admission.
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_set_budget_v1(store: *const Store, budget: u64) {
    if let Some(s) = store.as_ref() {
        s.lock().budget = budget;
    }
}

/// Python's side of the budget (see the module notes): `outside` bytes, whether some decoded page is evictable
/// and the oldest such page's stamp (`lru`). Returns this store's resident bytes (read after publishing).
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_publish_v1(store: *const Store, outside: u64, evictable: i32, page_stamp: u64) -> u64 {
    let Some(s) = store.as_ref() else { return 0 };
    s.outside.store(outside, SeqCst);
    s.page_stamp.store(page_stamp, SeqCst);
    s.evictable.store((evictable != 0) as u64, SeqCst);
    s.lock().resident
}

/// A new stamp on this store's clock (Python stamps decoded pages with it under the `lru` order).
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_tick_v1(store: *const Store) -> u64 {
    store.as_ref().map_or(0, |s| s.tick())
}

/// Evict the oldest entry if its stamp is below `before` (`u64::MAX`: unconditionally). Returns the bytes freed
/// (0: nothing evicted). Counted in `ctx.evictions` (if not null).
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_evict_v1(store: *const Store, ctx: *mut ChunkCtx, before: u64) -> u64 {
    let Some(s) = store.as_ref() else { return 0 };
    let mut st = s.lock();
    match st.order.keys().next() {
        Some(&t) if t < before => {
            let freed = s.evict_oldest(&mut st);
            if let Some(c) = ctx.as_mut() {
                c.evictions += 1;
            }
            freed
        }
        _ => 0,
    }
}

/// Evict oldest entries until this store holds at most `target` bytes. Returns the bytes now held.
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_trim_v1(store: *const Store, ctx: *mut ChunkCtx, target: u64) -> u64 {
    let Some(s) = store.as_ref() else { return 0 };
    let mut st = s.lock();
    while st.resident > target && s.evict_oldest(&mut st) > 0 {
        if let Some(c) = ctx.as_mut() {
            c.evictions += 1;
        }
    }
    st.resident
}

/// State: resident bytes, entries, oldest stamp (`u64::MAX`: none), budget, duplicate reads, cores, unpack
/// blocks, detail blocks, evictions, index bytes. Copies up to `n` values, returns how many exist.
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_state_v1(store: *const Store, out: *mut u64, n: usize) -> usize {
    let Some(s) = store.as_ref() else { return 0 };
    let st = s.lock();
    let v = [
        st.resident,
        st.map.len() as u64,
        st.order.keys().next().copied().unwrap_or(u64::MAX),
        st.budget,
        st.duplicates,
        st.counts[0],
        st.counts[1],
        st.counts[2],
        st.evictions,
        (s.cores.capacity() * std::mem::size_of::<CoreRef>()) as u64,
    ];
    if !out.is_null() {
        for (i, x) in v.iter().take(n).enumerate() {
            *out.add(i) = *x;
        }
    }
    v.len()
}

/// `opennav_tiles_v2_run_cores_v1` over the store: sweep tiles for as long as the next tile has a search core,
/// reading, checking and admitting missing cores here. Stops when the search ends, when the next tile has no
/// core (a full page: Python steps it), when `swept` is full, or when a core needs Python to make room
/// (returns NEED_ROOM; `report` then describes the state as after the last sweep, exactly). Returns 0, a
/// kernel status, NEED_ROOM or CHUNK_ERROR.
#[no_mangle]
pub unsafe extern "C" fn opennav_tiles_v2_run_store_v1(
    handle: *mut QueryV2,
    store: *const Store,
    ctx: *mut ChunkCtx,
    alpha: f64,
    beta: f64,
    swept: *mut u32,
    cap: usize,
    n_swept: *mut usize,
    report: *mut ReportV2,
) -> i32 {
    chunk_status(|| {
        let (q, s, ctx) = (&mut *handle, &*store, &mut *ctx);
        *n_swept = 0;
        if q.n_tiles() != s.cores.len() || (cap > 0 && swept.is_null()) {
            return Err(Err(INVALID));
        }
        let out = if cap == 0 { &mut [][..] } else { slice::from_raw_parts_mut(swept, cap) };
        let mut may_bail = ctx.force == 0;
        let mut n = 0usize;
        let mut next = (*report).next;
        while next != NONE && n < cap {
            if s.cores.get(next as usize).ok_or(Err(INVALID))?.size == 0 {
                break;
            }
            let Some(core) = s.core(next, ctx, &mut may_bail).map_err(Ok)? else {
                return Err(Err(NEED_ROOM));
            };
            core.sweep(q, alpha, beta).map_err(Err)?;
            drop(core);
            q.report(&mut *report).map_err(Err)?;
            out[n] = next;
            n += 1;
            *n_swept = n;
            next = (*report).next;
        }
        Ok(0)
    }) as i32
}

/// Unpack every core step of a path (`steps`: (tile, local, slot, kind) per step, kind 1 = core arc `local`
/// of `tile`) from the store's cores and unpack blocks, as `opennav_tiles_unpack_blocks_v1` does from blocks
/// Python fetched: per transit edge its tile, local id, key, length, time at the query minute and real (ETA)
/// turn cost, in path order. `step_end[i]` receives the output count after step `i` (full steps add nothing).
/// Returns the count, -4 if `capacity` is too small, NEED_ROOM or CHUNK_ERROR.
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_unpack_v1(
    store: *const Store,
    ctx: *mut ChunkCtx,
    steps: *const StepV2,
    n_steps: usize,
    alpha: f64,
    beta: f64,
    has_traffic: i32,
    out_tile: *mut u32,
    out_local: *mut u32,
    out_key: *mut u64,
    out_length: *mut f64,
    out_time: *mut f64,
    out_turn: *mut f64,
    step_end: *mut u32,
    capacity: usize,
) -> i64 {
    chunk_status(|| {
        let (s, ctx) = (&*store, &mut *ctx);
        let steps = if n_steps == 0 { &[][..] } else { slice::from_raw_parts(steps, n_steps) };
        let mut may_bail = ctx.force == 0;
        // the cores of the path's core steps, in path order, then each step's block
        let mut cores: HashMap<u32, Arc<Core>> = HashMap::new();
        let mut which: Vec<(u32, u32)> = Vec::new(); // per core step: (tile, block)
        for st in steps.iter().filter(|st| st.kind == STEP_CORE) {
            let core = match cores.get(&st.tile) {
                Some(c) => c.clone(),
                None => {
                    if s.cores.get(st.tile as usize).map_or(true, |r| r.size == 0) {
                        return Err(Err(INVALID));
                    }
                    let Some(c) = s.core(st.tile, ctx, &mut may_bail).map_err(Ok)? else {
                        return Err(Err(NEED_ROOM));
                    };
                    cores.insert(st.tile, c.clone());
                    c
                }
            };
            let roots = core.roots();
            let b = roots.partition_point(|&r| r <= st.local);
            if b == 0 || b > core.n_blocks {
                return Err(Ok(ctx.fail(ERR_SPAN, KIND_BLOCK, st.tile, NONE)));
            }
            which.push((st.tile, (b - 1) as u32));
        }
        // the blocks they use, sorted (tile, block); read in runs, admitted together
        let mut wanted: Vec<(u32, u32)> = which.clone();
        wanted.sort_unstable();
        wanted.dedup();
        let mut refs = Vec::with_capacity(wanted.len());
        for &(t, b) in &wanted {
            let r = s.cores[t as usize];
            let Some((lo, size, sha)) = cores[&t].block(b as usize, r.span) else {
                return Err(Ok(ctx.fail(ERR_SPAN, KIND_BLOCK, t, b)));
            };
            refs.push((t, b, lo, size, sha));
        }
        let mut bufs = Vec::new();
        if !s.blocks(KIND_BLOCK, &refs, &mut bufs, ctx, &mut may_bail).map_err(Ok)? {
            return Err(Err(NEED_ROOM));
        }
        let mut parsed: Vec<Option<UnpackBlock>> = (0..bufs.len()).map(|_| None).collect();
        let mut count = 0usize;
        let mut k = 0usize;
        for (i, st) in steps.iter().enumerate() {
            if st.kind == STEP_CORE {
                let (t, b) = which[k];
                k += 1;
                let j = wanted.binary_search(&(t, b)).map_err(|_| Err(INVALID))?;
                if parsed[j].is_none() {
                    let buf = &bufs[j];
                    let p = parse_unpack_block(buf.bytes().as_ptr(), buf.len, t)
                        .map_err(|_| Ok(ctx.fail(ERR_FORMAT, KIND_BLOCK, t, b)))?;
                    parsed[j] = Some(p);
                }
                let blk = parsed[j].as_ref().unwrap();
                let r = st.local.checked_sub(blk.first_root).ok_or(Err(INVALID))? as usize;
                if r >= blk.n_roots {
                    return Err(Err(INVALID));
                }
                let (lo, hi) = (blk.root_off[r] as usize, blk.root_off[r + 1] as usize);
                if count + (hi - lo) > capacity {
                    return Err(Err(CAPACITY));
                }
                for leaf in lo..hi {
                    let te = blk.leaf_te[leaf] as usize;
                    let free = blk.t_free[te];
                    let time = if has_traffic != 0 && blk.traffic {
                        let f = 1.0 + blk.t_u[te] * (alpha + blk.t_krad[te] * beta);
                        free * f.max(0.8).min(4.0)
                    } else {
                        free
                    };
                    *out_tile.add(count) = t;
                    *out_local.add(count) = if blk.t_local32.is_empty() { blk.t_local16[te] as u32 } else { blk.t_local32[te] };
                    *out_key.add(count) = blk.t_key[te];
                    *out_length.add(count) = blk.t_length[te];
                    *out_time.add(count) = time;
                    *out_turn.add(count) = blk.eta[blk.leaf_eta[leaf] as usize];
                    count += 1;
                }
            }
            if !step_end.is_null() {
                *step_end.add(i) = u32::try_from(count).map_err(|_| Err(INVALID))?;
            }
        }
        drop(parsed);
        Ok(count as i64)
    })
}

/// Edge keys and lengths of detail blocks `req` (sorted, unique) of compact page `tile` (`edges` edges,
/// `detail_edges` per block; the page's directory: `offsets` u64[n_blocks + 1], `shas` u8[32 n_blocks], checked
/// by the caller for shape), as `QueryPages.details` and `compact.detail_block` read them: block `req[i]`'s
/// keys go to `out_key[out_at[i]..]` and its lengths to `out_len[out_at[i]..]`. Returns the edges copied,
/// NEED_ROOM or CHUNK_ERROR.
#[no_mangle]
pub unsafe extern "C" fn opennav_chunks_details_v1(
    store: *const Store,
    ctx: *mut ChunkCtx,
    tile: u32,
    edges: u64,
    detail_edges: u64,
    offsets: *const u64,
    shas: *const u8,
    n_blocks: usize,
    req: *const u32,
    n_req: usize,
    out_key: *mut u64,
    out_len: *mut f64,
    capacity: usize,
    out_at: *mut u32,
) -> i64 {
    chunk_status(|| {
        let (s, ctx) = (&*store, &mut *ctx);
        if detail_edges == 0 || offsets.is_null() || (n_blocks > 0 && shas.is_null()) {
            return Err(Err(INVALID));
        }
        let offsets = slice::from_raw_parts(offsets, n_blocks + 1);
        let shas = if n_blocks == 0 { &[][..] } else { slice::from_raw_parts(shas, 32 * n_blocks) };
        let req = if n_req == 0 { &[][..] } else { slice::from_raw_parts(req, n_req) };
        let mut refs = Vec::with_capacity(n_req);
        for &b in req {
            let bi = b as usize;
            if bi >= n_blocks {
                return Err(Ok(ctx.fail(ERR_SPAN, KIND_DETAIL, tile, b)));
            }
            let (lo, hi) = (offsets[bi], offsets[bi + 1]);
            if lo > hi {
                return Err(Ok(ctx.fail(ERR_SPAN, KIND_DETAIL, tile, b)));
            }
            refs.push((tile, b, lo, hi - lo, shas[32 * bi..32 * bi + 32].try_into().unwrap()));
        }
        let mut may_bail = ctx.force == 0;
        let mut bufs = Vec::new();
        if !s.blocks(KIND_DETAIL, &refs, &mut bufs, ctx, &mut may_bail).map_err(Ok)? {
            return Err(Err(NEED_ROOM));
        }
        let mut at = 0usize;
        for (i, (&b, buf)) in req.iter().zip(&bufs).enumerate() {
            let lo = b as u64 * detail_edges;
            let n = (edges.min(lo + detail_edges)).saturating_sub(lo) as usize;
            if n == 0 || buf.len != 16 * n {
                return Err(Ok(ctx.fail(ERR_DIGEST, KIND_DETAIL, tile, b)));
            }
            if at + n > capacity {
                return Err(Err(CAPACITY));
            }
            let keys = buf.view::<u64>(0, n).ok_or(Err(INVALID))?;
            let lens = buf.view::<f64>(8 * n, n).ok_or(Err(INVALID))?;
            std::ptr::copy_nonoverlapping(keys.as_ptr(), out_key.add(at), n);
            std::ptr::copy_nonoverlapping(lens.as_ptr(), out_len.add(at), n);
            *out_at.add(i) = at as u32;
            at += n;
        }
        Ok(at as i64)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_subset() {
        let v = parse_json(br#"{"a":[1,2,{"b":"<u4"}],"c":true,"d":-3,"e":1.5,"f":null,"g":"x\"y"}"#).unwrap();
        assert_eq!(v.get("c"), Some(&Json::Bool(true)));
        assert_eq!(v.get("d").and_then(Json::int), Some(-3));
        assert_eq!(v.get("e"), Some(&Json::Num));
        assert_eq!(v.get("g"), Some(&Json::Str("x\"y".into())));
        assert!(parse_json(b"{\"a\":1} x").is_none());
        assert!(parse_json(b"{\"a\":").is_none());
    }

    #[test]
    fn u16_ids_map_none() {
        use crate::transit::CoreIndex;
        assert_eq!(CoreIndex::get(u16::MAX), NONE);
        assert_eq!(CoreIndex::get(7u16), 7);
    }
}
