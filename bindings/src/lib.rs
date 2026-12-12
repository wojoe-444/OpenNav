//! In-process Python bindings for the `native/` search (#64).
//!
//! `core` is plain Rust (tested by `cargo test`, no Python needed); `python` wraps it with PyO3 and
//! is compiled only with the `python` feature, which maturin enables. Nothing here touches the
//! network, writes files or changes `native/`.

pub mod core;
#[cfg(feature = "python")]
mod python;
