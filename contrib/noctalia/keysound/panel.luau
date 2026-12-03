--!nonstrict
-- Keysound settings panel. Reads the daemon state from service.luau (shared "status" key)
-- and writes every change through `keysound set KEY VALUE`, which saves the config file and
-- makes the daemon reload it. Writes go one at a time (each `set` rewrites the whole file);
-- a newer value for the same key replaces a queued one, so dragging a slider sends one write.

local st = { running = false }
local options = nil -- from `keysound list --json`, re-fetched on every open to pick up imported packs
local fetching = false
local message = "" -- last error from a write, or a hint
local closeButton = true

-- ── writes ──────────────────────────────────────────────────────────────────

local queue, pending, busy = {}, {}, false

local function flush()
  if busy then
    return
  end
  local key = table.remove(queue, 1)
  if key == nil then
    return
  end
  local value = pending[key]
  pending[key] = nil
  busy = true
  noctalia.runAsync({ "keysound", "set", key, value }, function(r)
    busy = false
    if r.exitCode ~= 0 then
      message = noctalia.string.trim(r.stderr ~= "" and r.stderr or r.stdout)
      render()
    end
    flush()
  end, 10000)
end

local function set(key, value)
  if pending[key] == nil then
    table.insert(queue, key)
  end
  pending[key] = tostring(value)
  message = ""
  flush()
end

local function run(argv)
  noctalia.runAsync(argv, function(r)
    if r.exitCode ~= 0 then
      message = noctalia.string.trim(r.stderr ~= "" and r.stderr or r.stdout)
      render()
    end
  end, 15000)
end

-- ── helpers ─────────────────────────────────────────────────────────────────

local function indexOf(list, value)
  for i, v in ipairs(list) do
    if v == value then
      return i - 1 -- ui.select is zero-based
    end
  end
  return 0
end

local function contains(list, value)
  for _, v in ipairs(list) do
    if v == value then
      return true
    end
  end
  return false
end

local function without(list, drop)
  local out = {}
  for _, v in ipairs(list) do
    if not drop(v) then
      table.insert(out, v)
    end
  end
  return out
end

-- fnmatch subset (* and ?) as a Lua pattern, to find which patterns silence a keyboard.
local function globMatches(glob, name)
  local p = glob:gsub("[%^%$%(%)%%%.%[%]%+%-]", "%%%0"):gsub("%*", ".*"):gsub("%?", ".")
  return name:match("^" .. p .. "$") ~= nil
end

-- A device name as an fnmatch pattern that matches only itself.
local function globEscape(name)
  return (name:gsub("[%*%?%[]", "[%0]"))
end

local function fmt(x)
  return string.format("%.1f", x or 0)
end

-- ── UI ──────────────────────────────────────────────────────────────────────

local function heading(text)
  return ui.label({ text = text, fontWeight = "medium", color = "on_surface_variant" })
end

local function section(title, control)
  return ui.column({ gap = 8 }, { heading(title), control })
end

local function toggleRow(label, checked, onChange, hint)
  local children = {
    ui.toggle({ checked = checked, onChange = onChange }),
    ui.label({ text = label, flexGrow = 1 }),
  }
  local row = ui.row({ gap = 12, align = "center" }, children)
  if hint == nil or hint == "" then
    return row
  end
  return ui.column({ gap = 4 }, { row, ui.label({ text = hint, color = "on_surface_variant", fontSize = 12 }) })
end

local function slider(title, key, min, max, step, value, show, commit)
  return section(`{title} - {show(value)}`, ui.slider({
    key = key,
    min = min,
    max = max,
    step = step,
    value = value,
    onChange = function(v)
      commit(tonumber(v) or value, false)
    end,
    onDragEnd = function()
      commit(nil, true)
    end,
  }))
end

-- Slider drafts: onChange moves the draft, onDragEnd writes it.
local drafts = {}
local function sliderCommit(key, apply)
  return function(v, done)
    if v ~= nil then
      drafts[key] = v
      render()
    elseif done and drafts[key] ~= nil then
      apply(drafts[key])
      drafts[key] = nil
    end
  end
end

local function statusText()
  if st.muted then
    return "Muted"
  elseif not st.allowed then
    return "Silent: output is not headphones"
  end
  return "Playing"
end

local function notRunning()
  return ui.column({ gap = 12 }, {
    ui.label({ text = "The keysound service is not running.", color = "on_surface" }),
    ui.button({
      text = "Start service",
      glyph = "player-play",
      variant = "primary",
      onClick = function()
        run({ "systemctl", "--user", "start", "keysound.service" })
      end,
    }),
  })
end

local function buildSection()
  local switches, descs = {}, {}
  if options then
    for _, s in ipairs(options.switch) do
      table.insert(switches, s.id)
      descs[s.id] = s.description
    end
  else
    switches = { st.switch }
  end
  local cases = options and options.case or { st.case }
  local foams = options and options.foam or { st.foam }

  return ui.column({ gap = 16 }, {
    section("Switch", ui.column({ gap = 6 }, {
      ui.row({ gap = 8, align = "center" }, {
        ui.select({
          flexGrow = 1,
          options = switches,
          selectedIndex = indexOf(switches, st.switch),
          onChange = function(i)
            local id = switches[(tonumber(i) or 0) + 1]
            st.switch = id
            set("switch", id)
            render()
          end,
        }),
        ui.button({
          glyph = "volume",
          tooltip = "Preview the current build",
          onClick = function()
            run({ "keysound", "try" })
          end,
        }),
      }),
      ui.label({ text = descs[st.switch] or "", color = "on_surface_variant", fontSize = 12 }),
    })),
    ui.row({ gap = 12 }, {
      ui.column({ gap = 8, flexGrow = 1 }, {
        heading("Case"),
        ui.select({
          options = cases,
          selectedIndex = indexOf(cases, st.case),
          onChange = function(i)
            st.case = cases[(tonumber(i) or 0) + 1]
            set("case", st.case)
            render()
          end,
        }),
      }),
      ui.column({ gap = 8, flexGrow = 1 }, {
        heading("Foam"),
        ui.select({
          options = foams,
          selectedIndex = indexOf(foams, st.foam),
          onChange = function(i)
            st.foam = foams[(tonumber(i) or 0) + 1]
            set("foam", st.foam)
            render()
          end,
        }),
      }),
    }),
    slider("Volume", "volume", 0, 200, 5, drafts.volume or math.floor(st.volume * 100 + 0.5),
      function(v) return `{math.floor(v)}%` end,
      sliderCommit("volume", function(v) st.volume = v / 100; set("volume", string.format("%.2f", v / 100)) end)),
    slider("Lube", "lube", 0, 3, 1, drafts.lube or st.lube,
      function(v) return tostring(math.floor(v)) end,
      sliderCommit("lube", function(v) st.lube = v; set("lube", math.floor(v)) end)),
    slider("Pitch", "pitch", -1, 1, 0.1, drafts.pitch or st.sculpt.pitch, fmt,
      sliderCommit("pitch", function(v) st.sculpt.pitch = v; set("pitch", fmt(v)) end)),
    slider("Brightness", "brightness", -1, 1, 0.1, drafts.brightness or st.sculpt.brightness, fmt,
      sliderCommit("brightness", function(v) st.sculpt.brightness = v; set("brightness", fmt(v)) end)),
    slider("Depth", "depth", -1, 1, 0.1, drafts.depth or st.sculpt.depth, fmt,
      sliderCommit("depth", function(v) st.sculpt.depth = v; set("depth", fmt(v)) end)),
    toggleRow("Soften fast typing", st.soften_fast, function(v)
      st.soften_fast = v == "true"
      set("soften_fast", v == "true" and "on" or "off")
      render()
    end, "Quieter, softer keystrokes during fast bursts"),
  })
end

local function mouseControls()
  local sounds = options and options.mouse_sound or { st.mouse_sound }
  local switchNames = { "Same as keyboard" }
  local switchIds = { "" }
  for _, s in ipairs(options and options.switch or {}) do
    table.insert(switchNames, s.id)
    table.insert(switchIds, s.id)
  end
  if not contains(switchIds, st.mouse_switch) then
    table.insert(switchNames, st.mouse_switch)
    table.insert(switchIds, st.mouse_switch)
  end

  return ui.column({ gap = 12 }, {
    ui.row({ gap = 12 }, {
      ui.column({ gap = 8, flexGrow = 1 }, {
        heading("Click sound"),
        ui.select({
          options = sounds,
          selectedIndex = indexOf(sounds, st.mouse_sound),
          onChange = function(i)
            st.mouse_sound = sounds[(tonumber(i) or 0) + 1]
            set("mouse_sound", st.mouse_sound)
            render()
          end,
        }),
      }),
      ui.column({ gap = 8, flexGrow = 1 }, {
        heading("Click switch"),
        ui.select({
          options = switchNames,
          selectedIndex = indexOf(switchIds, st.mouse_switch),
          onChange = function(i)
            st.mouse_switch = switchIds[(tonumber(i) or 0) + 1]
            set("mouse_switch", st.mouse_switch)
            render()
          end,
        }),
      }),
    }),
    slider("Click volume", "mouse_volume", 0, 200, 5, drafts.mouse_volume or math.floor(st.mouse_volume * 100 + 0.5),
      function(v) return `{math.floor(v)}%` end,
      sliderCommit("mouse_volume", function(v)
        st.mouse_volume = v / 100
        set("mouse_volume", string.format("%.2f", v / 100))
      end)),
  })
end

local function outputSection()
  local o = st.output
  local children = {
    toggleRow("Only play through headphones", st.only_headphones, function(v)
      st.only_headphones = v == "true"
      set("only_headphones", v == "true" and "on" or "off")
      render()
    end),
  }
  if o then
    table.insert(children, ui.label({
      text = `{o.sink}: {o.headphones and "headphones" or "speakers"} ({o.why})`,
      color = "on_surface_variant",
      fontSize = 12,
    }))
    local listed = contains(st.headphone_sinks, o.sink)
    if listed or not o.headphones then
      table.insert(children, ui.button({
        text = listed and "Stop treating this output as headphones" or "Treat this output as headphones",
        variant = "outline",
        onClick = function()
          local sinks = without(st.headphone_sinks, function(s) return s == o.sink end)
          if not listed then
            table.insert(sinks, o.sink)
          end
          st.headphone_sinks = sinks
          set("headphone_sinks", table.concat(sinks, ","))
          render()
        end,
      }))
    end
  end
  return section("Output", ui.column({ gap = 8 }, children))
end

local function keyboardSection()
  local rows = {}
  local function row(name, listening)
    local hint = nil
    if not listening then
      for _, p in ipairs(st.ignore_keyboards) do
        if globMatches(p, name) and p ~= globEscape(name) then
          hint = `silenced by pattern "{p}"`
        end
      end
    end
    table.insert(rows, toggleRow(name, listening, function(v)
      local patterns
      if v == "true" then
        patterns = without(st.ignore_keyboards, function(p) return globMatches(p, name) end)
      else
        patterns = table.clone(st.ignore_keyboards)
        table.insert(patterns, globEscape(name))
      end
      st.ignore_keyboards = patterns
      set("ignore_keyboards", table.concat(patterns, ","))
    end, hint))
  end
  for _, name in ipairs(st.keyboards) do
    row(name, true)
  end
  for _, name in ipairs(st.mice) do
    row(name, true)
  end
  for _, name in ipairs(st.ignored_keyboards) do
    row(name, false)
  end
  if #rows == 0 then
    table.insert(rows, ui.label({ text = "No keyboards found.", color = "on_surface_variant" }))
  end
  table.insert(rows, toggleRow("Mouse clicks", st.mouse, function(v)
    st.mouse = v == "true"
    set("mouse", v == "true" and "on" or "off")
    render()
  end, "Soft click on left, right and middle button presses"))
  if st.mouse then
    table.insert(rows, mouseControls())
  end
  return section("Keyboards", ui.column({ gap = 8 }, rows))
end

function render()
  local header = {
    ui.glyph({ name = "keyboard", size = 20, color = "primary" }),
    ui.label({ text = "Keysound", fontSize = 16, fontWeight = "bold", color = "on_surface", flexGrow = 1 }),
  }
  if closeButton then
    table.insert(header, ui.button({ glyph = "close", variant = "ghost", onClick = function() panel.close() end }))
  end

  local body
  if not st.running then
    body = notRunning()
  else
    body = ui.scroll({ flexGrow = 1, gap = 20 }, {
      toggleRow("Sound", not st.muted, function(v)
        st.muted = v ~= "true"
        run({ "keysound", v == "true" and "unmute" or "mute" })
        render()
      end, statusText()),
      buildSection(),
      outputSection(),
      keyboardSection(),
      toggleRow("Notifications", st.notify, function(v)
        st.notify = v == "true"
        set("notify", v == "true" and "on" or "off")
        render()
      end, "On mute, switch change and headphone plug/unplug"),
    })
  end

  local children = { ui.row({ align = "center", gap = 8 }, header), body }
  if message ~= "" then
    table.insert(children, ui.label({ text = message, color = "error", maxLines = 3 }))
  end
  panel.render(ui.column({ flexGrow = 1, gap = 16 }, children))
end

local function onStatus(line)
  local value = type(line) == "string" and noctalia.json.decode(line) or nil
  if type(value) == "table" then
    -- Fields a daemon older than this panel does not send yet.
    value.sculpt = value.sculpt or { pitch = 0, brightness = 0, depth = 0 }
    value.keyboards = value.keyboards or {}
    value.mice = value.mice or {}
    value.ignored_keyboards = value.ignored_keyboards or {}
    value.ignore_keyboards = value.ignore_keyboards or {}
    value.headphone_sinks = value.headphone_sinks or {}
    value.mouse_sound = value.mouse_sound or "KeyA"
    value.mouse_volume = value.mouse_volume or 0.6
    value.mouse_switch = value.mouse_switch or ""
    if value.soften_fast == nil then
      value.soften_fast = true
    end
    st = value
    render()
  end
end

noctalia.state.watch("status", onStatus)

function onOpen(_context)
  closeButton = noctalia.getSetting("shell.show_close_buttons") ~= false
  onStatus(noctalia.state.get("status"))
  if not fetching then
    fetching = true
    noctalia.runAsync({ "keysound", "list", "--json" }, function(r)
      fetching = false
      local value = r.exitCode == 0 and noctalia.json.decode(r.stdout) or nil
      if type(value) == "table" then
        options = value
        render()
      end
    end, 10000)
  end
  render()
end
