# keysound

Tiếng bàn phím cơ cho mọi app trên Linux (niri/Wayland, cả X11), chạy nền bằng systemd user service.

- Đọc phím qua evdev (`/dev/input/event*`), cần user thuộc group `input`. Chỉ đọc, **không grab**,
  không ghi log phím nào. Chỉ dùng key code và trạng thái nhấn/nhả, không đọc ký tự.
- Phát tiếng qua PortAudio → PipeWire. Stream tự tạm dừng sau 5 giây không gõ (CPU lúc rảnh ≈ 0) và
  chạy lại trong khoảng 0,3 ms khi có phím.
- Âm thanh: 7 pack ghi âm switch thật của [Mechvibes](https://github.com/hainguyents13/mechvibes) (MIT,
  xem `src/keysound/packs/MECHVIBES-LICENSE.txt`). Case, foam, lube và cỡ phím chỉnh pitch/EQ/độ tắt
  tiếng trên bản ghi gốc.
- Hạn chế: Linux không có "Secure Input" như macOS, nên ô mật khẩu vẫn kêu.

## Cài đặt

```fish
cd ~/Space/test/keysound
uv tool install --force .
install -Dm644 contrib/keysound.service ~/.config/systemd/user/keysound.service
systemctl --user daemon-reload
systemctl --user enable --now keysound.service
```

Gỡ cài đặt:

```fish
systemctl --user disable --now keysound.service
rm ~/.config/systemd/user/keysound.service
uv tool uninstall keysound
```

## Dùng

```fish
keysound list                   # các switch / case / foam có sẵn
keysound try topre --case wood  # nghe thử, KHÔNG lưu (tôn trọng only_headphones; --force để bỏ qua)
keysound set switch mxBlue      # đổi switch, lưu và áp dụng ngay
keysound set foam full
keysound set volume 0.4         # hoặc tương đối: +0.05 / -0.05
keysound cycle switch           # sang switch kế tiếp (--back: lùi)
keysound toggle                 # tắt/bật tiếng; còn có mute / unmute
keysound status                 # --json cho script
keysound watch                  # in trạng thái JSON mỗi khi đổi (cho thanh bar)
keysound keyboards              # bàn phím nào đang được nghe / bị bỏ qua
keysound stop
journalctl --user -u keysound -f
```

Config nằm ở `~/.config/keysound/config.toml`. Sửa tay xong thì chạy `keysound reload`. Trạng thái
mute được nhớ qua lần khởi động lại (`~/.local/state/keysound/state.json`). CLI nói chuyện với daemon
qua socket `$XDG_RUNTIME_DIR/keysound.sock`.

Nếu PipeWire khởi động lại hay stream âm thanh bị treo (không có callback quá 2,5 giây), daemon tự
mở lại stream, không cần restart service.

## Bỏ qua một bàn phím

Bàn phím ảo (ví dụ `libvirtualhid Keyboard` của Sunshine khi bạn điều khiển máy từ xa) cũng là
thiết bị evdev, nên mặc định cũng kêu. Tắt theo tên thiết bị (glob):

```fish
keysound keyboards
keysound set ignore_keyboards 'libvirtualhid*'   # nhiều mẫu: phân tách bằng dấu phẩy
keysound set ignore_keyboards ''                 # bỏ hết
```

## Widget cho noctalia

`contrib/noctalia/keysound/` là plugin cho noctalia-shell (plugin API 26), gồm icon trên bar và một
panel cấu hình. Icon cho biết trạng thái: bàn phím (đang kêu), bàn phím gạch (muted), tai nghe gạch
(im vì đầu ra không phải tai nghe). Click trái: mở panel. Click phải: tắt/bật tiếng (hoặc khởi động
service nếu chưa chạy). Cuộn: chỉnh âm lượng.

Panel chỉnh được mọi thứ trong config: bật/tắt tiếng, switch (kèm nút nghe thử), case, foam, âm
lượng, lube, pitch/brightness/depth, chế độ chỉ phát qua tai nghe (kèm nút "coi đầu ra này là tai
nghe"), bật/tắt từng bàn phím và thông báo. Mỗi thay đổi được ghi qua `keysound set`, nên lưu vào
config và áp dụng ngay. Mở panel bằng lệnh: `noctalia msg panel-toggle neihyud/keysound:panel`.

```fish
cp -r contrib/noctalia/keysound ~/.local/share/noctalia/plugins/
```

Sau đó bật plugin trong cài đặt noctalia, rồi thêm widget `keysound` (loại `neihyud/keysound:status`)
vào bar.

## Chỉ phát khi đeo tai nghe

```fish
keysound set only_headphones on
keysound outputs        # từng sink được xem là tai nghe hay loa, và vì sao
```

Daemon kiểm tra đầu ra **mặc định** của PipeWire. Nó tính là tai nghe khi:

- port đang dùng có kiểu `Headphones`/`Headset` và không ở trạng thái `not available` (jack 3.5 mm,
  rút jack là thành loa), hoặc
- `device.form_factor` là `headphone`/`headset`/`handset`/`hands-free` (Bluetooth, USB headset), hoặc
- tên sink nằm trong `headphone_sinks`.

Mọi trường hợp khác, kể cả khi không hỏi được PipeWire, đều tính là loa, tức là im lặng. Daemon
theo dõi `pactl subscribe` nên đổi trạng thái ngay khi bạn cắm/rút tai nghe, kết nối Bluetooth hay
đổi đầu ra mặc định, và hiện thông báo khi trạng thái đổi.

Sink ảo không mang thông tin thiết bị (ví dụ `sink-sunshine-stereo` khi stream qua Sunshine). Nếu
tiếng từ sink đó đi vào tai nghe của bạn, hãy khai báo nó:

```fish
keysound set headphone_sinks sink-sunshine-stereo   # nhiều sink: phân tách bằng dấu phẩy
```

## Phím tắt trong niri

Thêm vào khối `binds` (ví dụ `~/.config/niri/cfg/keybinds.kdl`):

```kdl
Mod+Shift+K hotkey-overlay-title="Keysound: mute/unmute" { spawn "keysound" "toggle"; }
```

## Phát triển

```fish
uv run pytest -q
uvx ruff check src tests
pyright src tests
```
