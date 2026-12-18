# Deploy AIPI5 to a New Raspberry Pi

This runbook provisions a Raspberry Pi 5 with Raspberry Pi AI HAT+ 2, installs
the AIA voice runtime and AIPI5, and optionally enables Tailscale video calls.
It assumes a 64-bit Raspberry Pi OS Trixie desktop image. AIPI5's touchscreen
UI runs in the user's Wayland desktop session.

You need two machines: the **Pi**, and a **development computer** that holds
the AIPI5 checkout and pushes it to the Pi. Commands are marked with where
they run.

## 0. Hardware

- Raspberry Pi 5 with the Raspberry Pi AI HAT+ 2 (Hailo-10H).
- A touchscreen. The UI is laid out for **1280x800**; for another size, change
  `display:` in `config/aipi5.yaml` (step 5).
- Logitech BRIO webcam on USB.
- **A USB microphone whose name is `USB Microphone` or `USB PnP Sound Device`**
  (for example a TI PCM2902 adapter). AIA picks its microphone by these names
  and does not use the BRIO's built-in microphone, so without one of these the
  assistant cannot hear, even though the service reports `active`.
- A speaker (HDMI audio or USB).

## 1. Prepare the Raspberry Pi

In Raspberry Pi Imager, install the current 64-bit Raspberry Pi OS Trixie
desktop image. Set the user name, host name, Wi-Fi and SSH access. Connect the
AI HAT+ 2, BRIO, microphone, speaker and display.

**On the Pi**, update the OS:

```bash
sudo apt update
sudo apt full-upgrade -y
```

Turn on desktop auto-login. The assistant and its UI are user services that
start with the desktop session, so without auto-login nothing starts after a
reboot until somebody logs in:

```bash
sudo raspi-config nonint do_boot_behaviour B4   # Desktop, logged in automatically
sudo reboot
```

After it comes back, install the system dependencies:

```bash
sudo apt install -y \
  git curl python3-venv python3-pip python3-opencv \
  pipewire-alsa libportaudio2 playerctl wlopm chromium \
  dkms hailo-h10-all hailo-models
sudo reboot
```

AI HAT+ 2 uses the Hailo-10H runtime package `hailo-h10-all`. Do not install
`hailo-all` on this board; the two metapackages conflict. `hailo-models`
provides the compiled pose model the motion games use. Raspberry Pi's
[AI software guide](https://www.raspberrypi.com/documentation/computers/ai.html)
has the current HAT-specific setup and verification steps.

After reboot, confirm the accelerator is reachable:

```bash
hailortcli fw-control identify
```

The output should identify `HAILO10H`. If it does not, resolve the HAT, driver
or firmware issue before installing AIPI5.

## 2. Install the AIA runtime and voice assets

**On the Pi.** AIPI5 uses AIA for its wake word, speech recognition and speech
synthesis. Keep the checkout at `~/AI_Assit`; the service expects that path.

```bash
git clone --branch v0.7.2 --depth 1 \
  https://github.com/xiabo-lab/AIA.git ~/AI_Assit
cd ~/AI_Assit
./scripts/get_sensevoice.sh
./scripts/get_wake_model.sh
```

Install Piper and the English and Mandarin voices used by the default AIPI5
configuration:

```bash
mkdir -p vendor models
curl -fL \
  https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_aarch64.tar.gz \
  | tar -xz -C vendor

PIPER_VOICES=https://huggingface.co/rhasspy/piper-voices/resolve/main
curl -fL "$PIPER_VOICES/en/en_US/lessac/medium/en_US-lessac-medium.onnx" \
  -o models/en_US-lessac-medium.onnx
curl -fL "$PIPER_VOICES/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json" \
  -o models/en_US-lessac-medium.onnx.json
curl -fL "$PIPER_VOICES/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx" \
  -o models/zh_CN-huayan-medium.onnx
curl -fL "$PIPER_VOICES/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx.json" \
  -o models/zh_CN-huayan-medium.onnx.json
```

Afterwards `~/AI_Assit/vendor/piper/piper` and the four voice files under
`~/AI_Assit/models/` must exist; the service installer checks for them.

Do not enable AIA's own `aia.service`. AIPI5 *is* AIA's voice loop with more on
top, and the microphone has only one reader; the installer disables `aia` if it
finds it enabled.

The deployment script installs AIA's Python requirements into AIPI5's virtual
environment. The AIA checkout provides code and model assets; AIPI5 runs from
its own environment.

## 3. Get the code and SSH access on the development computer

**On the development computer**, clone AIPI5:

```bash
git clone https://github.com/xiabo-lab/Desktop_Chatbot.git AIPI5
cd AIPI5
```

Create an SSH key if you do not have one, and add it to the Pi account. From
Linux, macOS or Git Bash:

```bash
ssh-keygen -t ed25519            # only if ~/.ssh/id_ed25519 does not exist
ssh-copy-id -i ~/.ssh/id_ed25519.pub piuser@raspberrypi.local
ssh piuser@raspberrypi.local     # should log in without a password
```

Replace `piuser@raspberrypi.local` with the account and host set in Imager.
The deploy script uses key-based SSH by default. If you are deploying with the
Pi login password, pass `--password-auth`; SSH prompts for the password as it
runs each remote command. Keep the password out of the command line and chat.

## 4. Deploy AIPI5 from the development computer

Run these commands from a Bash shell (Git Bash on Windows) at the root of the
AIPI5 checkout. First create the target virtual environment **with system
packages enabled**. This lets the runtime import Debian's `cv2` and Hailo
Python bindings; the deploy script would otherwise create a plain one, and the
camera and motion games would not work:

```bash
ssh piuser@raspberrypi.local \
  'mkdir -p ~/AIPI5 && python3 -m venv --system-site-packages ~/AIPI5/.venv'
```

Then deploy the local checkout. The script sends the source to the Pi,
installs AIA and AIPI5 Python requirements, runs the test suite on the Pi, and
installs and starts the user services:

```bash
AIPI5_HOST=piuser@raspberrypi.local ./scripts/deploy.sh
```

The default target is `fuwenxu@aipi5.local`. Set `AIPI5_HOST` for a different
user or host. The Pi must have `~/AI_Assit` and its model assets from step 2.
The service units expect the project at `~/AIPI5`.

For Windows PowerShell with Git Bash installed:

```powershell
$env:AIPI5_HOST = "piuser@raspberrypi.local"
bash scripts/deploy.sh
```

For password-based SSH and a deployment that skips the test suite:

```powershell
bash scripts/deploy.sh --password-auth --skip-tests
```

The script does not copy API keys. It also preserves an existing
`config/aipi5.yaml`; on a new Pi it installs the repository defaults. Review
any `config/aipi5.yaml.new` file after later deployments and merge desired
settings deliberately.

## 5. Set this home's location and screen

**On the Pi**, edit `~/AIPI5/config/aipi5.yaml`. The repository defaults
describe the original installation; at least change:

- `location:` — city, `latitude`, `longitude`, `timezone` and `units`. The
  weather, the clock and the night screensaver all use them.
- `display:` — `width` and `height`, if the screen is not 1280x800.

Restart afterwards with `systemctl --user restart aipi5 aipi5-ui`.

## 6. Configure the Claude API key

Without a key, local voice commands, the weather and the motion games still
work, but open-ended answers and camera descriptions do not. The main
model is Claude Sonnet 5 (`llm:` in `config/aipi5.yaml`).

**On the Pi, as the normal user — not with `sudo`**, write the key into a
systemd drop-in file. Writing the file directly is more reliable than
`systemctl --user edit`, whose editor discards anything typed below its
"Edits below this comment will be discarded" line:

```bash
mkdir -p ~/.config/systemd/user/aipi5.service.d
nano ~/.config/systemd/user/aipi5.service.d/10-anthropic-key.conf
```

The file holds exactly these two lines; the key starts with `sk-ant-`:

```ini
[Service]
Environment=ANTHROPIC_API_KEY=sk-ant-your-key-here
```

Then protect it and restart:

```bash
chmod 600 ~/.config/systemd/user/aipi5.service.d/10-anthropic-key.conf
systemctl --user daemon-reload
systemctl --user restart aipi5
```

Confirm it took effect (step 8 shows the full check):

```bash
journalctl --user-unit=aipi5.service -b --no-pager | grep -E 'ok +Claude|Claude unavailable'
```

`ok   Claude   answered in … ms` means it works. `Claude unavailable: no
ANTHROPIC_API_KEY` means the service did not see the file: check its path and
name, that it starts with `[Service]`, and that you ran `daemon-reload`.

Do not commit the key or place it in a shared deployment archive. To use
OpenAI for the main conversation instead, set `llm.provider: openai` and
`llm.model` in `config/aipi5.yaml`, and put `OPENAI_API_KEY` in the same kind
of drop-in. The optional browser agent (`scripts/install-agent.sh`) still uses
OpenAI and needs `OPENAI_API_KEY` either way.

## 7. Enable video calls (optional)

Video calls are off by default. The Pi and phone must both join the same
Tailscale tailnet. MagicDNS and HTTPS certificates must be enabled in the
tailnet's DNS settings.

**On the Pi** (`--apply` installs Tailscale if it is missing):

```bash
cd ~/AIPI5
./scripts/setup-tailscale.sh --apply
sudo tailscale up
```

Open the sign-in URL printed by `tailscale up` and authenticate the Pi. Sign
the phone into the same tailnet. In `config/aipi5.yaml`, under `call:`, enable
calls and keep the server behind Tailscale Serve:

```yaml
call:
  enabled: true
  host: 127.0.0.1
  tls: false
```

Then publish the loopback call server to the tailnet:

```bash
sudo tailscale serve --bg --https=443 http://127.0.0.1:8443
```

Pair the phone and open the one-time URL printed by the command in Safari on
the phone:

```bash
cd ~/AIPI5
./scripts/pair-phone.sh "Phone name"
systemctl --user restart aipi5
```

Run `./scripts/setup-tailscale.sh` again without `--apply`; it lists anything
still left to do.

Serve makes the Pi's camera and microphone reachable to devices on the tailnet.
Do not configure router port forwarding for the call service. Treat the pairing
URL as a private camera-and-microphone credential. Add the page to the iPhone
Home Screen if you want the installed app experience and phone notifications
for Pi-initiated calls.

## 8. Verify the installation

**On the Pi**, check service state and the startup checks:

```bash
systemctl --user is-active aipi5 aipi5-ui
journalctl --user-unit=aipi5.service -b --no-pager | \
  grep -E 'preflight|camera ready|call server listening|AIPI5 ready'
```

Use `journalctl --user-unit=aipi5.service`; over SSH the shorter
`journalctl --user -u aipi5` reports "No journal files were found" even when
the log is there.

Expect `AIPI5 ready`, and `ok` beside the microphone, speech recognition,
speaker, network, Claude, camera and display. With the default settings:

- **The camera is on demand.** It opens once at boot for this check
  (`camera ready: Logitech BRIO …`) and closes 10 seconds later. It opens again
  only for a photo or "what do you see", the camera preview, a motion game,
  hand control or a call, so its light is normally off.
- **Person detection is off** (`person detection  off — the camera is on
  demand`). The idle screen appears 5 minutes after the last touch, wake word
  or call; touching the screen or saying the wake word brings the UI back. Set
  `camera.on_demand: false` to bring presence detection back, with the camera
  open whenever somebody is in view.

Check the live system summary at `http://127.0.0.1:8092/api/system` from the
Pi, or forward the port from the development computer:

```bash
ssh -N -L 8092:127.0.0.1:8092 piuser@raspberrypi.local
```

Open `http://127.0.0.1:8092/api/system` on the development computer. The
camera should name the Logitech BRIO (`asleep` between uses is normal),
`credentials` should report a key present, and `checks` should list the
expected hardware as available.

Finally, say the wake word "小艾同学" and ask a question, then tap the camera
button and ask what it sees.

For hardware diagnostics, run this on the Pi's desktop session:

```bash
cd ~/AIPI5
./scripts/check_hardware.sh
```

## 9. Deploy later code updates

From the development computer, use the same deploy command:

```bash
AIPI5_HOST=piuser@raspberrypi.local ./scripts/deploy.sh
```

It preserves the Pi's configuration, virtual environment, models, user data
and the key drop-in. Use `./scripts/deploy.sh --code-only` only when
dependencies and service units are already installed and no Python package
changes are needed.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Service `active`, but the wake word never fires | No microphone named `USB Microphone` or `USB PnP Sound Device` (step 0). The log says `no input device matching`. |
| `Claude unavailable` in the startup checks | The key drop-in is missing or unread (step 6). |
| Camera and motion games unavailable; log mentions `cv2` or `hailo` | The venv was created without `--system-site-packages` (step 4). The installer prints the one-line fix. |
| Nothing starts after a reboot until somebody logs in | Desktop auto-login is off (step 1). |
| `hailortcli` does not find `HAILO10H` | HAT seating, firmware or `hailo-all` installed instead of `hailo-h10-all` (step 1). |
