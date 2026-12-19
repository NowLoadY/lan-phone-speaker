#!/usr/bin/env python3
"""
LAN Phone Speaker — Live System Audio Tap -> WebRTC (UDP + Opus) / WebSocket PCM -> Phone Browser.

Backends:
  - Linux: PipeWire (pw-record / wpctl)
  - Windows: WASAPI Loopback (pure ctypes, zero extra binary dependencies)

Default mode (follow-default):
  Transparently taps whatever audio output device the PC is currently using
  (HDMI, USB DAC, headphones, Bluetooth, etc.). Switching PC output devices
  automatically follows without creating or modifying any audio sink.

Optional virtual-sink mode (--virtual-sink, Linux PipeWire only):
  Creates a dedicated PipeWire virtual sink ("局域网手机音响") so audio plays
  only on connected phones while keeping PC speakers silent.
"""

import argparse
import asyncio
from collections import deque
import fractions
import io
import json
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Set, Union

from aiohttp import web

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import win_audio

try:
    from av import AudioFrame
    from aiortc import (
        MediaStreamTrack,
        RTCConfiguration,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    HAS_WEBRTC = True
except ImportError:
    HAS_WEBRTC = False

VIRTUAL_SINK_NAME = "lan_phone_speaker"
VIRTUAL_SINK_DESC = "局域网手机音响"
SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2  # s16le stereo = 4 bytes/frame
CHUNK_FRAMES = 480  # 10ms at 48kHz
CHUNK_BYTES = CHUNK_FRAMES * BYTES_PER_FRAME  # 1920 bytes


STATIC_DIR = Path(__file__).resolve().parent / "static"


def get_lan_ips() -> list[tuple[str, str]]:
    """Return list of (interface, ipv4) suitable for LAN access."""
    ips: list[tuple[str, str]] = []
    if IS_WINDOWS:
        try:
            ips = win_audio.get_windows_lan_ips()
        except Exception:
            ips = []
    else:
        try:
            out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                iface = parts[1]
                ip = parts[3].split("/")[0]
                if (
                    ip.startswith(("127.", "169.254.", "28.0.0."))
                    or iface.lower().startswith(("lo", "docker", "br-", "veth", "virbr"))
                ):
                    continue
                ips.append((iface, ip))
        except Exception:
            ips = []

    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith(("127.", "169.254.")):
                ips.append(("default", ip))
        except Exception:
            pass

    def sort_key(item: tuple[str, str]) -> int:
        _, ip = item
        if ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("172."):
            return 0
        return 1

    ips.sort(key=sort_key)
    return ips


def render_qr_svg(url: str) -> str:
    try:
        import qrcode
        import qrcode.image.svg
        qr = qrcode.QRCode(border=2, box_size=10)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue().decode("utf-8")
    except Exception:
        return ""


def render_qr_text(url: str) -> str:
    try:
        import qrcode
        qr = qrcode.QRCode(border=2)
        qr.add_data(url)
        qr.make(fit=True)
        buf = io.StringIO()
        qr.print_ascii(out=buf, invert=True)
        return buf.getvalue().rstrip("\n")
    except Exception:
        return ""


def get_default_sink_info() -> tuple[Optional[Union[int, str]], str]:
    """Return (id, description) of the current default audio output device."""
    if IS_WINDOWS:
        return win_audio.get_default_output_info()
    try:
        out = subprocess.check_output(
            ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        sink_id: Optional[int] = None
        desc = ""
        for line in out.splitlines():
            if sink_id is None and line.startswith("id "):
                sink_id = int(line.split(",")[0].split()[1])
            elif "node.description =" in line:
                desc = line.split("=", 1)[1].strip().strip('"')
        return sink_id, desc or (f"Sink #{sink_id}" if sink_id is not None else "未知")
    except Exception:
        return None, "未知"


def find_pipewire_node_ids(node_name: str) -> list[int]:
    try:
        out = subprocess.check_output(["pw-dump"], text=True, stderr=subprocess.DEVNULL)
        objs = json.loads(out)
    except Exception:
        return []
    ids = []
    for obj in objs:
        props = obj.get("info", {}).get("props", {})
        if props.get("node.name") == node_name:
            obj_id = obj.get("id")
            if isinstance(obj_id, int):
                ids.append(obj_id)
    return ids


def destroy_sink_nodes(node_name: str) -> None:
    for nid in find_pipewire_node_ids(node_name):
        subprocess.run(
            ["pw-cli", "destroy", str(nid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def create_virtual_sink(node_name: str, description: str) -> int:
    destroy_sink_nodes(node_name)
    props = (
        "{ factory.name=support.null-audio-sink "
        f"node.name={node_name} "
        f'node.description="{description}" '
        "media.class=Audio/Sink "
        "audio.position=[FL FR] "
        "object.linger=true }"
    )
    subprocess.run(
        ["pw-cli", "create-node", "adapter", props],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(20):
        ids = find_pipewire_node_ids(node_name)
        if ids:
            return ids[-1]
        time.sleep(0.1)
    raise RuntimeError(f"PipeWire virtual sink '{node_name}' was not registered.")


def _tune_opus_sdp(sdp: str) -> str:
    """Ensure Opus SDP advertises stereo, FEC, and low ptime."""
    m = re.search(r"a=rtpmap:(\d+)\s+opus/48000/2", sdp, re.IGNORECASE)
    if not m:
        return sdp
    pt = m.group(1)
    fmtp_prefix = f"a=fmtp:{pt} "
    desired = [
        ("stereo", "1"),
        ("sprop-stereo", "1"),
        ("useinbandfec", "1"),
        ("minptime", "10"),
        ("maxaveragebitrate", "128000"),
    ]
    lines = sdp.splitlines()
    found_fmtp = False
    for i, line in enumerate(lines):
        if line.startswith(fmtp_prefix):
            found_fmtp = True
            params = line[len(fmtp_prefix) :]
            for k, v in desired:
                if f"{k}=" not in params:
                    params = f"{params};{k}={v}" if params else f"{k}={v}"
            lines[i] = f"{fmtp_prefix}{params}"
            break
    if not found_fmtp:
        rtpmap_line = f"a=rtpmap:{pt}"
        for i, line in enumerate(lines):
            if line.startswith(rtpmap_line):
                params = ";".join(f"{k}={v}" for k, v in desired)
                lines.insert(i + 1, f"{fmtp_prefix}{params}")
                break
    return "\r\n".join(lines) + "\r\n"


class AudioBroadcaster:
    def __init__(self, target_sink: Optional[str] = None) -> None:
        self.target_sink = target_sink  # None => follow current default sink automatically
        self.clients: Set[web.WebSocketResponse] = set()
        self.rtc_queues: Set[asyncio.Queue[bytes]] = set()
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._win_cap = None
        self._queue: Optional[asyncio.Queue[bytes]] = None
        self._task: Optional[asyncio.Task] = None
        self.virtual_sink_id: Optional[int] = None
        self.prev_default_sink: Optional[Union[int, str]] = None

    @property
    def client_count(self) -> int:
        return len(self.clients) + len(self.rtc_queues)

    @property
    def has_clients(self) -> bool:
        return bool(self.clients or self.rtc_queues)

    def add_rtc_queue(self) -> asyncio.Queue[bytes]:
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=3)
        self.rtc_queues.add(q)
        return q

    def remove_rtc_queue(self, q: asyncio.Queue[bytes]) -> None:
        self.rtc_queues.discard(q)

    async def start(self) -> None:
        if IS_WINDOWS:
            loop = asyncio.get_running_loop()
            self._queue = asyncio.Queue(maxsize=3)

            def _enqueue(chunk: bytes) -> None:
                if not self.has_clients or self._queue is None:
                    return
                if self._queue.full():
                    try:
                        self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    self._queue.put_nowait(chunk)
                except asyncio.QueueFull:
                    pass

            def _on_chunk(chunk: bytes) -> None:
                if self.has_clients:
                    loop.call_soon_threadsafe(_enqueue, chunk)

            self._win_cap = win_audio.WasapiLoopbackCapture(
                sample_rate=SAMPLE_RATE,
                channels=CHANNELS,
                chunk_frames=CHUNK_FRAMES,
                on_chunk=_on_chunk,
            )
            self._win_cap.start()
            self._task = asyncio.create_task(self._pump_windows())
            return

        cmd = [
            "pw-record",
            "--raw",
            "--latency=10ms",
            f"--rate={SAMPLE_RATE}",
            f"--channels={CHANNELS}",
            "--format=s16",
        ]
        if self.target_sink:
            cmd += ["--target", self.target_sink]
        cmd += [
            "-P",
            '{ stream.capture.sink=true node.name=lan_phone_speaker_tap media.name="LAN Phone Speaker" }',
            "-",
        ]
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._task = asyncio.create_task(self._pump_pipewire())

    async def _broadcast(self, data: bytes) -> None:
        # Push to WebRTC Opus tracks (non-blocking, drop oldest to cap latency)
        if self.rtc_queues:
            for q in list(self.rtc_queues):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(data)
                except asyncio.QueueFull:
                    pass

        # Push to WebSocket PCM clients
        if not self.clients:
            return
        targets = list(self.clients)
        dead = []

        async def _send_one(ws: web.WebSocketResponse) -> None:
            if ws.closed:
                dead.append(ws)
                return
            try:
                await asyncio.wait_for(ws.send_bytes(data), timeout=0.04)
            except Exception:
                dead.append(ws)

        if len(targets) == 1:
            await _send_one(targets[0])
        else:
            await asyncio.gather(*(_send_one(ws) for ws in targets))
        for ws in dead:
            self.clients.discard(ws)

    async def _pump_windows(self) -> None:
        assert self._queue is not None
        try:
            while True:
                data = await self._queue.get()
                await self._broadcast(data)
        except asyncio.CancelledError:
            pass

    async def _pump_pipewire(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        reader = self.proc.stdout
        try:
            while True:
                data = await reader.readexactly(CHUNK_BYTES)
                await self._broadcast(data)
        except asyncio.IncompleteReadError:
            pass
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
        if self._win_cap is not None:
            self._win_cap.stop()
            self._win_cap = None
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self.proc.kill()


if HAS_WEBRTC:
    class LiveAudioTrack(MediaStreamTrack):
        """Feeds live 48kHz stereo s16le PCM frames into aiortc's Opus RTP pipeline."""

        kind = "audio"

        def __init__(self, broadcaster: AudioBroadcaster) -> None:
            super().__init__()
            self._broadcaster = broadcaster
            self._queue = broadcaster.add_rtc_queue()
            self._pts = 0
            self._time_base = fractions.Fraction(1, SAMPLE_RATE)

        async def recv(self) -> AudioFrame:
            data = await self._queue.get()
            n_samples = len(data) // BYTES_PER_FRAME
            frame = AudioFrame(format="s16", layout="stereo", samples=n_samples)
            frame.planes[0].update(data)
            frame.sample_rate = SAMPLE_RATE
            frame.pts = self._pts
            frame.time_base = self._time_base
            self._pts += n_samples
            return frame

        def stop(self) -> None:
            self._broadcaster.remove_rtc_queue(self._queue)
            super().stop()


def _format_sink_label(sink_id: Optional[Union[int, str]], desc: str) -> str:
    if isinstance(sink_id, int):
        return f"{desc} (id={sink_id})"
    return desc


async def run_server(args: argparse.Namespace) -> None:
    if args.virtual_sink and IS_WINDOWS:
        print(
            "Error: --virtual-sink 目前仅支持 Linux PipeWire。\n"
            "在 Windows 上若希望电脑静音且仅手机发声，可安装虚拟声卡（如 VB-Cable）并将其设为 Windows 默认输出，\n"
            "然后直接运行本程序即可自动监听该虚拟声卡。",
            file=sys.stderr,
        )
        sys.exit(1)

    broadcaster = AudioBroadcaster(target_sink=None)
    rtc_peers: Set["RTCPeerConnection"] = set()
    logs: deque[str] = deque(maxlen=5)
    is_tty = sys.stdout.isatty()

    lan_ips = get_lan_ips() if args.host == "0.0.0.0" else [("local", args.host)]
    primary_url = (
        f"http://{lan_ips[0][1]}:{args.port}"
        if lan_ips
        else f"http://127.0.0.1:{args.port}"
    )
    qr_text = "" if args.no_qr else render_qr_text(primary_url)
    qr_svg = render_qr_svg(primary_url)

    def add_log(msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        logs.append(line)
        if is_tty:
            render_dashboard()
        else:
            print(line, flush=True)

    def render_dashboard() -> None:
        sink_id, sink_desc = get_default_sink_info()
        active_desc = VIRTUAL_SINK_DESC if args.virtual_sink else sink_desc
        active_id = broadcaster.virtual_sink_id if args.virtual_sink else sink_id
        mode_label = "虚拟声卡（仅手机发声）" if args.virtual_sink else "自动跟随电脑当前输出"
        proto_label = "WebRTC Opus (UDP) + PCM 回退" if HAS_WEBRTC else "48kHz 立体声无损 PCM"
        lines = []
        lines.append("================================================")
        lines.append("  🔊 局域网手机音响 (LAN Phone Speaker)")
        lines.append("================================================")
        lines.append(f"  模式：{mode_label}")
        lines.append(f"  音源：{_format_sink_label(active_id, active_desc)}")
        lines.append(f"  在线：{broadcaster.client_count} 台设备 | {proto_label}")
        lines.append("")
        if qr_text:
            lines.append("  📱 手机连同一局域网，扫码直接打开：")
            lines.append("")
            lines.append(qr_text)
            lines.append("")
        lines.append("  访问地址：")
        for iface, ip in lan_ips:
            lines.append(f"    -> http://{ip}:{args.port}  ({iface})")
        lines.append("")
        if logs:
            lines.append("  最近动态：")
            for entry in logs:
                lines.append(f"    {entry}")
            lines.append("")
        lines.append("  按 Ctrl+C 停止服务")
        output = "\n".join(lines) + "\n"
        if is_tty:
            sys.stdout.write("\033[2J\033[H" + output)
            sys.stdout.flush()
        else:
            print(output, flush=True)

    if args.virtual_sink:
        broadcaster.prev_default_sink, _ = get_default_sink_info()
        broadcaster.virtual_sink_id = create_virtual_sink(VIRTUAL_SINK_NAME, VIRTUAL_SINK_DESC)
        broadcaster.target_sink = VIRTUAL_SINK_NAME
        subprocess.run(
            ["wpctl", "set-default", str(broadcaster.virtual_sink_id)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logs.append(f"[{time.strftime('%H:%M:%S')}] 已创建虚拟声卡 '{VIRTUAL_SINK_DESC}' (id={broadcaster.virtual_sink_id})")
    else:
        sink_id, sink_desc = get_default_sink_info()
        logs.append(f"[{time.strftime('%H:%M:%S')}] 已开启音频监听，当前输出：{_format_sink_label(sink_id, sink_desc)}")

    await broadcaster.start()

    async def handle_index(_request: web.Request) -> web.Response:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def handle_qr_page(_request: web.Request) -> web.Response:
        # 分享页与播放页共用同一页面，由前端根据路径展开分享面板
        return web.FileResponse(STATIC_DIR / "index.html")

    async def handle_qr_svg(_request: web.Request) -> web.Response:
        return web.Response(text=qr_svg, content_type="image/svg+xml")

    async def handle_status(_request: web.Request) -> web.Response:
        sink_id, sink_desc = get_default_sink_info()
        return web.json_response({
            "mode": "virtual-sink" if args.virtual_sink else "follow-default",
            "active_sink": VIRTUAL_SINK_DESC if args.virtual_sink else sink_desc,
            "active_sink_id": broadcaster.virtual_sink_id if args.virtual_sink else sink_id,
            "sample_rate": SAMPLE_RATE,
            "channels": CHANNELS,
            "webrtc": HAS_WEBRTC,
            "clients": broadcaster.client_count,
            "urls": [{"iface": iface, "url": f"http://{ip}:{args.port}"} for iface, ip in lan_ips],
            "primary_url": primary_url,
        })

    async def handle_webrtc_offer(request: web.Request) -> web.Response:
        if not HAS_WEBRTC:
            return web.json_response({"error": "WebRTC not available"}, status=503)
        try:
            body = await request.json()
            offer = RTCSessionDescription(sdp=body["sdp"], type=body["type"])
        except Exception:
            return web.json_response({"error": "Invalid SDP offer"}, status=400)

        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        track = LiveAudioTrack(broadcaster)
        pc.addTrack(track)
        rtc_peers.add(pc)
        remote = request.remote or "unknown"
        cleaned = False

        async def _cleanup_peer() -> None:
            nonlocal cleaned
            if cleaned:
                return
            cleaned = True
            track.stop()
            rtc_peers.discard(pc)
            try:
                await pc.close()
            except Exception:
                pass
            add_log(f"WebRTC 已断开 {remote}（当前在线 {broadcaster.client_count} 台）")

        @pc.on("connectionstatechange")
        async def _on_state_change() -> None:
            state = pc.connectionState
            if state == "connected":
                add_log(f"WebRTC 已接入 {remote}（当前在线 {broadcaster.client_count} 台）")
            elif state in ("failed", "closed", "disconnected"):
                await _cleanup_peer()

        try:
            await pc.setRemoteDescription(offer)
            answer = await pc.createAnswer()
            tuned_answer = RTCSessionDescription(
                sdp=_tune_opus_sdp(answer.sdp),
                type=answer.type,
            )
            await pc.setLocalDescription(tuned_answer)

            # Wait briefly for local LAN ICE candidates to finish gathering
            if pc.iceGatheringState != "complete":
                done = asyncio.Event()

                @pc.on("icegatheringstatechange")
                def _on_ice_state() -> None:
                    if pc.iceGatheringState == "complete":
                        done.set()

                try:
                    await asyncio.wait_for(done.wait(), timeout=1.5)
                except asyncio.TimeoutError:
                    pass

            return web.json_response({
                "sdp": pc.localDescription.sdp,
                "type": pc.localDescription.type,
            })
        except Exception as exc:
            await _cleanup_peer()
            return web.json_response({"error": str(exc)}, status=500)

    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        sock = request.transport.get_extra_info("socket") if request.transport else None
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        ws = web.WebSocketResponse(heartbeat=15, compress=False)
        await ws.prepare(request)
        broadcaster.clients.add(ws)
        add_log(f"设备已接入 {request.remote}（当前在线 {broadcaster.client_count} 台）")
        try:
            async for _msg in ws:
                pass
        finally:
            broadcaster.clients.discard(ws)
            add_log(f"设备已断开 {request.remote}（当前在线 {broadcaster.client_count} 台）")
        return ws

    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/qr", handle_qr_page)
    app.router.add_get("/qr.svg", handle_qr_svg)
    app.router.add_get("/api/status", handle_status)
    app.router.add_post("/api/webrtc/offer", handle_webrtc_offer)
    app.router.add_get("/ws", handle_ws)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port)
    await site.start()

    render_dashboard()

    async def watch_sink_changes() -> None:
        last_sink = get_default_sink_info()
        try:
            while True:
                await asyncio.sleep(2.0)
                cur_sink = get_default_sink_info()
                if cur_sink != last_sink:
                    last_sink = cur_sink
                    add_log(f"电脑输出已切换 -> {_format_sink_label(cur_sink[0], cur_sink[1])}")
        except asyncio.CancelledError:
            pass

    watcher_task = asyncio.create_task(watch_sink_changes())

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    if not IS_WINDOWS:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_event.set)
    else:
        def _on_win_signal(_signum, _frame) -> None:
            loop.call_soon_threadsafe(stop_event.set)

        signal.signal(signal.SIGINT, _on_win_signal)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _on_win_signal)

    try:
        if IS_WINDOWS:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
        else:
            await stop_event.wait()
    finally:
        watcher_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass
        print("\n[Cleanup] 正在停止音频服务...", flush=True)
        if rtc_peers:
            await asyncio.gather(*(pc.close() for pc in list(rtc_peers)), return_exceptions=True)
            rtc_peers.clear()
        await broadcaster.stop()
        await runner.cleanup()
        if args.virtual_sink:
            if broadcaster.prev_default_sink is not None:
                subprocess.run(
                    ["wpctl", "set-default", str(broadcaster.prev_default_sink)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            destroy_sink_nodes(VIRTUAL_SINK_NAME)
        print("[Cleanup] 已停止。", flush=True)


def main() -> None:
    if IS_WINDOWS:
        win_audio.enable_ansi_console()
    parser = argparse.ArgumentParser(description="Turn any phone on LAN into a live speaker mirroring PC audio.")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--virtual-sink", action="store_true", help="Create a dedicated virtual sink (Linux PipeWire only)")
    parser.add_argument("--no-qr", action="store_true", help="Do not print terminal QR code")
    args = parser.parse_args()
    try:
        asyncio.run(run_server(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
