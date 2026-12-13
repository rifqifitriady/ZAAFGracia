//! Lua states for plugin bundles.

use mlua::chunk::ChunkMode;
use mlua::{Function, Lua, LuaOptions, StdLib};

use crate::manifest::Limits;

/// Libraries opened in each state. `coroutine`, `io`, `os`, `package` and
/// `debug` are never opened.
fn libs() -> StdLib {
    StdLib::STRING | StdLib::TABLE | StdLib::MATH | StdLib::UTF8
}

fn new_lua(limits: Limits) -> mlua::Result<Lua> {
    let lua = Lua::new_with(libs(), LuaOptions::new())?;
    lua.set_memory_limit(limits.max_memory_bytes as usize)?;
    Ok(lua)
}

fn compile(lua: &Lua, name: &str, source: &str) -> mlua::Result<Function> {
    lua.load(source)
        .set_name(format!("={name}"))
        .set_mode(ChunkMode::Text)
        .into_function()
}

/// Load-time check: the script compiles as Lua 5.4 text (bytecode refused).
pub(crate) fn compile_check(name: &str, source: &str, limits: Limits) -> mlua::Result<()> {
    let lua = new_lua(limits)?;
    compile(&lua, name, source).map(|_| ())
}
