# lan-phone-speaker

Turn any phone or tablet on the same LAN into a wireless speaker for your computer. No mobile app required—scan the QR code in your browser to listen. It automatically follows your computer's active audio output and supports multiple devices at once.

## Requirements

- Python 3.9+
- **Windows**: Windows 10/11 (built-in WASAPI Loopback, no extra audio driver or binary dependency required)
- **Linux**: PipeWire (`pw-record`, `wpctl`)

## Usage

1. Install dependencies:

```bash
pip install -r requirements.txt
```

2. Start the server:

- **Windows** (PowerShell or double-click `start.bat`):

```powershell
.\start.ps1
# or: start.bat
# or: python server.py
```

- **Linux**:

```bash
./start.sh
```

3. On a phone or tablet connected to the same network, scan the QR code shown in the terminal (or open the printed URL) and tap **Start** to play.

> **Windows Firewall note**: On first run, allow Python through Windows Defender Firewall on **Private networks** so phones on the same LAN can connect.

- Tap the waveform to toggle fullscreen waveform mode.
- Expand the QR panel at the bottom of the page to share with other devices without interrupting playback.
- Run `./start.sh --adb` (Linux) or `.\start.ps1 --adb` (Windows) to connect an Android phone over USB via ADB without Wi-Fi.
- *(Linux PipeWire only)* Run `./start.sh --virtual-sink` if you want audio to play only on connected phones while keeping your computer speakers silent. (On Windows, set a virtual audio device such as VB-Cable as your default playback device to achieve the same effect.)
