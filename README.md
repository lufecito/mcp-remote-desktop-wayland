# Remote Desktop MCP

A Model Context Protocol (MCP) server for remote desktop control (Local, RDP, VNC, ADB). This allows AI models like Claude to see and interact with your desktop.

> **Linux fork** of [WangYihang/remote-desktop-mcp](https://github.com/WangYihang/remote-desktop-mcp),
> adding a native Wayland backend for local desktop sessions (see [Wayland support](#wayland-support)).

![](./examples/recordings/demo.gif)

## Features

- **Screenshots**: Let the AI "see" your screen.
- **Interactions**: Mouse clicks, movement, scrolling, and keyboard typing.
- **Protocols**: Native support for Local Desktop, RDP, VNC, and Android Devices via ADB.
- **Recording**: Capture desktop sessions as video for demos, debugging, and trace replay.

## Wayland support

On Wayland sessions (`mcp local`) the server uses the
[xdg-desktop-portal RemoteDesktop](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.RemoteDesktop.html)
API instead of `mss`/`pyautogui`, because X11 input injection and root-window
capture never reach Wayland-native windows.

- The first run shows the desktop's remote-control permission dialog. The grant
  is remembered through a single-use restore token stored in
  `$XDG_STATE_HOME/remote-desktop-mcp/portal-restore-token`.
- Screenshots prefer `spectacle` (KDE), then `grim`, then the Screenshot portal.
- Coordinates are given in screenshot pixels, exactly like the X11 backend.
- The bridge needs PyGObject (`gi`) in a system interpreter; the server finds one
  automatically. If no interpreter or portal is available, the session falls back
  to the X11 implementation.

Force a backend with `REMOTE_DESKTOP_BACKEND=wayland|x11|auto` (default `auto`).

## Quick Start

The easiest way to install this server is via the Gemini CLI:

```bash
# Local Desktop
gemini mcp add remote-desktop uvx remote-desktop-mcp mcp local

# Android (ADB)
gemini mcp add remote-desktop-vnc uvx remote-desktop-mcp mcp adb

# RDP
gemini mcp add remote-desktop-rdp \
    -e REMOTE_DESKTOP_RDP_HOST=10.134.179.153 \
    -e REMOTE_DESKTOP_RDP_USER=ubuntu \
    -e REMOTE_DESKTOP_RDP_PASSWORD=ubuntu \
    uvx remote-desktop-mcp mcp rdp

# VNC
gemini mcp add remote-desktop-vnc \
    -e REMOTE_DESKTOP_VNC_HOST=127.0.0.1:5900 \
    -e REMOTE_DESKTOP_VNC_PASSWORD=password \
    uvx remote-desktop-mcp mcp vnc
```

You can enable video record via adding `--record`, then check `.logs/session/` folder after the agent stopped.

```bash
gemini mcp add remote-desktop-rdp \
    -e REMOTE_DESKTOP_RDP_HOST=10.134.179.153 \
    -e REMOTE_DESKTOP_RDP_USER=ubuntu \
    -e REMOTE_DESKTOP_RDP_PASSWORD=ubuntu \
    uvx remote-desktop-mcp mcp rdp --record
```

## Credits

Fork of [WangYihang/remote-desktop-mcp](https://github.com/WangYihang/remote-desktop-mcp) (MIT).
The original code, examples and recordings belong to its authors; this fork adds
the Wayland backend described above.
