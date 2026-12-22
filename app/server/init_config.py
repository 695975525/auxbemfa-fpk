import json
import os


def main():
    etc = os.environ.get("TRIM_PKGETC") or os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(etc, "config.json")
    cfg = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    b = cfg.setdefault("bemfa", {})
    b.setdefault("uid", "")
    b.setdefault("host", "bemfa.com")
    b.setdefault("port", 9503)
    b.setdefault("tls", True)
    cfg.setdefault("poll_interval", 10)
    cfg.setdefault("devices", [])
    for d in cfg["devices"]:
        d.setdefault("enabled", True)
    os.makedirs(etc, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print("config ready:", path)


if __name__ == "__main__":
    main()
