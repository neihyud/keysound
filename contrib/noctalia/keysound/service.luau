--!nonstrict
-- Headless service: one `keysound watch` stream for the whole plugin. Every line is the
-- daemon's state as JSON ({"running": false} while it is down); the bar widget and the
-- settings panel watch the "status" key instead of each running their own stream.

noctalia.runStream("keysound watch", function(line)
  noctalia.state.set("status", line)
end)
