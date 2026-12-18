#!/usr/bin/env python3
"""
LAN Phone Speaker — PipeWire Live Audio Tap -> WebSocket PCM -> Phone Web Audio Player.

Default mode (follow-default):
  Transparently taps whatever audio output device the PC is currently using
  (HDMI, USB DAC, headphones, Bluetooth, etc.). Switching PC output devices
  automatically follows without creating or modifying any PipeWire sink.

Optional virtual-sink mode (--virtual-sink):
  Creates a dedicated PipeWire virtual sink ("局域网手机音响") so audio plays
  only on connected phones while keeping PC speakers silent.
"""

import argparse
import asyncio
from collections import deque
import io
import json
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Set

from aiohttp import web

VIRTUAL_SINK_NAME = "lan_phone_speaker"
VIRTUAL_SINK_DESC = "局域网手机音响"
SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2  # s16le stereo = 4 bytes/frame
CHUNK_FRAMES = 960  # 20ms at 48kHz
CHUNK_BYTES = CHUNK_FRAMES * BYTES_PER_FRAME  # 3840 bytes


STATIC_DIR = Path(__file__).resolve().parent / "static"


def get_lan_ips() -> list[tuple[str, str]]:
    """Return list of (interface, ipv4) suitable for LAN access."""
    ips: list[tuple[str, str]] = []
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
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ips.append(("default", s.getsockname()[0]))
            s.close()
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


def get_default_sink_info() -> tuple[Optional[int], str]:
    """Return (id, description) of the current default PipeWire Audio Sink."""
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
        subprocess.run(["sleep", "0.1"])
    raise RuntimeError(f"PipeWire virtual sink '{node_name}' was not registered.")


class AudioBroadcaster:
    def __init__(self, target_sink: Optional[str] = None) -> None:
        self.target_sink = target_sink  # None => follow current default sink automatically
        self.clients: Set[web.WebSocketResponse] = set()
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._task: Optional[asyncio.Task] = None
        self.virtual_sink_id: Optional[int] = None
        self.prev_default_sink: Optional[int] = None

    async def start(self) -> None:
        cmd = [
            "pw-record",
            "--raw",
            "--latency=20ms",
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
        self._task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        reader = self.proc.stdout
        try:
            while True:
                data = await reader.readexactly(CHUNK_BYTES)
                if not self.clients:
                    continue
                dead = []
                for ws in list(self.clients):
                    if ws.closed:
                        dead.append(ws)
                        continue
                    try:
                        await asyncio.wait_for(ws.send_bytes(data), timeout=0.05)
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    self.clients.discard(ws)
        except asyncio.IncompleteReadError:
            pass
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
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


async def run_server(args: argparse.Namespace) -> None:
    broadcaster = AudioBroadcaster(target_sink=None)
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
        mode_label = "虚拟声卡（仅手机发声）" if args.virtual_sink else "自动跟随电脑当前输出"
        lines = []
        lines.append("================================================")
        lines.append("  🔊 局域网手机音响 (LAN Phone Speaker)")
        lines.append("================================================")
        lines.append(f"  模式：{mode_label}")
        lines.append(f"  音源：{active_desc} (id={broadcaster.virtual_sink_id if args.virtual_sink else sink_id})")
        lines.append(f"  在线：{len(broadcaster.clients)} 台设备 | 48kHz 立体声无损 PCM")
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
        logs.append(f"[{time.strftime('%H:%M:%S')}] 已开启音频监听，当前输出：{sink_desc} (id={sink_id})")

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
            "clients": len(broadcaster.clients),
            "urls": [{"iface": iface, "url": f"http://{ip}:{args.port}"} for iface, ip in lan_ips],
            "primary_url": primary_url,
        })

    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=15)
        await ws.prepare(request)
        broadcaster.clients.add(ws)
        add_log(f"设备已接入 {request.remote}（当前在线 {len(broadcaster.clients)} 台）")
        try:
            async for _msg in ws:
                pass
        finally:
            broadcaster.clients.discard(ws)
            add_log(f"设备已断开 {request.remote}（当前在线 {len(broadcaster.clients)} 台）")
        return ws

    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/qr", handle_qr_page)
    app.router.add_get("/qr.svg", handle_qr_svg)
    app.router.add_get("/api/status", handle_status)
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
                    add_log(f"电脑输出已切换 -> {cur_sink[1]} (id={cur_sink[0]})")
        except asyncio.CancelledError:
            pass

    watcher_task = asyncio.create_task(watch_sink_changes())

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        await stop_event.wait()
    finally:
        watcher_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass
        print("\n[Cleanup] 正在停止音频服务...", flush=True)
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
    parser = argparse.ArgumentParser(description="Turn any phone on LAN into a live speaker mirroring PC audio.")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--virtual-sink", action="store_true", help="Create a dedicated virtual sink (PC silent, phone only)")
    parser.add_argument("--no-qr", action="store_true", help="Do not print terminal QR code")
    args = parser.parse_args()
    try:
        asyncio.run(run_server(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
