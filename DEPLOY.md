# GA6 Autonomous Agent — 24/7 VPS Deployment Guide

## Option 1: Docker Compose on a Linux VPS (Recommended)

1. SSH into your Ubuntu/Debian VPS (Oracle Cloud Free Tier, AWS EC2, DigitalOcean, GCP, etc.):
   ```bash
   git clone https://github.com/abhi963411-ops/ga6-agent.git
   cd ga6-agent
   ```

2. Create `.env` from `.env.example` and fill in your secrets:
   ```bash
   cp .env.example .env
   nano .env
   ```
   Set at minimum:
   - `LLM_API_KEY`
   - `GITHUB_TOKEN`
   - `GITHUB_USERNAME`
   - `GITHUB_REPO`
   - `DASHBOARD_TOKEN` (strong secret for `/setup`)

3. Start the container 24/7:
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

4. **First-Time Login (One-Time Setup)**:
   Because Google Sign-In blocks headless datacenter logins, sign in once on your laptop/phone browser and hand the session to your VPS:
   - Open `https://exam.sanand.workers.dev/tds-2026-09-ga6` in Chrome/Edge and sign in with your IITM Google account.
   - Press `F12` -> **Console** -> run:
     ```js
     copy(localStorage.getItem("user"))
     ```
   - Open `http://<YOUR_VPS_IP>:8080/setup` (or SSH tunnel `ssh -L 8080:localhost:8080 user@vps` and open `http://localhost:8080/setup`).
   - Enter your `DASHBOARD_TOKEN` and paste the copied JSON, then click **Save Session & Start Monitoring**.
   - Alternatively, put it directly in `.env` as `EXAM_USER_JSON='...'` and run `docker compose restart`.

   Your laptop can now be shut down completely — the VPS keeps running 24/7.

## Option 2: Direct Linux (`systemd`) Without Docker

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
sudo mkdir -p /opt/ga6-agent
sudo chown $USER:$USER /opt/ga6-agent
git clone https://github.com/abhi963411-ops/ga6-agent.git /opt/ga6-agent
cd /opt/ga6-agent
uv sync --frozen --no-dev
uv run playwright install --with-deps chromium
cp .env.example .env && nano .env
sudo cp ga6-agent.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ga6-agent
sudo journalctl -u ga6-agent -f
```
