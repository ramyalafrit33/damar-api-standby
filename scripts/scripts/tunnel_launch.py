"""Run cloudflared, publish the tunnel URL, then run the app."""
import json, os, platform, re, subprocess, sys, threading, time, urllib.request

VERSION = "launcher-2026-12-16-v4"
HOME = "/home/container"
BIN = os.path.join(HOME, "cloudflared")
APP = os.path.join(HOME, "app.py")
LOG_FILE = os.path.join(HOME, "tunnel.log")
BODY_FILE = os.path.join(HOME, "tunnel_body.json")
HEADER_FILE = os.path.join(HOME, "tunnel_headers.txt")
RESP_FILE = os.path.join(HOME, "tunnel_resp.json")
URL_FILE = os.path.join(HOME, "tunnel_url.txt")
PUBLISH_URL = "https://damar-frontdoor.ramyalafrit33.workers.dev/__tunnel"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
STATE = {}


def log(message):
    line = "[tunnel] " + message
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except OSError:
        pass


def note(text):
    try:
        with open(URL_FILE, "a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def env(name):
    value = os.environ.get(name)
    if value:
        return value
    try:
        with open(os.path.join(HOME, ".env"), encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def ensure_binary():
    if os.path.isfile(BIN) and os.access(BIN, os.X_OK):
        return BIN
    arch = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"
    url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-" + arch
    log("downloading " + url)
    urllib.request.urlretrieve(url, BIN)
    os.chmod(BIN, 0o755)
    log("cloudflared installed")
    return BIN


def report_version(path):
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
        log("cloudflared path " + path + " version " + (out.stdout or "").strip() + (out.stderr or "").strip())
    except Exception as exc:
        log("cloudflared version check failed: " + repr(exc))


def publish(url):
    secret = env("DAMAR_TUNNEL_SECRET")
    log("publish: secret length " + str(len(secret)) + " ua-mode curl-then-urllib")
    if not secret:
        log("no DAMAR_TUNNEL_SECRET; tunnel URL is " + url)
        return
    payload = json.dumps({"url": url, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    log("publish: body " + payload)
    try:
        with open(BODY_FILE, "w", encoding="utf-8") as handle:
            handle.write(payload)
        with open(HEADER_FILE, "w", encoding="utf-8") as handle:
            handle.write("content-type: application/json\n")
            handle.write("x-damar-tunnel: " + secret + "\n")
    except OSError as exc:
        log("publish: could not write request files: " + repr(exc))
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-m", "25", "-o", RESP_FILE, "-w", "%{http_code}", "-X", "POST",
             "-H", "@" + HEADER_FILE, "--data", "@" + BODY_FILE, PUBLISH_URL],
            capture_output=True, text=True, timeout=45)
        code = (proc.stdout or "").strip()
        body = ""
        try:
            with open(RESP_FILE, encoding="utf-8") as handle:
                body = handle.read()[:300]
        except OSError:
            pass
        log("publish(curl): http " + code + " body " + body + " err " + (proc.stderr or "").strip()[:200])
        note("curl http " + code + " body " + body)
        if code == "200":
            STATE["published"] = True
            return
    except Exception as exc:
        log("publish(curl) failed: " + repr(exc))
    request = urllib.request.Request(
        PUBLISH_URL, data=payload.encode(), method="POST",
        headers={"content-type": "application/json", "x-damar-tunnel": secret, "user-agent": UA})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            log("publish(urllib): http " + str(response.status) + " body " + response.read().decode()[:300])
            note("urllib http " + str(response.status))
            STATE["published"] = True
    except Exception as exc:
        log("publish(urllib) failed: " + repr(exc))


def pump(proc):
    for raw in proc.stdout:
        line = raw.rstrip()
        log("cloudflared: " + line)
        found = URL_RE.search(line)
        if found and STATE.get("url") != found.group(0):
            STATE["url"] = found.group(0)
            note("URL " + found.group(0))
            publish(found.group(0))


def republish():
    while True:
        time.sleep(300)
        if STATE.get("url"):
            publish(STATE["url"])


def main():
    log(VERSION + " boot " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    note("=== boot " + VERSION + " " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " ===")
    tunnel = None
    try:
        binary = ensure_binary()
        report_version(binary)
        tunnel = subprocess.Popen(
            [binary, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:6352"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=pump, args=(tunnel,), daemon=True).start()
        threading.Thread(target=republish, daemon=True).start()
    except Exception as exc:
        log("cloudflared did not start: " + repr(exc))
    child = subprocess.Popen([sys.executable, APP])
    code = child.wait()
    log("app exited with code " + str(code))
    if tunnel:
        tunnel.terminate()
    sys.exit(code)


if __name__ == "__main__":
    main()
