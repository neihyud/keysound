# keysound

[![CI](https://github.com/neihyud/keysound/actions/workflows/ci.yml/badge.svg)](https://github.com/neihyud/keysound/actions/workflows/ci.yml)

Tiếng bàn phím cơ cho mọi app trên Linux (niri/Wayland, cả X11), chạy nền bằng systemd user service.
Có thêm bản Windows (chưa kiểm thử trên máy thật), xem [Windows](#windows).

- Đọc phím qua evdev (`/dev/input/event*`), cần user thuộc group `input`. Chỉ đọc, **không grab**,
  không ghi log phím nào. Chỉ dùng key code và trạng thái nhấn/nhả, không đọc ký tự.
- Phát tiếng qua PortAudio → PipeWire. Stream tự tạm dừng sau 5 giây không gõ (CPU lúc rảnh ≈ 0) và
  chạy lại trong khoảng 0,3 ms khi có phím.
- Âm thanh: 9 pack ghi âm switch thật của [Mechvibes](https://github.com/hainguyents13/mechvibes) (MIT,
  xem `src/keysound/packs/MECHVIBES-LICENSE.txt`) và pack cộng đồng "Velvet Moss" của Morg
  ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), xem
  `src/keysound/packs/velvet-moss/NOTICE.txt`). Case, foam, lube và cỡ phím chỉnh pitch/EQ/độ tắt
  tiếng trên bản ghi gốc. Êm khi đeo tai nghe lâu: `brownAbs`, `blackAbs`, `moss`.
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
keysound import pack.zip        # thêm pack Mechvibes, xem bên dưới
keysound try topre --case wood  # nghe thử, KHÔNG lưu (tôn trọng only_headphones; --force để bỏ qua)
keysound set switch mxBlue      # đổi switch, lưu và áp dụng ngay
keysound set foam full
keysound set volume 1.5         # 0..2; hoặc tương đối: +0.05 / -0.05
keysound cycle switch           # sang switch kế tiếp (--back: lùi)
keysound toggle                 # tắt/bật tiếng; còn có mute / unmute
keysound status                 # --json cho script
keysound watch                  # in trạng thái JSON mỗi khi đổi (cho thanh bar)
keysound keyboards              # bàn phím / chuột nào đang được nghe / bị bỏ qua
keysound set mouse on           # tiếng click chuột (mặc định tắt)
keysound set soften_fast off    # tắt tự dịu tiếng khi gõ nhanh (mặc định bật)
keysound stop
journalctl --user -u keysound -f
```

Config nằm ở `~/.config/keysound/config.toml`. Sửa tay xong thì chạy `keysound reload`. Trạng thái
mute được nhớ qua lần khởi động lại (`~/.local/state/keysound/state.json`). CLI nói chuyện với daemon
qua socket `$XDG_RUNTIME_DIR/keysound.sock`.

Nếu PipeWire khởi động lại hay stream âm thanh bị treo (không có callback quá 2,5 giây), daemon tự
mở lại stream, không cần restart service.

## Thêm pack Mechvibes

Pack cộng đồng trên [mechvibes.com](https://mechvibes.com) (file zip, hoặc thư mục đã giải nén) thêm
được bằng một lệnh, không cần sửa code hay cài lại:

```fish
keysound import ~/Downloads/holy-panda.zip              # tên switch lấy từ tên pack
keysound import ~/Downloads/holy-panda --name holyPanda # hoặc tự đặt tên
keysound list                                           # pack đã nhập có đuôi "(imported)"
keysound try holyPanda
keysound set switch holyPanda
keysound remove holyPanda                               # gỡ (phải chọn switch khác trước nếu đang dùng)
```

- Pack được lưu ở `~/.local/share/keysound/packs/<tên>/` (`$XDG_DATA_HOME`; Windows:
  `%LOCALAPPDATA%\keysound\packs`), chỉ gồm `config.json` và một file âm thanh. Daemon đang chạy
  dùng được ngay, không cần restart. Mức âm được chuẩn hóa như các pack có sẵn.
- Chỉ nhận pack Mechvibes bản 2 (`config_version` "2") kiểu `single` (một file âm thanh, mỗi phím
  một đoạn thời gian), âm thanh `.ogg`, `.wav`, `.flac` hoặc `.mp3`. Pack `multi` (mỗi phím một file),
  pack Mechvibes 1, file âm thanh không đọc được hay pack không có tiếng cho `KeyA` bị từ chối kèm lý do.
  Pack thiếu một số phím vẫn được nhận: phím thiếu phát tiếng của `KeyA`, và lệnh import liệt kê
  các phím đó.
- Zip được coi là không tin cậy: chỉ đọc `config.json` và đúng file âm thanh nó trỏ tới (tối đa
  1 MB và 32 MB sau giải nén), ghi dưới tên do keysound đặt, không giải nén hay chạy gì khác.
- Tên switch không được trùng switch có sẵn (không phân biệt hoa thường).
- **Giấy phép:** pack cộng đồng có giấy phép riêng của tác giả. Kiểm tra và tuân thủ giấy phép của
  pack bạn nhập là trách nhiệm của bạn.

## Bỏ qua một bàn phím

Bàn phím ảo (ví dụ `libvirtualhid Keyboard` của Sunshine khi bạn điều khiển máy từ xa) cũng là
thiết bị evdev, nên mặc định cũng kêu. Tắt theo tên thiết bị (glob):

```fish
keysound keyboards
keysound set ignore_keyboards 'libvirtualhid*'   # nhiều mẫu: phân tách bằng dấu phẩy
keysound set ignore_keyboards ''                 # bỏ hết
```

## Tiếng click chuột

`keysound set mouse on` (mặc định tắt) cho nút trái/phải/giữa phát một tiếng nhấn phím nhỏ của
switch hiện tại: chỉ khi nhấn (không kêu lúc nhả), nhỏ hơn tiếng phím, không đọc vị trí hay cuộn.
Chuột hiện trong `keysound keyboards`, tuân theo `ignore_keyboards`, mute và only_headphones như
bàn phím. Touchpad không được tính là chuột. Thiết bị vừa là bàn phím vừa có nút chuột chỉ kêu một
lần, và nút chuột của nó cũng chỉ kêu khi `mouse` bật.

Chọn tiếng click (áp dụng ngay, `keysound status` hiện cả ba):

```fish
keysound set mouse_sound Space    # phím nào của pack: KeyA (mặc định), Space, Enter, Backspace,
                                  # Tab, Escape, ShiftLeft, CapsLock
keysound set mouse_volume 0.4     # so với tiếng phím, 0..2 (mặc định 0.6); +0.05 / -0.05 cũng được
keysound set mouse_switch topre   # switch riêng cho chuột (giữ case/foam/lube của bàn phím)
keysound set mouse_switch ''      # lại theo switch của bàn phím (mặc định)
```

## Tự dịu tiếng khi gõ nhanh

`soften_fast` (mặc định bật) hạ nhẹ mỗi tiếng phím khi bạn gõ nhanh, để chuỗi phím dồn dập không
thành một khối ồn khi đeo tai nghe lâu. Nhịp gõ là số lần nhấn (cả click chuột nếu `mouse` bật) trong
khoảng 1 giây gần nhất: dưới khoảng 5 phím/giây không đổi gì, rồi giảm mượt tới tối đa 3,5 dB từ
khoảng 14 phím/giây (8 phím/giây ≈ −1,2 dB). Mức chỉ đổi một chút ở mỗi lần nhấn, không đổi giữa các
tiếng, và về lại bình thường sau khoảng 1 giây gõ chậm hay dừng. Không thêm độ trễ. Đây là việc riêng
của engine, khác limiter chống méo trong mixer. `keysound status` hiện trạng thái bật/tắt.

## Widget cho noctalia

`contrib/noctalia/keysound/` là plugin cho noctalia-shell (plugin API 26), gồm icon trên bar và một
panel cấu hình. Icon cho biết trạng thái: bàn phím (đang kêu), bàn phím gạch (muted), tai nghe gạch
(im vì đầu ra không phải tai nghe). Click trái: mở panel. Click phải: tắt/bật tiếng (hoặc khởi động
service nếu chưa chạy). Cuộn: chỉnh âm lượng.

Panel chỉnh được mọi thứ trong config: bật/tắt tiếng, switch (kèm nút nghe thử), case, foam, âm
lượng, lube, pitch/brightness/depth, chế độ chỉ phát qua tai nghe (kèm nút "coi đầu ra này là tai
nghe"), bật/tắt từng bàn phím, tiếng click chuột (khi bật: tiếng click, switch riêng, âm lượng
click), tự dịu tiếng khi gõ nhanh và thông báo. Mỗi thay đổi được ghi qua `keysound set`, nên lưu
vào config và áp dụng ngay. Mở panel bằng lệnh: `noctalia msg panel-toggle neihyud/keysound:panel`.
Danh sách switch được đọc lại mỗi lần mở panel, nên pack vừa `keysound import`/`remove` hiện ra ngay.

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

## Windows

Chưa được kiểm thử trên máy Windows thật: phần logic dùng chung (bảng scan code → tên phím, kênh
điều khiển, đường dẫn) có test chạy trên Linux, còn phần gọi Win32 được viết theo tài liệu Microsoft.
CI (GitHub Actions) chạy test trên cả Linux và Windows, nhưng máy CI không có bàn phím, chuột hay
thiết bị âm thanh thật: trên Windows nó kiểm các binding Win32, cài/gỡ hook, phím giả lập bằng
`SendInput`, vòng lặp daemon và kênh điều khiển TCP, với stream âm thanh giả.

- Bắt phím bằng low-level hook (`SetWindowsHookExW`, `WH_KEYBOARD_LL`, và `WH_MOUSE_LL` khi bật
  `mouse`) qua `ctypes`, không cần thư viện thêm, không cần quyền admin. Chỉ đọc scan code và cờ
  nhấn/nhả, không dịch ra ký tự, không chặn phím, không ghi log phím.
- CLI nói chuyện với daemon qua TCP `127.0.0.1` (cổng ngẫu nhiên, không mở ra mạng). Cổng và một
  token ngẫu nhiên nằm trong `%LOCALAPPDATA%\keysound\control.json`; lệnh thiếu token bị từ chối.
- Config: `%APPDATA%\keysound\config.toml`. Trạng thái mute: `%LOCALAPPDATA%\keysound\state.json`.

Cài (cần Python 3.14 và [uv](https://docs.astral.sh/uv/)):

```powershell
cd keysound
uv tool install --force .
keysound run          # chạy thử ở cửa sổ này; Ctrl+C hoặc `keysound stop` ở cửa sổ khác để dừng
```

Chạy nền khi đăng nhập: tạo shortcut trong thư mục Startup (`Win+R` → `shell:startup`) với lệnh
`"<uv tool dir>\keysound\Scripts\pythonw.exe" -m keysound run` (`uv tool dir` in ra thư mục đó).
`pythonw` không mở cửa sổ console; một số bản uv tạo `pythonw.exe` vẫn mở console, khi đó dùng
shortcut tới `keysound.exe run` (đường dẫn: `uv tool dir --bin`) và đặt "Run: Minimized". Task
Scheduler cũng được: task "At log on", chỉ "Run only when user is logged on" (hook cần phiên đăng
nhập của bạn). Không có console thì log ghi vào `%LOCALAPPDATA%\keysound\keysound.log`. Dừng:
`keysound stop`.

Hạn chế đã biết:

- `only_headphones`, `headphone_sinks`, `ignore_keyboards` không có trên Windows: `keysound set` từ
  chối bật chúng, `keysound status` ghi rõ là bị bỏ qua, `keysound outputs` báo không hỗ trợ. Tiếng
  luôn phát ra đầu ra mặc định.
- Low-level hook không phân biệt thiết bị: `keysound keyboards` chỉ hiện "all keyboards" / "all mice".
- Không có thông báo (notify-send là của Linux).
- Có thể không nghe được phím khi cửa sổ của một tiến trình chạy quyền admin đang được focus (UIPI),
  và không nghe trên màn hình khóa / hộp thoại UAC (secure desktop).
- Windows tự gỡ hook nếu callback chậm quá `LowLevelHooksTimeout` (tối đa 1 giây) mà không báo.
  Callback ở đây chỉ xếp sự kiện vào hàng đợi nên rất khó xảy ra; nếu tiếng phím tự dưng mất thì
  `keysound set mouse on` rồi `off` (hoặc khởi động lại daemon) để cài lại hook.
- Không có SIGHUP: sửa config bằng tay xong thì chạy `keysound reload`.

## Phát triển

```fish
uv run pytest -q
uvx ruff check src tests
pyright src tests
```

Test chỉ có nghĩa trên Linux (evdev, socket Unix, `pactl`) tự skip trên Windows; `tests/test_windows_native.py`
gọi Win32 thật nên chỉ chạy trên Windows.
