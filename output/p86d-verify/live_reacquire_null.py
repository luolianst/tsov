"""P86d regression: stop -> release_device -> acquire_device must keep the real notes.

Before the fix every SF2 track was created with testPattern=true; load_graph
replaced the notes with the score, but a later device re-open (prepareTracks)
rebuilt the 32-note "one beep per second" test pattern -> the live host played
test tones instead of the music. The offline 试听 wav was unaffected.

Runs the sidecar on the null device (silent, no speakers involved).

Run: tsov/.venv/Scripts/python.exe output/p86d-verify/live_reacquire_check.py
"""
from pathlib import Path
import json
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
HOST = ROOT / "native" / "tsov-host" / "build" / "bin" / "Release" / "tsov-host.exe"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Rpc:
    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        self.reader = self.sock.makefile("r", encoding="utf-8", newline="\n")
        self.seq = 0

    def call(self, method: str, params: dict | None = None):
        self.seq += 1
        payload = {"jsonrpc": "2.0", "id": self.seq, "method": method, "params": params or {}}
        self.sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        line = self.reader.readline()
        if not line:
            raise RuntimeError("sidecar closed the IPC connection")
        response = json.loads(line)
        if "error" in response:
            raise RuntimeError(f"{method}: {response['error']}")
        return response.get("result")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def counts(state: dict) -> list[int]:
    return [int(t.get("notes", -1)) for t in (state.get("tracks") or [])]


def main() -> int:
    from tsov.host.live import score_to_graph  # noqa: PLC0415
    from tsov.host.project import Project  # noqa: PLC0415

    proj = Project.open(ROOT / "output" / "sea-aria-demo")
    manifest = max((ROOT / "output" / ".tsov-live").glob("sea-aria-demo-*.json"),
                   key=lambda p: p.stat().st_mtime)
    expected = [len(t.notes) for t in proj.score.tracks]
    port = free_port()
    proc = subprocess.Popen(
        [str(HOST), "--mix-manifest", str(manifest), "--serve", "--port", str(port),
         "--device", "null", "--sample-rate", "44100", "--block-size", "132"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    ok = True
    try:
        deadline = time.monotonic() + 15
        ready = False
        while time.monotonic() < deadline:
            line = proc.stdout.readline() if proc.stdout else ""
            if line.startswith("ipc_ready"):
                ready = True
                break
            if proc.poll() is not None:
                raise RuntimeError(f"sidecar exited early: {line}")
        if not ready:
            raise RuntimeError("sidecar did not become ready")

        client = Rpc(port)
        info = client.call("hello", {"protocol": 0, "client": "p86d-check"})
        print(f"sidecar up: tracks={info.get('tracks')} sampleRate={info.get('sampleRate')}")
        client.call("load_graph", {"graph": score_to_graph(proj.score, sample_rate=44100.0),
                                   "revision": 0})
        after_load = counts(client.call("state"))
        print(f"1) load_graph 后音符数: {after_load}  (谱面 {expected})  "
              f"{'OK' if after_load == expected else 'FAIL'}")
        ok &= after_load == expected

        client.call("transport", {"action": "seek", "position": 0.0})
        client.call("transport", {"action": "play"})
        time.sleep(0.2)
        client.call("transport", {"action": "stop"})
        client.call("transport", {"action": "release_device"})
        time.sleep(0.2)
        client.call("transport", {"action": "acquire_device"})
        client.call("transport", {"action": "play"})
        time.sleep(0.2)
        after_reopen = counts(client.call("state"))
        client.call("transport", {"action": "stop"})
        print(f"2) stop→release→acquire→play 后音符数: {after_reopen}  (谱面 {expected})  "
              f"{'OK' if after_reopen == expected else 'FAIL（32 = 测试音把谱面覆盖了）'}")
        ok &= after_reopen == expected
        client.call("shutdown", {})
        client.close()
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
