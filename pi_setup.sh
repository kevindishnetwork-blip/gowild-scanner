#!/bin/bash
# GoWild Scanner — Raspberry Pi 3/4/5 Setup
# Run: bash pi_setup.sh

set -e

echo "=== GoWild Pi Scanner Setup ==="
echo ""

# Install system Chromium (pre-installed on most Raspberry Pi OS)
sudo apt update
sudo apt install -y chromium-browser python3-pip python3-venv

# Create directory
mkdir -p ~/gowild
cd ~/gowild

# Create venv
python3 -m venv venv
source venv/bin/activate
pip install playwright

# Try to install Playwright chromium (may fail on ARM32, that's OK)
playwright install chromium 2>/dev/null || echo "Playwright chromium not available for this arch — will use system chromium-browser"

# Download scanner script from GitHub
echo "Downloading pi_scanner.py..."
curl -sSL "https://raw.githubusercontent.com/kevindishnetwork-blip/gowild-scanner/main/pi_scanner.py" -o pi_scanner.py

# Create env file
if [ ! -f .gowild.env ]; then
    echo ""
    read -p "Worker key (same one set on Render): " WK
    read -p "Name for this Pi (e.g. pi-kitchen, pi-garage): " WID
    cat > .gowild.env << EOF
GOWILD_SERVER=https://gowild-scanner.onrender.com
GOWILD_WORKER_KEY=$WK
GOWILD_WORKER_ID=$WID
GOWILD_CONCURRENCY=2
EOF
    echo "Created .gowild.env"
else
    echo ".gowild.env already exists, keeping it"
fi

# Create run script
cat > run.sh << 'RUNEOF'
#!/bin/bash
cd ~/gowild
source venv/bin/activate
set -a; source .gowild.env; set +a
python3 pi_scanner.py
RUNEOF
chmod +x run.sh

# Add crontab (every 10 minutes)
CRON_LINE="*/10 * * * * cd $HOME/gowild && ./run.sh >> $HOME/gowild/scan.log 2>&1"
(crontab -l 2>/dev/null | grep -v "gowild"; echo "$CRON_LINE") | crontab -

echo ""
echo "=== Setup Complete ==="
echo ""
echo "Test now:       cd ~/gowild && ./run.sh"
echo "Watch logs:     tail -f ~/gowild/scan.log"
echo "Edit settings:  nano ~/gowild/.gowild.env"
echo ""
echo "Scanner runs every 10 minutes via cron."
echo "Add more Pi 3s with the same setup — they coordinate via the server."
