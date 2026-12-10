-- Altype for Rime: sits after key_binder (before speller) so Rime's own
-- key_binder, selector, and navigator handle all selection and navigation
-- using the user's schema keys. This processor handles only:
--   - the Altype trigger keys (open / close)
--   - the invisible tick key from altype_glib (refresh slow rows)
--   - Escape while open (close Altype, keep Rime's composing text)
--   - Return while open (commit the highlighted row)
-- Typing more letters or Backspace changes ctx.input, which closes Altype.

local core = require("altype_core")

local kRejected, kAccepted, kNoop = 0, 1, 2

local function init(env)
  local config = env.engine.schema.config
  -- altype/keys: a list of { key: Alt+slash, plugin: rewrite }
  env.plugins = {}
  for i = 0, config:get_list_size("altype/keys") - 1 do
    local key = config:get_string("altype/keys/@" .. i .. "/key")
    local plugin = config:get_string("altype/keys/@" .. i .. "/plugin")
    if key and plugin then env.plugins[key] = plugin end
  end
  if next(env.plugins) == nil then env.plugins["Alt+slash"] = "rewrite" end

  env.on_commit = env.engine.context.commit_notifier:connect(function(ctx)
    if core.active then
      core.picked(ctx:get_commit_text())
      core.reset()
    end
  end)
  env.on_update = env.engine.context.update_notifier:connect(function(ctx)
    if core.active and ctx.input ~= core.opened_input then
      core.close()
    end
  end)
end

local function fini(env)
  env.on_commit:disconnect()
  env.on_update:disconnect()
end

local function func(key, env)
  if key:release() then return kNoop end
  local ctx = env.engine.context
  local name = key:repr()

  if key.keycode == core.tick_keyval then  -- altype_glib: slow rows came in
    if not core.active then return kNoop end
    core.refresh()
    ctx:refresh_non_confirmed_composition()
    return kAccepted
  end

  if core.active then
    if name == "Escape" or env.plugins[name] then
      core.close()
      ctx:refresh_non_confirmed_composition()
      return kAccepted
    end
    if name == "Return" or name == "KP_Enter" then
      ctx:confirm_current_selection()
      if ctx:is_composing() then ctx:commit() end
      return kAccepted
    end
    -- Pass everything else to Rime's speller / selector / navigator.
    return kNoop
  end

  local plugin = env.plugins[name]
  if not plugin or not ctx:is_composing() then
    return kNoop
  end
  core.open(plugin, ctx:get_commit_text(), ctx.input)
  ctx:refresh_non_confirmed_composition()
  return kAccepted
end

return { init = init, func = func, fini = fini }
