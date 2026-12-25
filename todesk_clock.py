"""ToDesk / Windows WASAPI timing example. Python 3.10+, no extra packages.

No arguments: discover the device only. --compare or --hold requires a second
confirmation at an interactive console. Never dereference the audio pointer.
"""
import argparse
import ctypes as C
from contextlib import ExitStack, contextmanager
import re
import sys
import time
import uuid

if sys.platform != "win32":
    raise SystemExit("此示例只适用于 Windows。")

import winreg

PTR, U32, U64 = C.c_void_p, C.c_uint32, C.c_uint64
ref = C.byref
ole = C.OleDLL("ole32")
CAPTURE = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
PROPERTIES = ("{a45c254e-df1c-4efd-8020-67d146a850e0},14",
              "{b3f8fa53-0004-438e-9003-51a46e139bfc},6")


def find_input():
    """Read active capture endpoints. Never open the system default as fallback."""
    found = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CAPTURE) as root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            name = winreg.EnumKey(root, index)
            if not re.fullmatch(r"\{[a-fA-F0-9-]{36}\}", name):
                continue
            with winreg.OpenKey(root, name) as key:
                if winreg.QueryValueEx(key, "DeviceState")[0] != 1:
                    continue
                with winreg.OpenKey(key, "Properties") as props:
                    for field in PROPERTIES:
                        try:
                            value = winreg.QueryValueEx(props, field)[0]
                        except FileNotFoundError:
                            continue
                        if "todesk virtual audio" in str(value).casefold():
                            found.append("{0.0.1.00000000}." + name)
                            break
    if len(found) != 1:
        raise RuntimeError("需要恰好一个可用的 ToDesk Virtual Audio 输入，请检查麦克风映射。")
    return found[0]


def guid(text):
    return (C.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def invoke(obj, slot, types=(), *args):
    """Call an interface method by its Windows SDK vtable slot."""
    vtable = C.cast(obj, C.POINTER(C.POINTER(PTR)))[0]
    fn = C.WINFUNCTYPE(C.c_long, PTR, *types)(vtable[slot])
    result = fn(obj, *args)
    if result < 0:
        raise RuntimeError(f"WASAPI 0x{result & 0xffffffff:08X} (slot {slot})")


def owned(stack):
    result = PTR()
    stack.callback(lambda: invoke(result, 2) if result else None)  # IUnknown::Release
    return result


@contextmanager
def endpoint(device_id):
    with ExitStack() as stack:
        ole.CoInitializeEx(None, 2)
        stack.callback(ole.CoUninitialize)
        enum, device = owned(stack), owned(stack)
        ole.CoCreateInstance(guid("BCDE0395-E52F-467C-8E3D-C4579291692E"), None, 1,
                             guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), ref(enum))
        invoke(enum, 5, (C.c_wchar_p, PTR), device_id, ref(device))  # GetDevice
        yield device


@contextmanager
def shared(device):
    with ExitStack() as stack:
        client = owned(stack)
        invoke(device, 3, (PTR, U32, PTR, PTR),
               guid("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2"), 1, None, ref(client))
        fmt = PTR()
        invoke(client, 8, (PTR,), ref(fmt))  # GetMixFormat
        stack.callback(ole.CoTaskMemFree, fmt)
        rate = U32.from_address(fmt.value + 4).value  # WAVEFORMATEX.nSamplesPerSec
        if not 8000 <= rate <= 384000:
            raise RuntimeError("无法确认设备采样率。")
        invoke(client, 3, (U32, U32, C.c_int64, C.c_int64, PTR, PTR),
               0, 0, 1000000, 0, fmt, None)  # shared mode, 100 ms buffer
        capture = owned(stack)
        invoke(client, 14, (PTR, PTR),
               guid("C8ADBD64-E71E-48A0-A4DE-185C395CD317"), ref(capture))
        invoke(client, 10)  # Start
        stack.callback(invoke, client, 11)  # Stop
        yield capture, rate


class Timing:
    def __init__(self):
        self.previous = None
        self.count = self.errors = self.large = 0
        self.worst = 0.0
        self.last = time.monotonic()

    def add(self, stamp, flags, frames, rate):
        if self.previous is not None:
            before, duration = self.previous
            extra = (stamp - before) / 10000 - duration
            if abs(extra) > abs(self.worst):
                self.worst = extra
            self.large += abs(extra) > 20  # reporting threshold, not a driver limit
        self.previous = (stamp, 1000 * frames / rate)
        self.count += 1
        self.errors += bool(flags & 4)  # AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR
        self.last = time.monotonic()

    def summary(self, label):
        if self.count < 2:
            raise RuntimeError("有效包不足，无法对比时间戳。")
        print(f"{label} | {self.count} 包 | 最大偏差 {self.worst:+.3f} ms | "
              f"偏差绝对值超过 20 ms 共 {self.large} 次 | 时间错误标志 {self.errors} 次")


def drain(stream, stats):
    capture, rate = stream
    for _ in range(32):
        unused, frames, flags, stamp = PTR(), U32(), U32(), U64()
        # GetBuffer returns a pointer. Never copy, inspect or play its contents.
        invoke(capture, 3, (PTR, PTR, PTR, PTR, PTR),
               ref(unused), ref(frames), ref(flags), None, ref(stamp))
        if not frames.value:
            break
        invoke(capture, 4, (U32,), frames)  # ReleaseBuffer immediately
        stats.add(stamp.value, flags.value, frames.value, rate)


def monitor(seconds, *pairs):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for stream, stats in pairs:
            drain(stream, stats)
            if time.monotonic() - stats.last > 1.5:
                raise RuntimeError("音频流未推进，已停止。")
        time.sleep(0.008)


def run():
    parser = argparse.ArgumentParser(description="ToDesk 虚拟输入计时检查")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="比较首次打开和共享打开，约 5 秒")
    mode.add_argument("--hold", action="store_true", help="保持共享输入流，最多 10 分钟")
    args = parser.parse_args()
    selected = find_input()
    print("已找到唯一的 ToDesk Virtual Audio 输入。")
    if not (args.hold or args.compare):
        print("没有启用麦克风。查看参数请用 --help。")
        return
    if not sys.stdin.isatty():
        raise RuntimeError("需要交互式终端。")
    duration = "最多 10 分钟" if args.hold else "约 5 秒"
    print(f"将启用这个虚拟麦克风{duration}。Windows 会显示占用提示。")
    print("只检查计时信息，不复制声音样本。随时按 Ctrl+C 停止，离开前请手动停止。")
    if input("确认请键入 START 并回车，直接回车取消 > ").strip() != "START":
        print("已取消。")
        return
    if selected != find_input():
        raise RuntimeError("输入设备已变化，请重新检查。")
    with endpoint(selected) as device, shared(device) as first:
        a = Timing()
        monitor(2, (first, a))
        a.summary("首次打开")
        if args.compare:
            with shared(device) as second:
                b = Timing()
                monitor(3, (first, a), (second, b))
                b.summary("保持第一条流时再打开")
        else:
            print("保持中，可回原应用听写。保持此终端开启，按 Ctrl+C 提前停止。")
            monitor(598, (first, a))
            a.summary("整段")
    print("共享连接已释放。")


if __name__ == "__main__":
    try:
        run()
    except (KeyboardInterrupt, EOFError):
        print("\n已停止。")
    except (OSError, RuntimeError) as exc:
        print("未能完成。", exc, file=sys.stderr)
        sys.exit(1)
