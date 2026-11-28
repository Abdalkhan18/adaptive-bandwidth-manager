#!/usr/bin/env bash
# start_demo.sh - one command to get the live demo console running on the lab machine.
#
#   sudo ./start_demo.sh            # install what's missing, build the lab, start the console
#   sudo ./start_demo.sh --stop     # stop everything and remove the lab
#
# Then open http://localhost:8080 in the browser (or http://<this-machine-ip>:8080
# from another laptop on the same network).
set -e
cd "$(dirname "$0")"
REPO=$(pwd)

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo:  sudo ./start_demo.sh"; exit 1
fi

if [[ "${1:-}" == "--stop" ]]; then
    pkill -TERM -f "presenter/app.py" 2>/dev/null || true
    pkill -TERM -f "python.* main.py" 2>/dev/null || true
    sleep 2
    ./testbed/teardown.sh --quiet || true
    echo "stopped; lab removed"; exit 0
fi

echo "== 1/4 system packages"
need=()
for pair in tc:iproute2 nft:nftables iperf3:iperf3 ethtool:ethtool ping:iputils-ping; do
    command -v "${pair%%:*}" >/dev/null || need+=("${pair##*:}")
done
python3 -c "import venv" 2>/dev/null || need+=(python3-venv)
if (( ${#need[@]} )); then
    echo "installing: ${need[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${need[@]}"
fi

echo "== 2/4 python packages (venv/)"
if [[ ! -x venv/bin/python ]]; then
    python3 -m venv venv
fi
venv/bin/python -c "import yaml, flask, matplotlib" 2>/dev/null || venv/bin/pip install -q -r requirements.txt
# hand the venv back to the real user so they can use it without sudo too
[[ -n "${SUDO_USER:-}" ]] && chown -R "$SUDO_USER": venv 2>/dev/null || true

echo "== 3/4 lab (M1 namespaces)"
if ip netns list | grep -qw gw; then
    echo "lab already built"
else
    ./testbed/setup_ns.sh
fi

echo "== 4/4 presenter console"
pkill -TERM -f "presenter/app.py" 2>/dev/null || true
sleep 1
mkdir -p results
nohup venv/bin/python presenter/app.py > results/presenter.log 2>&1 &
sleep 3
if curl -s -m 2 http://localhost:8080/api/live >/dev/null; then
    IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    echo
    echo "  Demo console:  http://localhost:8080"
    [[ -n "$IP" ]] && echo "  From another laptop on this network:  http://$IP:8080"
    echo "  Stop everything:  sudo ./start_demo.sh --stop"
else
    echo "console did not start; see results/presenter.log"; exit 1
fi
