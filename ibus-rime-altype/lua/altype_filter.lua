-- Altype for Rime: while the Altype list is open, show its rows in place of
-- Rime's candidates. Otherwise pass Rime's candidates through untouched.

local core = require("altype_core")

return function(input, env)
  if core.active and env.engine.context.input ~= core.opened_input then
    core.close()
  end
  if not core.active then
    for cand in input:iter() do yield(cand) end
    return
  end
  local seg = env.engine.context.composition:back()
  local s, e = seg.start, seg._end
  local first = nil
  for cand in input:iter() do first = cand.text break end

  local function note_row(note)
    if first then yield(Candidate("altype", s, e, first, note)) end
  end

  if core.error then
    note_row("altype: " .. core.error)
    return
  end
  local infos = table.concat(core.infos, "; ")
  for i, row in ipairs(core.rows) do
    local note = row.note
    if i == 1 and infos ~= "" then note = (note ~= "" and note .. "  " or "") .. infos end
    yield(Candidate("altype", s, e, row.text, note))
  end
  if core.pending then
    note_row("altype: thinking…")
  elseif #core.rows == 0 then
    note_row("altype: nothing for this")
  end
end
