# lan-phone-speaker

将同一局域网内的手机或平板变成 Linux（PipeWire）电脑的无线音响。无需在手机上安装 App，浏览器扫码即听，自动跟随电脑当前音频输出，支持多台设备同时收听。

## 环境要求

- Linux（PipeWire，需自带 `pw-record`、`wpctl`）
- Python 3.9+

## 安装与使用

1. 安装依赖：

```bash
pip install -r requirements.txt
```

2. 启动服务：

```bash
./start.sh
```

3. 手机连接同一局域网，扫描终端中显示的二维码（或浏览器打开终端打印的地址），点击 **开始收听电脑音频** 即可播放。

- 点击页面中的波形区域可进入全屏纯波形模式，再次点击退出。
- 页面底部可原地展开二维码，方便其他手机扫码加入而不中断播放。
- 如需让电脑静音、仅手机发声，可运行 `./start.sh --virtual-sink`。
