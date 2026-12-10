-- Altype for Rime: state shared by altype_processor and altype_filter.
-- Talks to `altype serve` through altype_helper.py (next to this file).
--
-- Two modes:
--   streaming: altype_glib.so loaded in a GLib frontend (ibus-rime). The
--     list opens at once with the fast rows; slow rows arrive later through
--     a tick key the module sends on the frontend's main loop.
--   blocking: anywhere else. Rime waits for all rows (up to ALTYPE_RIME_WAIT).

local M = {
  active = false, rows = {}, infos = {}, session = nil, revision = 0,
  pending = false, error = nil, ms = 0, streaming = false, opened_input = nil,
}

local dir = rime_api.get_user_data_dir() .. "/lua/"
package.cpath = dir .. "?.so;" .. package.cpath
local has_glib, glib = pcall(require, "altype_glib")
if has_glib then
  M.streaming = glib.install()
  M.tick_keyval = glib.tick_keyval
end
if os.getenv("ALTYPE_RIME_DEBUG") then
  io.stderr:write("altype: altype_glib ", has_glib and "loaded" or ("failed: " .. tostring(glib)),
    ", streaming ", tostring(M.streaming), "\n")
end

local function quote(s)
  return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function helper()
  return os.getenv("ALTYPE_RIME_HELPER") or (dir .. "altype_helper.py")
end

local function run(args, env)
  local cmd = (env or "") .. "/usr/bin/python3 -I " .. quote(helper()) .. " " .. args
  local p = io.popen(cmd .. " 2>&1")
  local out = p:read("*a")
  p:close()
  return out
end

local function background(args)
  os.execute("/usr/bin/python3 -I " .. quote(helper()) .. " " .. args .. " >/dev/null 2>&1 &")
end

local function now_ms()
  local p = io.popen("date +%s%3N")
  local t = tonumber(p:read("*l"))
  p:close()
  return t or 0
end

local function parse(out)
  M.rows, M.infos, M.error, M.pending = {}, {}, nil, false
  local saw_session = false
  for line in out:gmatch("[^\n]+") do
    local kind, a, b, c = line:match("^(%a+)\t?([^\t]*)\t?([^\t]*)\t?(.*)$")
    if kind == "session" then
      M.session, saw_session = a, true
    elseif kind == "revision" then
      M.revision = tonumber(a) or M.revision
    elseif kind == "pending" then
      M.pending = a == "1"
    elseif kind == "row" then
      table.insert(M.rows, { id = a, text = b, note = c })
    elseif kind == "info" then
      table.insert(M.infos, a)
    elseif kind == "error" then
      M.error = a
    end
  end
  if M.error == nil and not saw_session then
    M.error = "no reply from altype_helper.py: " .. out
  end
end

function M.reset()
  if M.streaming then
    glib.cancel()
    glib.set_vertical(false)
  end
  M.active, M.rows, M.infos, M.session, M.error = false, {}, {}, nil, nil
  M.revision, M.pending, M.opened_input = 0, false, nil
end

-- Ask the core for rows about `text`.
function M.open(plugin, text, input)
  M.reset()
  local t0 = now_ms()
  parse(run("open " .. quote(plugin) .. " " .. quote(text), M.streaming and "ALTYPE_RIME_WAIT=0 " or nil))
  M.ms = now_ms() - t0
  M.active = true
  M.opened_input = input
  if M.streaming then glib.set_vertical(true) end
  if M.streaming and M.pending and M.session then
    glib.watch({ "/usr/bin/python3", "-I", helper(), "follow", M.session, tostring(M.revision) })
  end
end

-- A tick came: load the rows that arrived since.
function M.refresh()
  if not M.session then return end
  parse(run("view " .. quote(M.session)))
end

-- A row was committed: tell the core, without waiting.
function M.picked(text)
  if not M.session then return end
  for _, row in ipairs(M.rows) do
    if row.text == text then
      background("pick " .. quote(M.session) .. " " .. quote(row.id))
      return
    end
  end
end

function M.close()
  if M.session then background("close " .. quote(M.session)) end
  M.reset()
end

return M
