//! Native securityfs deployment and initialization of Lua-LSM artifacts.

#![forbid(unsafe_code)]

mod client;
mod securityfs;

pub use client::{DrainCapability, LuaLsmClient};
pub use securityfs::{NativeSecurityFs, SecurityFs};
