# Meshcore-Ollama-bot (MadHat Dashboard) — Orange Pi Zero 4 Setup

- **Hardware Server:** Orange Pi Zero 4 (Debian Trixie ARM64)
- **Main Dashboard & Backend:** `/root/Meshcore-Ollama-bot/madhat.py` (`systemctl restart meshcore-madhat.service`)
- **Live Map Service:** `/opt/meshcore-mqtt-live-map` (`systemctl restart meshcore-live-map.service`, persistent data in `/var/lib/meshcore-live-map/`)
- **Radio Node:** Heltec V4.2 companion node (3000mAh battery) connected via USB serial
- **Power Meter:** FNIRSI FNB58 (`98:DA:10:02:CC:0A`) on a 20,000 mAh power bank (`FNB58_BANK_WH = 38.3`, state saved in `fnb58_energy.json`)
- **LED Banner:** CoolLEDUX 128x16 sign (`01:00:00:EB:CB:78`, uploader `tools/coolledux-upload.py` / `/opt/coolledux-uploader/coolledux-upload.py`, settings `led_banner.json`)
- **Git Workflow:** Commit with `user.name="wereallmadhereblip"` and `user.email="wereallmadhereblip@https://github.com"` and push to `origin HEAD`.
