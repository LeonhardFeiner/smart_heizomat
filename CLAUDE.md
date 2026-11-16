# CLAUDE.md

## Project overview

Reads sensor values from a Heizomat RHK-AK 100 wood chip boiler via VNC screenshot + Tesseract OCR, then publishes them to MQTT with Home Assistant auto-discovery. Runs on a Raspberry Pi 5 (ARM64).

## Structure

```
heizomat-mqtt/      Python service: VNC capture → OCR → MQTT publisher
novnc-dotcursor/    noVNC web proxy with dot cursor patch, for viewing the HMI in a browser
docker-compose.yml  Orchestration (uses .env for secrets)
```

## Target platform

Raspberry Pi 5 — **linux/arm64 only**. Do not add `linux/arm/v7` back; QEMU emulation of arm/v7 on GitHub Actions runners is too slow and causes apt-get timeouts and pip compilation hangs.

## Docker images

| Folder | Image | Platforms |
|---|---|---|
| `heizomat-mqtt/` | `feiner/heizomat-mqtt` | `linux/amd64`, `linux/arm64` |
| `novnc-dotcursor/` | `feiner/novnc-dotcursor` | `linux/amd64`, `linux/arm64` |

CI builds and pushes to Docker Hub on every push to `main` or a `v*` tag via `.github/workflows/docker-publish.yml`.

## Configuration

Secrets live in `.env` (gitignored). Non-sensitive config is hardcoded in `docker-compose.yml`. See `.env.example` for required variables.

## Known pitfalls

- Use `opencv-python-headless` not `opencv-python` — the latter links against OpenGL (`libgl1`) which fails to install on headless ARM builds.
- The `novnc-dotcursor` Dockerfile uses `--no-install-recommends`, so `ca-certificates` must be listed explicitly or `git clone` over HTTPS will fail with a certificate error.
- `python3-websockify` from apt pulls in `python3-numpy` as a dependency — this is acceptable (pre-built .deb, no compilation) and intentional to avoid pip-compiled numpy under QEMU.
- `novnc` uses `network_mode: host` (needs direct LAN access to reach the boiler's VNC server). `heizomat-mqtt` runs on the shared `mqtt_net` bridge network (external, created by the `mosquitto` stack) and reaches the broker via `MQTT_BROKER_HOST=mosquitto` — same pattern as `smart_orange`'s `eb7000-mqtt-bridge`.

### Boiler control via VNC

- **Never automate starting the boiler.** Automatic start is illegal (Feuerstättenverordnung);
  the green start button needs a 3 s hold on purpose. Only switch-off clicks may be automated.
- Red off button (bottom left of the main page): `vncdotool mousemove 50 455 click 1` switches
  `Wartung mit RGG` → `Wartung` (confirmed 2026-10-02). That transition is only possible by this
  click — there is no S7 access (PUT/GET will never be enabled) and no dry contact.
- The HMI clock runs about 25 min slow.

### OCR pitfalls

- **Test a denoise/threshold change against every font weight on the panel**, not just the crop
  that motivated it. A 3×3 median blur run before thresholding erased the thin-stroke "2" in
  `21.5` → `1.5` live in HA (2026-09-02). The blur now runs *after* threshold + upscale.
- Clock fields: upscale the grayscale with CUBIC *before* thresholding; binarising first and
  LINEAR-upscaling inserted phantom digits ("57" → "537").
- Skip frames when the screensaver blanked the screen (`is_screen_blanked`, mean brightness < 15)
  or the Meldungen popup covers the page (title-bar check — the old white-patch check missed
  popups with 3+ rows and caused the 2026-11-09 garbage reads).
- Enum sensors need their own whitelist key (`"enum"`, not `"str"`) and psm 8; float/int
  whitelists must include `-` (some values go negative).
