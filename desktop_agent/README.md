# MarvinOS Desktop Agent

Opens indexed files with the host default application (`xdg-open`).

## Preferred: systemd

Started by `marvinos-setup` / `marvinos-desktop-agent.service`
(listens on `http://127.0.0.1:8765`).

```bash
curl http://127.0.0.1:8765/health
```

Requires a local graphical session (DISPLAY + DBus). Lab/home GNOME use only.

## Manual host fallback (optional)

```bash
./run.sh
```

Not required when the systemd unit is running.
