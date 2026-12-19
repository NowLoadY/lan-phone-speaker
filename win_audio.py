"""
Windows WASAPI Loopback audio capture & default output device helpers (pure ctypes).

Requires no third-party C extensions — works on Python 3.9 through 3.14+ on Windows.
Captures whatever default playback endpoint Windows is currently outputting to,
automatically converting to 48 kHz / 2-ch / s16le PCM and following default device switches.
"""

from __future__ import annotations

import array
import ctypes
from ctypes import POINTER, Structure, byref, c_byte, c_int32, c_int64, c_uint16, c_uint32, c_uint64, c_void_p, c_wchar_p
import socket
import sys
import threading
import time
from typing import Callable, Optional

# ---------------------------------------------------------------------------
# Win32 / COM constants
# ---------------------------------------------------------------------------
COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 0x17
STGM_READ = 0

E_RENDER = 0
E_CONSOLE = 0

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2

AUDCLNT_E_DEVICE_INVALIDATED = 0x88890004
AUDCLNT_E_SERVICE_NOT_RUNNING = 0x88890010

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

VT_LPWSTR = 31


# ---------------------------------------------------------------------------
# COM structures
# ---------------------------------------------------------------------------
class GUID(Structure):
    _fields_ = [
        ("Data1", c_uint32),
        ("Data2", c_uint16),
        ("Data3", c_uint16),
        ("Data4", c_byte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "GUID":
        s = s.strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (c_byte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)


class PROPERTYKEY(Structure):
    _fields_ = [
        ("fmtid", GUID),
        ("pid", c_uint32),
    ]


class PROPVARIANT(Structure):
    _fields_ = [
        ("vt", c_uint16),
        ("wReserved1", c_uint16),
        ("wReserved2", c_uint16),
        ("wReserved3", c_uint16),
        ("pwszVal", c_void_p),
        ("_pad", c_void_p),
    ]


class WAVEFORMATEX(Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", c_uint16),
        ("nChannels", c_uint16),
        ("nSamplesPerSec", c_uint32),
        ("nAvgBytesPerSec", c_uint32),
        ("nBlockAlign", c_uint16),
        ("wBitsPerSample", c_uint16),
        ("cbSize", c_uint16),
    ]


class WAVEFORMATEXTENSIBLE(Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", c_uint16),
        ("dwChannelMask", c_uint32),
        ("SubFormat", GUID),
    ]


CLSID_MMDeviceEnumerator = GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioClient = GUID.from_str("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAudioCaptureClient = GUID.from_str("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_str("{00000003-0000-0010-8000-00AA00389B71}")
KSDATAFORMAT_SUBTYPE_PCM = GUID.from_str("{00000001-0000-0010-8000-00AA00389B71}")
PKEY_Device_FriendlyName = PROPERTYKEY(
    GUID.from_str("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"),
    14,
)

ole32 = ctypes.OleDLL("ole32")
ole32.CoInitializeEx.argtypes = [c_void_p, c_uint32]
ole32.CoInitializeEx.restype = c_int32
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, c_uint32, POINTER(GUID), POINTER(c_void_p)]
ole32.CoCreateInstance.restype = c_int32
ole32.CoTaskMemFree.argtypes = [c_void_p]
ole32.CoTaskMemFree.restype = None
ole32.PropVariantClear.argtypes = [POINTER(PROPVARIANT)]
ole32.PropVariantClear.restype = c_int32


def _vtable_call(obj_ptr: c_void_p, index: int, restype, *argtypes):
    vtable = ctypes.cast(obj_ptr, POINTER(POINTER(c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    fn = fn_type(vtable[index])
    return lambda *args: fn(obj_ptr, *args)


def _release(obj_ptr: Optional[c_void_p]) -> None:
    if obj_ptr and obj_ptr.value:
        try:
            _vtable_call(obj_ptr, 2, c_uint32)()
        except Exception:
            pass


def _hr_ok(hr: int) -> bool:
    return hr >= 0


def _hr_u32(hr: int) -> int:
    return hr & 0xFFFFFFFF


def _guid_eq(a: GUID, b: GUID) -> bool:
    return bytes(a) == bytes(b)


def _create_enumerator() -> c_void_p:
    enum_ptr = c_void_p()
    hr = ole32.CoCreateInstance(
        byref(CLSID_MMDeviceEnumerator),
        None,
        CLSCTX_ALL,
        byref(IID_IMMDeviceEnumerator),
        byref(enum_ptr),
    )
    if not _hr_ok(hr) or not enum_ptr.value:
        raise OSError(f"CoCreateInstance(MMDeviceEnumerator) failed: 0x{_hr_u32(hr):08X}")
    return enum_ptr


def _get_default_endpoint(enum_ptr: c_void_p) -> c_void_p:
    dev_ptr = c_void_p()
    hr = _vtable_call(
        enum_ptr, 4, c_int32, c_uint32, c_uint32, POINTER(c_void_p)
    )(E_RENDER, E_CONSOLE, byref(dev_ptr))
    if not _hr_ok(hr) or not dev_ptr.value:
        raise OSError(f"GetDefaultAudioEndpoint failed: 0x{_hr_u32(hr):08X}")
    return dev_ptr


def _get_device_id(dev_ptr: c_void_p) -> str:
    id_ptr = c_void_p()
    hr = _vtable_call(dev_ptr, 5, c_int32, POINTER(c_void_p))(byref(id_ptr))
    if not _hr_ok(hr) or not id_ptr.value:
        return ""
    try:
        return ctypes.wstring_at(id_ptr.value)
    finally:
        ole32.CoTaskMemFree(id_ptr)


def _get_device_friendly_name(dev_ptr: c_void_p) -> str:
    store_ptr = c_void_p()
    hr = _vtable_call(dev_ptr, 4, c_int32, c_uint32, POINTER(c_void_p))(STGM_READ, byref(store_ptr))
    if not _hr_ok(hr) or not store_ptr.value:
        return ""
    pv = PROPVARIANT()
    try:
        hr = _vtable_call(
            store_ptr, 5, c_int32, POINTER(PROPERTYKEY), POINTER(PROPVARIANT)
        )(byref(PKEY_Device_FriendlyName), byref(pv))
        if _hr_ok(hr) and pv.vt == VT_LPWSTR and pv.pwszVal:
            return ctypes.wstring_at(pv.pwszVal)
        return ""
    finally:
        try:
            ole32.PropVariantClear(byref(pv))
        except Exception:
            pass
        _release(store_ptr)


def get_default_output_info() -> tuple[Optional[str], str]:
    """Return (device_id, friendly_name) of the current Windows default audio render endpoint."""
    com_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    should_uninit = com_init in (0, 1)  # S_OK or S_FALSE
    enum_ptr = None
    dev_ptr = None
    try:
        enum_ptr = _create_enumerator()
        dev_ptr = _get_default_endpoint(enum_ptr)
        dev_id = _get_device_id(dev_ptr)
        name = _get_device_friendly_name(dev_ptr)
        return dev_id or None, name or "未知输出设备"
    except Exception:
        return None, "未知输出设备"
    finally:
        _release(dev_ptr)
        _release(enum_ptr)
        if should_uninit:
            ole32.CoUninitialize()


# ---------------------------------------------------------------------------
# Fallback software converter (used only if AUTOCONVERTPCM is rejected)
# ---------------------------------------------------------------------------
def _convert_to_s16le_stereo(
    raw: bytes,
    src_rate: int,
    src_channels: int,
    src_bits: int,
    is_float: bool,
    dst_rate: int,
) -> bytes:
    """Convert raw PCM frames to 2-channel s16le at dst_rate."""
    if not raw or src_channels <= 0:
        return b""

    if is_float and src_bits == 32:
        floats = array.array("f")
        floats.frombytes(raw)
        n_frames = len(floats) // src_channels
        if n_frames == 0:
            return b""
        # Downmix / upmix to stereo float
        if src_channels == 2:
            stereo = floats
        elif src_channels == 1:
            stereo = array.array("f", [0.0]) * (n_frames * 2)
            for i in range(n_frames):
                v = floats[i]
                stereo[i * 2] = v
                stereo[i * 2 + 1] = v
        else:
            stereo = array.array("f", [0.0]) * (n_frames * 2)
            for i in range(n_frames):
                base = i * src_channels
                stereo[i * 2] = floats[base]
                stereo[i * 2 + 1] = floats[base + 1]

        if src_rate != dst_rate and n_frames > 1:
            out_frames = max(1, int(round(n_frames * dst_rate / src_rate)))
            ratio = (n_frames - 1) / max(1, out_frames - 1) if out_frames > 1 else 0.0
            out = array.array("h", [0]) * (out_frames * 2)
            for i in range(out_frames):
                pos = i * ratio
                i0 = int(pos)
                i1 = min(i0 + 1, n_frames - 1)
                frac = pos - i0
                l = stereo[i0 * 2] + (stereo[i1 * 2] - stereo[i0 * 2]) * frac
                r = stereo[i0 * 2 + 1] + (stereo[i1 * 2 + 1] - stereo[i0 * 2 + 1]) * frac
                out[i * 2] = max(-32768, min(32767, int(l * 32767.0)))
                out[i * 2 + 1] = max(-32768, min(32767, int(r * 32767.0)))
            return out.tobytes()

        out = array.array("h", [0]) * (n_frames * 2)
        for i in range(n_frames * 2):
            v = stereo[i]
            if v >= 1.0:
                out[i] = 32767
            elif v <= -1.0:
                out[i] = -32768
            else:
                out[i] = int(v * 32767.0)
        return out.tobytes()

    if not is_float and src_bits == 16:
        if src_channels == 2 and src_rate == dst_rate:
            return raw
        samples = array.array("h")
        samples.frombytes(raw)
        n_frames = len(samples) // src_channels
        if n_frames == 0:
            return b""
        out_frames = max(1, int(round(n_frames * dst_rate / src_rate))) if src_rate != dst_rate else n_frames
        ratio = (n_frames - 1) / max(1, out_frames - 1) if out_frames > 1 else 0.0
        out = array.array("h", [0]) * (out_frames * 2)
        for i in range(out_frames):
            idx = min(n_frames - 1, int(i * ratio)) if src_rate != dst_rate else i
            base = idx * src_channels
            out[i * 2] = samples[base]
            out[i * 2 + 1] = samples[base + (1 if src_channels > 1 else 0)]
        return out.tobytes()

    return b""


# ---------------------------------------------------------------------------
# WASAPI Loopback Capture Thread
# ---------------------------------------------------------------------------
class WasapiLoopbackCapture:
    """
    Captures system playback audio via WASAPI Loopback on a dedicated MTA COM thread,
    delivering fixed-size s16le stereo PCM chunks via `on_chunk(bytes)`.
    Automatically follows Windows default playback device changes.
    """

    def __init__(
        self,
        sample_rate: int = 48000,
        channels: int = 2,
        chunk_frames: int = 480,
        on_chunk: Optional[Callable[[bytes], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.chunk_frames = chunk_frames
        self.chunk_bytes = chunk_frames * channels * 2
        self.on_chunk = on_chunk
        self.on_error = on_error

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.active_device_id: Optional[str] = None
        self.active_device_name: str = "未知输出设备"

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="wasapi-loopback",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None

    def _build_target_wfx(self) -> WAVEFORMATEX:
        block_align = self.channels * 2
        return WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=self.channels,
            nSamplesPerSec=self.sample_rate,
            nAvgBytesPerSec=self.sample_rate * block_align,
            nBlockAlign=block_align,
            wBitsPerSample=16,
            cbSize=0,
        )

    def _open_capture(self, enum_ptr: c_void_p):
        dev_ptr = _get_default_endpoint(enum_ptr)
        dev_id = _get_device_id(dev_ptr)
        dev_name = _get_device_friendly_name(dev_ptr)

        audio_client = c_void_p()
        hr = _vtable_call(
            dev_ptr, 3, c_int32, POINTER(GUID), c_uint32, c_void_p, POINTER(c_void_p)
        )(byref(IID_IAudioClient), CLSCTX_ALL, None, byref(audio_client))
        if not _hr_ok(hr) or not audio_client.value:
            _release(dev_ptr)
            raise OSError(f"IMMDevice.Activate(IAudioClient) failed: 0x{_hr_u32(hr):08X}")

        # Prefer WASAPI built-in resampler/converter directly to 48kHz s16le stereo
        target_wfx = self._build_target_wfx()
        buffer_duration = 300_000  # 30 ms in 100-ns units for low latency
        flags_auto = (
            AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        )
        hr = _vtable_call(
            audio_client, 3, c_int32,
            c_uint32, c_uint32, c_int64, c_int64, POINTER(WAVEFORMATEX), c_void_p,
        )(AUDCLNT_SHAREMODE_SHARED, flags_auto, buffer_duration, 0, byref(target_wfx), None)

        direct_s16 = True
        src_rate = self.sample_rate
        src_channels = self.channels
        src_bits = 16
        src_block_align = target_wfx.nBlockAlign
        src_is_float = False

        if not _hr_ok(hr):
            # Fallback to device native mix format + software conversion
            direct_s16 = False
            mix_ptr = c_void_p()
            hr_mix = _vtable_call(audio_client, 8, c_int32, POINTER(c_void_p))(byref(mix_ptr))
            if not _hr_ok(hr_mix) or not mix_ptr.value:
                _release(audio_client)
                _release(dev_ptr)
                raise OSError(f"IAudioClient.GetMixFormat failed: 0x{_hr_u32(hr_mix):08X}")
            try:
                wfx = ctypes.cast(mix_ptr, POINTER(WAVEFORMATEX)).contents
                src_rate = wfx.nSamplesPerSec
                src_channels = wfx.nChannels
                src_bits = wfx.wBitsPerSample
                src_block_align = wfx.nBlockAlign
                if wfx.wFormatTag == WAVE_FORMAT_IEEE_FLOAT:
                    src_is_float = True
                elif wfx.wFormatTag == WAVE_FORMAT_EXTENSIBLE:
                    wfx_ext = ctypes.cast(mix_ptr, POINTER(WAVEFORMATEXTENSIBLE)).contents
                    src_is_float = _guid_eq(wfx_ext.SubFormat, KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)
                else:
                    src_is_float = False

                hr_init = _vtable_call(
                    audio_client, 3, c_int32,
                    c_uint32, c_uint32, c_int64, c_int64, c_void_p, c_void_p,
                )(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK, buffer_duration, 0, mix_ptr, None)
                if not _hr_ok(hr_init):
                    _release(audio_client)
                    _release(dev_ptr)
                    raise OSError(f"IAudioClient.Initialize(fallback) failed: 0x{_hr_u32(hr_init):08X}")
            finally:
                ole32.CoTaskMemFree(mix_ptr)

        capture_client = c_void_p()
        hr = _vtable_call(
            audio_client, 14, c_int32, POINTER(GUID), POINTER(c_void_p)
        )(byref(IID_IAudioCaptureClient), byref(capture_client))
        if not _hr_ok(hr) or not capture_client.value:
            _release(audio_client)
            _release(dev_ptr)
            raise OSError(f"IAudioClient.GetService(IAudioCaptureClient) failed: 0x{_hr_u32(hr):08X}")

        hr = _vtable_call(audio_client, 10, c_int32)()  # Start()
        if not _hr_ok(hr):
            _release(capture_client)
            _release(audio_client)
            _release(dev_ptr)
            raise OSError(f"IAudioClient.Start failed: 0x{_hr_u32(hr):08X}")

        self.active_device_id = dev_id
        self.active_device_name = dev_name or "未知输出设备"
        return (
            dev_ptr,
            audio_client,
            capture_client,
            dev_id,
            direct_s16,
            src_rate,
            src_channels,
            src_bits,
            src_block_align,
            src_is_float,
        )

    def _run_loop(self) -> None:
        com_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        should_uninit = com_init in (0, 1)
        winmm = None
        try:
            winmm = ctypes.WinDLL("winmm")
            winmm.timeBeginPeriod(1)
        except Exception:
            winmm = None
        enum_ptr = None
        try:
            enum_ptr = _create_enumerator()
            while not self._stop_event.is_set():
                dev_ptr = audio_client = capture_client = None
                try:
                    (
                        dev_ptr,
                        audio_client,
                        capture_client,
                        opened_dev_id,
                        direct_s16,
                        src_rate,
                        src_channels,
                        src_bits,
                        src_block_align,
                        src_is_float,
                    ) = self._open_capture(enum_ptr)

                    get_next_packet = _vtable_call(capture_client, 5, c_int32, POINTER(c_uint32))
                    get_buffer = _vtable_call(
                        capture_client, 3, c_int32,
                        POINTER(c_void_p), POINTER(c_uint32), POINTER(c_uint32),
                        POINTER(c_uint64), POINTER(c_uint64),
                    )
                    release_buffer = _vtable_call(capture_client, 4, c_int32, c_uint32)

                    pcm_buf = bytearray()
                    silence_chunk = b"\x00" * self.chunk_bytes
                    chunk_interval = self.chunk_frames / self.sample_rate
                    last_emit = time.monotonic()
                    last_real_packet = last_emit
                    last_dev_check = last_emit

                    while not self._stop_event.is_set():
                        # Periodically verify whether Windows default playback device changed
                        now = time.monotonic()
                        if now - last_dev_check >= 1.5:
                            last_dev_check = now
                            cur_dev = None
                            try:
                                cur_dev = _get_default_endpoint(enum_ptr)
                                cur_id = _get_device_id(cur_dev)
                                if cur_id and cur_id != opened_dev_id:
                                    break  # Reopen on the new default device
                            except Exception:
                                pass
                            finally:
                                _release(cur_dev)

                        packet_frames = c_uint32(0)
                        hr = get_next_packet(byref(packet_frames))
                        if not _hr_ok(hr):
                            code = _hr_u32(hr)
                            if code in (AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_E_SERVICE_NOT_RUNNING):
                                break
                            time.sleep(0.005)
                            continue

                        if packet_frames.value == 0:
                            # Only emit paced silence when Windows audio engine is genuinely idle
                            # (no real packets for >=50ms), avoiding extra chunks during active playback.
                            if now - last_real_packet >= 0.05:
                                if pcm_buf:
                                    pcm_buf.clear()
                                if now - last_emit >= chunk_interval:
                                    last_emit = now
                                    if self.on_chunk is not None:
                                        self.on_chunk(silence_chunk)
                                else:
                                    time.sleep(0.002)
                            else:
                                time.sleep(0.002)
                            continue

                        last_real_packet = now

                        while packet_frames.value > 0 and not self._stop_event.is_set():
                            data_ptr = c_void_p()
                            num_frames = c_uint32(0)
                            flags = c_uint32(0)
                            dev_pos = c_uint64(0)
                            qpc_pos = c_uint64(0)

                            hr = get_buffer(
                                byref(data_ptr),
                                byref(num_frames),
                                byref(flags),
                                byref(dev_pos),
                                byref(qpc_pos),
                            )
                            if not _hr_ok(hr):
                                code = _hr_u32(hr)
                                if code in (AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_E_SERVICE_NOT_RUNNING):
                                    packet_frames.value = 0
                                    opened_dev_id = ""  # force outer break
                                break

                            n = num_frames.value
                            try:
                                if n > 0:
                                    if flags.value & AUDCLNT_BUFFERFLAGS_SILENT:
                                        if direct_s16:
                                            pcm_buf.extend(b"\x00" * (n * self.channels * 2))
                                        else:
                                            out_n = max(1, int(round(n * self.sample_rate / src_rate)))
                                            pcm_buf.extend(b"\x00" * (out_n * self.channels * 2))
                                    elif data_ptr.value:
                                        raw = ctypes.string_at(data_ptr.value, n * src_block_align)
                                        if direct_s16:
                                            pcm_buf.extend(raw)
                                        else:
                                            pcm_buf.extend(
                                                _convert_to_s16le_stereo(
                                                    raw,
                                                    src_rate,
                                                    src_channels,
                                                    src_bits,
                                                    src_is_float,
                                                    self.sample_rate,
                                                )
                                            )
                            finally:
                                release_buffer(n)

                            while len(pcm_buf) >= self.chunk_bytes:
                                chunk = bytes(pcm_buf[: self.chunk_bytes])
                                del pcm_buf[: self.chunk_bytes]
                                last_emit = time.monotonic()
                                if self.on_chunk is not None:
                                    self.on_chunk(chunk)

                            hr = get_next_packet(byref(packet_frames))
                            if not _hr_ok(hr):
                                break

                        if not opened_dev_id:
                            break
                except Exception as exc:
                    if self.on_error is not None and not self._stop_event.is_set():
                        self.on_error(str(exc))
                    self._stop_event.wait(1.0)
                finally:
                    if audio_client and audio_client.value:
                        try:
                            _vtable_call(audio_client, 11, c_int32)()  # Stop()
                        except Exception:
                            pass
                    _release(capture_client)
                    _release(audio_client)
                    _release(dev_ptr)
        finally:
            _release(enum_ptr)
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass
            if should_uninit:
                ole32.CoUninitialize()


# ---------------------------------------------------------------------------
# Windows Console & Network Adapter Helpers
# ---------------------------------------------------------------------------
def enable_ansi_console() -> None:
    """Enable UTF-8 stdout and ANSI escape processing on Windows consoles."""
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        kernel32 = ctypes.windll.kernel32
        STD_OUTPUT_HANDLE = -11
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if handle and handle != -1:
            mode = c_uint32(0)
            if kernel32.GetConsoleMode(handle, byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
    except Exception:
        pass


class _SOCKADDR_IN(Structure):
    _fields_ = [
        ("sin_family", c_uint16),
        ("sin_port", c_uint16),
        ("sin_addr", ctypes.c_ubyte * 4),
        ("sin_zero", c_byte * 8),
    ]


class _SOCKET_ADDRESS(Structure):
    _fields_ = [
        ("lpSockaddr", c_void_p),
        ("iSockaddrLength", c_int32),
    ]


class _IP_ADAPTER_UNICAST_ADDRESS(Structure):
    pass


_IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
    ("Length", c_uint32),
    ("Flags", c_uint32),
    ("Next", POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
    ("Address", _SOCKET_ADDRESS),
]


class _IP_ADAPTER_ADDRESSES_PREFIX(Structure):
    pass


_IP_ADAPTER_ADDRESSES_PREFIX._fields_ = [
    ("Length", c_uint32),
    ("IfIndex", c_uint32),
    ("Next", POINTER(_IP_ADAPTER_ADDRESSES_PREFIX)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
    ("FirstAnycastAddress", c_void_p),
    ("FirstMulticastAddress", c_void_p),
    ("FirstDnsServerAddress", c_void_p),
    ("DnsSuffix", c_wchar_p),
    ("Description", c_wchar_p),
    ("FriendlyName", c_wchar_p),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", c_uint32),
    ("Flags", c_uint32),
    ("Mtu", c_uint32),
    ("IfType", c_uint32),
    ("OperStatus", c_uint32),
]


def get_windows_lan_ips() -> list[tuple[str, str]]:
    """Return active non-loopback IPv4 (friendly_name, ip) pairs via GetAdaptersAddresses."""
    AF_INET = 2
    GAA_FLAG_SKIP_ANYCAST = 0x0002
    GAA_FLAG_SKIP_MULTICAST = 0x0004
    GAA_FLAG_SKIP_DNS_SERVER = 0x0008
    IF_OPER_STATUS_UP = 1
    IF_TYPE_SOFTWARE_LOOPBACK = 24
    ERROR_BUFFER_OVERFLOW = 111

    skip_if_keywords = (
        "loopback", "vethernet", "wsl", "docker", "vmware", "virtualbox",
        "vbox", "mihomo", "clash", "sing-box", "nordlynx", "openvpn", "wintun",
    )

    iphlpapi = ctypes.WinDLL("iphlpapi")
    iphlpapi.GetAdaptersAddresses.argtypes = [
        c_uint32, c_uint32, c_void_p, c_void_p, POINTER(c_uint32),
    ]
    iphlpapi.GetAdaptersAddresses.restype = c_uint32

    flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER
    buf_len = c_uint32(16384)
    buf = ctypes.create_string_buffer(buf_len.value)
    ret = iphlpapi.GetAdaptersAddresses(AF_INET, flags, None, buf, byref(buf_len))
    if ret == ERROR_BUFFER_OVERFLOW:
        buf = ctypes.create_string_buffer(buf_len.value)
        ret = iphlpapi.GetAdaptersAddresses(AF_INET, flags, None, buf, byref(buf_len))
    if ret != 0:
        return []

    ips: list[tuple[str, str]] = []
    seen: set[str] = set()
    ptr = ctypes.cast(buf, POINTER(_IP_ADAPTER_ADDRESSES_PREFIX))
    while ptr:
        adapter = ptr.contents
        if adapter.OperStatus == IF_OPER_STATUS_UP and adapter.IfType != IF_TYPE_SOFTWARE_LOOPBACK:
            name = adapter.FriendlyName or adapter.Description or "Adapter"
            desc_lower = f"{name} {adapter.Description or ''}".lower()
            is_virtual = any(k in desc_lower for k in skip_if_keywords)
            u_ptr = adapter.FirstUnicastAddress
            while u_ptr:
                sa_ptr = u_ptr.contents.Address.lpSockaddr
                if sa_ptr:
                    sa = ctypes.cast(sa_ptr, POINTER(_SOCKADDR_IN)).contents
                    if sa.sin_family == AF_INET:
                        ip = socket.inet_ntoa(bytes(sa.sin_addr))
                        if (
                            ip not in seen
                            and not ip.startswith(("127.", "169.254.", "28.0.0.", "198.18."))
                            and not is_virtual
                        ):
                            seen.add(ip)
                            ips.append((name, ip))
                u_ptr = u_ptr.contents.Next
        ptr = adapter.Next
    return ips

