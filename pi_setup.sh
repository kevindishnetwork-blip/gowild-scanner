#!/bin/bash
# GoWild Scanner — Pi Zero/Pi 3 Setup Script
# Run: curl -sSL <this-url> | bash
# Or: bash pi_setup.sh

set -e

echo "=== GoWild Pi Scanner Setup ==="

# Install deps
sudo apt update
sudo apt install -y chromium-browser python3-pip python3-venv

# Create directory
mkdir -p ~/gowild
cd ~/gowild

# Download scanner script
if [ -f pi_scanner.py ]; then
    echo "pi_scanner.py already exists, backing up..."
    cp pi_scanner.py pi_scanner.py.bak
fi

# Create venv and install playwright
python3 -m venv venv
source venv/bin/activate
pip install playwright
playwright install chromium 2>/dev/null || echo "Using system chromium"

# Create env file
if [ ! -f .env ]; then
    echo "Creating .env file..."
    read -p "Enter your GOWILD_WORKER_KEY: " WORKER_KEY
    read -p "Enter a name for this Pi (e.g. pi-kitchen): " WORKER_ID
    cat > .env << EOF
GOWILD_SERVER=https://gowild-scanner.onrender.com
GOWILD_WORKER_KEY=$WORKER_KEY
GOWILD_WORKER_ID=$WORKER_ID
EOF
    echo ".env created"
else
    echo ".env already exists"
fi

# Create run script
cat > run.sh << 'EOF'
#!/bin/bash
cd ~/gowild
source venv/bin/activate
set -a; source .env; set +a
python3 pi_scanner.py
EOF
chmod +x run.sh

# Add crontab entry (every 10 minutes)
CRON_LINE="*/10 * * * * cd $HOME/gowild && ./run.sh >> $HOME/gowild/scan.log 2>&1"
(crontab -l 2>/dev/null | grep -v "pi_scanner\|gowild"; echo "$CRON_LINE") | crontab -

echo ""
echo "=== Setup Complete ==="
echo "Scanner will run every 10 minutes via cron."
echo ""
echo "To test now:  cd ~/gowild && ./run.sh"
echo "To see logs:  tail -f ~/gowild/scan.log"
echo "To edit config: nano ~/gowild/.env"
