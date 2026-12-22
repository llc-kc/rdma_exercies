"""依次启动真实 TE 双进程，检查退出状态，避免固定等待时间。"""
import subprocess
import sys
from pathlib import Path
from threading import Event, Thread

EXAMPLES = Path(__file__).resolve().parent / "examples"


def pair(script, server_role, client_role, *flags, server_args=(), client_args=()):
    cmd = [sys.executable, "-u", str(EXAMPLES / script), *flags]
    ready = Event()
    server = subprocess.Popen(cmd + [server_role, *server_args], stdout=subprocess.PIPE, text=True)

    def relay():
        for line in server.stdout:
            print(line, end="", flush=True)
            if line.startswith("listening "):
                ready.set()
        ready.set()

    reader = Thread(target=relay)
    reader.start()
    try:
        if not ready.wait(30):
            raise TimeoutError(f"{server_role} 启动超时")
        if server.poll() is not None:
            raise RuntimeError(f"{server_role} 提前退出")
        subprocess.run(cmd + [client_role, *client_args], check=True, timeout=60)
        if server.wait(timeout=15):
            raise RuntimeError(f"{server_role} 退出码 {server.returncode}")
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
        reader.join()
        server.stdout.close()


if __name__ == "__main__":
    pair("01_read_write/main.py", "target", "initiator")
    pair("01_read_write/main.py", "target", "initiator",
         server_args=("--register-size", "8MiB"),
         client_args=("--register-size", "4MiB", "--transfer-size", "256KiB"))
    pair("02_pd_kv/main.py", "decode", "prefill")
    pair("02_pd_kv/main.py", "decode", "prefill", "--head-num", "4")
    print("All TCP examples passed")
