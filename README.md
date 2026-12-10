# screen-share

**hicast** mirrors an Ubuntu screen (with audio and touch-back) to Hisense smart boards and TVs that run the
**Hi投屏 / EShare** receiver. The official "Hi投屏助手" client has no Linux version; hicast is a native one.

- [`hicast/`](hicast/): the application (Python 3, GStreamer, GTK4). See [hicast/README.md](hicast/README.md) for install, usage and troubleshooting.
- [`analysis/PROTOCOL.md`](analysis/PROTOCOL.md): the reverse-engineered EShare mirroring protocol (written for interoperability).
- [`analysis/tools/`](analysis/tools/): small helper scripts used during the analysis.

## Install

Download the `.deb` from [Releases](../../releases) and install it:

```bash
sudo apt install ./hicast_*_all.deb
```

Or install from source:

```bash
cd hicast && ./install.sh
```

The original vendor clients and anything decompiled from them are intentionally **not** part of this repository.
