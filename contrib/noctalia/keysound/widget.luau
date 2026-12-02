--!nonstrict
-- Keysound bar widget. State comes from service.luau (the `keysound watch` stream), so
-- nothing here polls. Click opens the settings panel, right-click mutes, scroll sets volume.

local PANEL = "neihyud/keysound:panel"
local state = { running = false }

local function volumeText(v)
  return tostring(math.floor((v or 0) * 100 + 0.5)) .. "%"
end

local function render()
  local s = state
  if not s.running then
    barWidget.setGlyph("keyboard-off")
    barWidget.setGlyphColor("outline")
    barWidget.setText("")
    barWidget.setTooltip({ { "Keysound", "not running" }, { "Click", "settings (start from there)" } })
    return
  end

  local status
  if s.muted then
    barWidget.setGlyph("keyboard-off")
    barWidget.setGlyphColor("on_surface_variant")
    status = "muted"
  elseif not s.allowed then
    barWidget.setGlyph("headphones-off")
    barWidget.setGlyphColor("on_surface_variant")
    status = "silent: no headphones"
  else
    barWidget.setGlyph(s.only_headphones and "headphones" or "keyboard")
    barWidget.setGlyphColor("primary")
    status = "playing"
  end

  barWidget.setText(noctalia.getConfig("show_switch") and s.switch or "")

  local rows = {
    { "Keysound", status },
    { "Build", string.format("%s · %s · %s", s.switch, s.case, s.foam) },
    { "Volume", volumeText(s.volume) },
  }
  if s.output then
    table.insert(rows, { "Output", s.output.sink .. (s.output.headphones and " (headphones)" or " (speakers)") })
  end
  table.insert(rows, { "Click / right / scroll", "settings · mute · volume" })
  barWidget.setTooltip(rows)
end

local function onStatus(line)
  local value = type(line) == "string" and noctalia.json.decode(line) or nil
  if type(value) == "table" then
    state = value
    render()
  end
end

noctalia.state.watch("status", onStatus)
onStatus(noctalia.state.get("status"))
render()

function onClick()
  noctalia.togglePanel(PANEL)
end

function onRightClick()
  if state.running then
    noctalia.runAsync({ "keysound", "toggle" })
  else
    noctalia.runAsync({ "systemctl", "--user", "start", "keysound.service" })
  end
end

function onScroll(axis, steps)
  if axis ~= "vertical" or not state.running then
    return
  end
  -- Negative steps scroll up: louder.
  noctalia.runAsync({ "keysound", "set", "volume", string.format("%+.2f", -steps * 0.05) })
end
