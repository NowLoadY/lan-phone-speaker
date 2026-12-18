# lan-phone-speaker

Turn any phone or tablet on the same LAN into a wireless speaker for your computer. No mobile app required—scan the QR code in your browser to listen. It automatically follows your computer's active audio output and supports multiple devices at once.

## Requirements

- Python 3.9+
- PipeWire (`pw-record`, `wpctl`) *(current audio backend)*

## Usage

1. Install dependencies:

```bash
pip install -r requirements.txt
```

2. Start the server:

```bash
./start.sh
```

3. On a phone or tablet connected to the same network, scan the QR code shown in the terminal (or open the printed URL) and tap **Start** to play.

- Tap the waveform to toggle fullscreen waveform mode.
- Expand the QR panel at the bottom of the page to share with other devices without interrupting playback.
- Run `./start.sh --virtual-sink` if you want audio to play only on connected phones while keeping your computer speakers silent.
