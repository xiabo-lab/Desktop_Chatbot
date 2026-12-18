# Deploy AIPI5 to a New Raspberry Pi

This runbook provisions a Raspberry Pi 5 with Raspberry Pi AI HAT+ 2, installs
the AIA voice runtime and AIPI5, and optionally enables Tailscale video calls.
It assumes a 64-bit Raspberry Pi OS Trixie desktop image. AIPI5's touchscreen
UI runs in the user's Wayland desktop session.

## 1. Prepare the Raspberry Pi

In Raspberry Pi Imager, install the current 64-bit Raspberry Pi OS Trixie
desktop image. Set the user name, host name, Wi-Fi and SSH access. Enable
desktop auto-login so the Wayland session and kiosk UI are available after
reboot. Connect the AI HAT+ 2, Logitech BRIO, microphone, speaker and display.

From a terminal on the Pi, update the OS and reboot:

```bash
sudo apt update
sudo apt full-upgrade -y
sudo reboot
```

After it comes back, install the system dependencies:

```bash
sudo apt install -y \
  git curl python3-venv python3-pip python3-opencv \
  pipewire-alsa libportaudio2 playerctl wlopm \
  dkms hailo-h10-all hailo-models
sudo reboot
```

AI HAT+ 2 uses the Hailo-10H runtime package `hailo-h10-all`. Do not install
`hailo-all` on this board; the two metapackages conflict. `hailo-models`
provides the compiled detection and pose models used by AIPI5. Raspberry Pi's
[AI software guide](https://www.raspberrypi.com/documentation/computers/ai.html)
has the current HAT-specific setup and verification steps.

After reboot, confirm the accelerator is reachable:

```bash
hailortcli fw-control identify
```

The output should identify `HAILO10H`. If it does not, resolve the HAT, driver
or firmware issue before installing AIPI5.

## 2. Install the AIA runtime and voice assets

AIPI5 uses AIA for its wake word, speech recognition and speech synthesis. Keep
the checkout at `~/AI_Assit`; the service expects that path by default.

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

The deployment script installs AIA's Python requirements into AIPI5's virtual
environment. The AIA checkout provides code and model assets; AIPI5 runs from
its own environment.

## 3. Enable SSH key access

From the development computer, add its SSH public key to the Pi account. For
example, from Linux, macOS or Git Bash:

```bash
ssh-copy-id -i ~/.ssh/id_ed25519.pub piuser@raspberrypi.local
ssh piuser@raspberrypi.local
```

Replace `piuser@raspberrypi.local` with the account and host set in Imager.
The deploy script uses key-based SSH by default. If you are deploying with the
Pi login password, pass `--password-auth`; SSH prompts for the password as it
runs each remote command. Keep the password out of the command line and chat.

## 4. Deploy AIPI5 from the development computer

Run these commands from a Bash shell at the root of the AIPI5 checkout. First
create the target virtual environment with system packages enabled. This lets
the runtime import Debian's `cv2` and Hailo Python bindings:

```bash
ssh piuser@raspberrypi.local \
  'mkdir -p ~/AIPI5 && python3 -m venv --system-site-packages ~/AIPI5/.venv'
```

Then deploy the local checkout. The script sends the source to the Pi,
installs AIA and AIPI5 Python requirements, runs its deployment checks, and
installs and starts the user services:

```bash
AIPI5_HOST=piuser@raspberrypi.local ./scripts/deploy.sh
```

The default target is `fuwenxu@aipi5.local`. Set `AIPI5_HOST` for a different
user or host. The Pi must have `~/AI_Assit` and its model assets from step 2.
The service units expect the project at `~/AIPI5`.

For Windows PowerShell with Bash available (for example, Git Bash):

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

## 5. Configure the Claude API key

Without a key, local voice commands and Hailo person detection still run, but
open-ended LLM answers and camera descriptions are unavailable. The main model
defaults to Claude Sonnet 5. To configure the key without putting it in source
control, SSH to the Pi and create a systemd user drop-in:

```bash
systemctl --user edit aipi5
```

Enter:

```ini
[Service]
Environment=ANTHROPIC_API_KEY=your-key-here
```

Save, then restart the assistant:

```bash
systemctl --user daemon-reload
systemctl --user restart aipi5
```

Do not commit the key or place it in a shared deployment archive. To use
OpenAI for the main conversation instead, set `llm.provider: openai` and
`llm.model` in `config/aipi5.yaml`, then provide `OPENAI_API_KEY` through the
same systemd drop-in.

## 6. Enable video calls (optional)

Video calls are off by default. The Pi and phone must both join the same
Tailscale tailnet. MagicDNS and HTTPS certificates must be enabled in the
tailnet's DNS settings.

On the Pi:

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

Serve makes the Pi's camera and microphone reachable to devices on the tailnet.
Do not configure router port forwarding for the call service. Treat the pairing
URL as a private camera-and-microphone credential. Add the page to the iPhone
Home Screen if you want the installed app experience and phone notifications
for Pi-initiated calls.

## 7. Verify the installation

On the Pi, check service state and the startup log:

```bash
systemctl --user is-active aipi5 aipi5-ui
systemctl --user status aipi5 --no-pager
journalctl --user -u aipi5 -b --no-pager | \
  grep -Ei 'camera ready|Hailo person detection ready|person detection started|call server listening|AIPI5 ready'
```

Expected startup messages include the BRIO being ready, Hailo person detection
starting on the `hailo` backend, and `AIPI5 ready`. Check the live system
summary at `http://127.0.0.1:8092/api/system` from the Pi, or forward the port
over SSH from the development computer:

```bash
ssh -N -L 8092:127.0.0.1:8092 piuser@raspberrypi.local
```

Open `http://127.0.0.1:8092/api/system` on the development computer. Confirm
the camera reports the Logitech BRIO, presence reports `backend: hailo` and
`running: true`, and `checks` reports the expected hardware as available.
The camera can sleep when nobody is detected; that is normal idle behavior.

For hardware diagnostics, run this on the Pi's desktop session:

```bash
cd ~/AIPI5
./scripts/check_hardware.sh
```

## 8. Deploy later code updates

From the development computer, use the same deploy command:

```bash
AIPI5_HOST=piuser@raspberrypi.local ./scripts/deploy.sh
```

It preserves the Pi's configuration, virtual environment, models and user
data. Use `./scripts/deploy.sh --code-only` only when dependencies and service
units are already installed and no Python package changes are needed.
