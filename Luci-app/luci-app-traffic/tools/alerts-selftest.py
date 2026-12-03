"""Drive the installed collector functions across consecutive samples without a router."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

scripts = Path(__file__).resolve().parents[1] / "root/usr/share/traffic"
driver = (scripts / "collector.sh").read_text().removesuffix("\nrun\n") + """
WAN_IF=wan0
CFG_INTERVAL=10
CFG_ALERT_SECONDS=30
CFG_ALERT_PPS=100
CFG_ALERT_CPS=1
CFG_ALERT_DROPS=10
CFG_SELF=
log() { printf '%s\\n' "$*" >> "$STATE_DIR/log"; }
while read -r action; do
    [ "$action" != disable ] || CFG_ALERT_PPS=0
    poll_ct || :
    poll_alerts
    printf '%s\\n' "$ALERT_SAMPLE"
done
"""


def connection(identity, seq=0):
    row = (f"ipv4 2 tcp 6 100 ESTABLISHED src=192.0.2.2 dst=198.51.100.1 sport=1234 dport=443 "
           f"packets=1 bytes=80 src=198.51.100.1 dst=192.0.2.2 sport=443 dport=1234 "
           f"packets=1 bytes=100 traffic_id={identity}")
    return row + (f" closed_seq={seq}" if seq else "") + "\n"


def exercise(root):
    port = root / "net/wan0"
    port.mkdir(parents=True)
    idx = port / "ifindex"
    idx.write_text("7\n")
    script = root / "driver.sh"
    script.write_text(driver)
    env = dict(os.environ, STATE_DIR=str(root), SELF_DIR=str(scripts), CT=str(root / "ct"),
               TRAFFIC_CT_CLOSED=str(root / "closed"), TRAFFIC_PROC_NET_DEV=str(root / "netdev"),
               TRAFFIC_PROC_UPTIME=str(root / "uptime"), TRAFFIC_SYS_CLASS_NET=str(root / "net"))
    now, count, packets, drops = 0, 1, 0, 0
    with subprocess.Popen(["sh", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env) as sh:
        def tick(high=False, step=10, action="tick", healthy=True, extra=""):
            nonlocal now, count, packets, drops
            now += step
            count += 12 if high else 0
            packets += 1500 if high else 10
            drops += 120 if high else 0
            (root / "uptime").write_text(f"{now}.00 0.00\n")
            (root / "netdev").write_text(f"  wan0: 0 {packets} 0 {drops} 0 0 0 0 0 {packets} 0 0 0 0 0 0\n")
            if healthy:
                (root / "ct").write_text("".join(connection(i) for i in range(1, count+1)) + extra)
            else:
                (root / "ct").unlink(missing_ok=True)
            sh.stdin.write(action + "\n")
            sh.stdin.flush()
            return json.loads(sh.stdout.readline())

        try:
            first = tick()
            assert all(first[k] == {"rate": None, "active": None} for k in ("pps", "drops", "cps"))
            peak = tick(high=True)
            assert peak["pps"] == {"rate": 300, "active": False} and peak["drops"]["rate"] == 12
            assert peak["cps"] == {"rate": 1.2, "active": False}
            assert tick()["cps"] == {"rate": 0, "active": False}
            for active in (False, False, True, True):
                high = tick(True)
                assert all(high[k]["active"] is active for k in ("pps", "drops", "cps"))
            for active in (True, True, False):
                low = tick()
                assert all(low[k]["active"] is active for k in ("pps", "drops", "cps"))
            log = (root / "log").read_text().splitlines()
            assert len(log) == 6 and sum(" active " in row for row in log) == 3
            idx.write_text("8\n")
            recreated = tick(True)
            assert recreated["pps"]["rate"] is None and recreated["cps"]["rate"] == 1.2
            assert tick(healthy=False)["cps"]["rate"] is None
            assert tick(True)["cps"]["rate"] is None
            assert tick(True)["cps"]["rate"] == 1.2
            assert tick(extra="broken snapshot line\n")["cps"]["rate"] is None
            assert tick(True)["cps"]["rate"] is None
            assert tick()["cps"]["rate"] == 0
            slow = tick(True, step=90)
            assert all(slow[k]["rate"] is None for k in ("pps", "drops", "cps"))
            packets, drops = 0, 0
            assert tick()["drops"]["rate"] is None
            idx.unlink()
            missing = tick(True)
            assert missing["device"] is None and missing["pps"]["active"] is None and missing["cps"]["rate"] == 1.2
            idx.write_text("8\n")
            assert tick()["pps"]["rate"] is None
            (root / "closed").write_text("schema=1 sequence=0 capacity=32 scope=init_net unit=ct_lifetime\n")
            tick()
            (root / "closed").write_text("schema=1 sequence=2 capacity=32 scope=init_net unit=ct_lifetime\n"
                                         + connection(count+1, 1) + connection(count+2, 2))
            assert tick(extra=connection(count+1))["cps"]["rate"] == 0.2
            for _ in range(4):
                assert tick(True, action="disable")["pps"]["active"] is False
        finally:
            sh.stdin.close()
    assert sh.returncode == 0


with tempfile.TemporaryDirectory() as folder:
    exercise(Path(folder))
print("Sustained alerts, rates, scope changes, gaps and recovery passed.")
