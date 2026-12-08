"""Test helper: accepts connections and never answers (makes Chrome hang)."""
import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen(50); held = []
end = time.time() + float(sys.argv[2]) if len(sys.argv) > 2 else 1e18
s.settimeout(1)
while time.time() < end:
    try: held.append(s.accept()[0])
    except socket.timeout: pass
