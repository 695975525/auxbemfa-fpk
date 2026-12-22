import json
import os
import sys


def g(key, default=""):
    v = os.environ.get(key)
    return default if v is None or v == "" else v.strip()


def main():
    etc = os.environ.get("TRIM_PKGETC") or os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(etc, "config.json")
    old = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}

    uid = g("wizard_bemfa_uid")
    host = g("wizard_bemfa_host", "bemfa.com")
    port = g("wizard_bemfa_port", "9503")
    tls = g("wizard_bemfa_tls", "true").lower() in ("1", "true", "yes", "on")
    name = g("wizard_ac_name", "客厅空调")
    ip = g("wizard_ac_ip")
    mac = g("wizard_ac_mac").lower().replace(":", "").replace("-", "").replace(" ", "")
    aport = g("wizard_ac_port", "80")
    topic = g("wizard_topic", "ac005")
    poll = g("wizard_poll_interval", "10")

    old_bemfa = old.get("bemfa") or {}
    old_devices = old.get("devices") or []
    if not uid:
        uid = old_bemfa.get("uid", "")

    if not (ip and mac) and old_devices:
        devices = old_devices
    else:
        devices = [
            {
                "name": name,
                "ip": ip,
                "mac": mac,
                "port": int(aport) if aport.isdigit() else 80,
                "topic": topic,
            }
        ]

    cfg = {
        "bemfa": {
            "uid": uid,
            "host": host or old_bemfa.get("host", "bemfa.com"),
            "port": int(port) if port.isdigit() else 9503,
            "tls": tls,
        },
        "poll_interval": float(poll) if poll.replace(".", "", 1).isdigit() else 10,
        "devices": devices,
    }

    os.makedirs(etc, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print("config written:", path)


if __name__ == "__main__":
    main()
