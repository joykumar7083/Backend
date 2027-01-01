"""Docker via CLI subprocess. Fake mode for tests / no-docker dev.

Only ever touches containers named bh-bot-*/bh-web-* on our own
networks.
Never lists/stops/removes anything else (partner's Pterodactyl
containers on the shared VPS must not be touched).
"""
import json
import shlex
import subprocess


class DockerError(Exception):
    pass


class _FakeLogStream:
    """Blocking readline() over the fake container's current logs,
    then EOF (''), mirroring `docker logs -f` on a stopped bot."""

    def __init__(self, text):
        self._lines = text.splitlines(keepends=True)
        self.closed = False

    def readline(self):
        if self.closed or not self._lines:
            return ""
        return self._lines.pop(0)

    def close(self):
        self.closed = True
        self._lines = []


class _RealLogStream:
    """`docker logs -f` subprocess. close() kills it so a disconnected
    app never leaves a log process running on the VPS."""

    def __init__(self, name, tail=50):
        self._proc = subprocess.Popen(
            ["docker", "logs", "-f", "--tail", str(tail), name],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1)

    def readline(self):
        if self._proc.stdout is None:
            return ""
        return self._proc.stdout.readline()

    def close(self):
        try:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait(timeout=5)
        except Exception:
            pass


class FakeDocker:
    def __init__(self):
        self.containers = {}  # name -> {state, exit_code, logs}

    def ensure_network(self):
        pass

    def create(self, name, code_dir, env_file, plan, startup_file="main.py",
               web_host_port=None, container_port=None):
        published = []
        port_env = None
        if web_host_port is not None and container_port is not None:
            published = [f"127.0.0.1:{int(web_host_port)}:"
                         f"{int(container_port)}"]
            port_env = str(int(container_port))
        self.containers[name] = {
            "state": "created", "exit_code": 0,
            "startup_file": startup_file,
            "web_host_port": web_host_port,
            "container_port": container_port,
            "published_ports": published,
            "port_env": port_env,
            "logs": "fake container created\n"}

    def create_web(self, name, code_dir, env_file, plan, host_port,
                   docroot=""):
        self.containers[name] = {
            "state": "created", "exit_code": 0, "kind": "website",
            "host_port": host_port, "docroot": docroot,
            "logs": "fake website container created\n"}

    def exec(self, name, args, timeout=300):
        c = self.containers.get(name)
        if not c or c.get("state") != "running":
            raise DockerError("Container is not running")
        c["logs"] += "exec: " + " ".join(args) + "\n"
        return "fake exec ok: " + " ".join(args)

    def start(self, name):
        c = self.containers.setdefault(name, {"logs": ""})
        c.update(state="running", exit_code=0)
        c["logs"] += "bot started (fake)\n"

    def stop(self, name):
        c = self.containers.get(name)
        if c:
            c["state"] = "exited"

    def restart(self, name):
        self.stop(name)
        self.start(name)

    def set_restart_policy_no(self, name):
        c = self.containers.get(name)
        if c:
            c["restart_policy"] = "no"

    def remove(self, name):
        self.containers.pop(name, None)

    def state(self, name):
        c = self.containers.get(name)
        if not c:
            return ("missing", 0)
        return (c["state"], c.get("exit_code", 0))

    def logs(self, name, tail=200):
        c = self.containers.get(name)
        return c["logs"] if c else ""

    def open_log_stream(self, name, tail=50):
        c = self.containers.get(name)
        lines = (c["logs"] if c else "").splitlines(keepends=True)
        return _FakeLogStream("".join(lines[-tail:]))

    def stats(self, name):
        c = self.containers.get(name)
        if c and c.get("state") == "running":
            return (64, 5.0)
        return (0, 0.0)

    def clear_logs(self, name):
        c = self.containers.get(name)
        if c:
            c["logs"] = ""


class RealDocker:
    def __init__(self, image="python:3.12-slim", network="bh-bots",
                 web_image="yutahost-php:latest",
                 web_network="bh-webs"):
        self.image = image
        self.network = network
        self.web_image = web_image
        self.web_network = web_network

    def _run(self, args, timeout=60):
        try:
            r = subprocess.run(["docker"] + args, capture_output=True,
                               text=True, timeout=timeout)
        except FileNotFoundError:
            raise DockerError("docker CLI not found on server")
        except subprocess.TimeoutExpired:
            raise DockerError("docker command timed out")
        if r.returncode != 0:
            raise DockerError((r.stderr or r.stdout).strip()[:500])
        return r.stdout

    def ensure_network(self, network=None):
        network = network or self.network
        r = subprocess.run(["docker", "network", "inspect", network],
                           capture_output=True, text=True)
        if r.returncode != 0:
            # icc=false: containers cannot talk to each other.
            self._run(["network", "create", "--opt",
                       "com.docker.network.bridge.enable_icc=false",
                       network])

    def create_web(self, name, code_dir, env_file, plan, host_port,
                   docroot=""):
        """PHP/Apache site container. Published ONLY on
        127.0.0.1:host_port; host nginx reverse-proxies the
        subdomain to it. Docroot is code root or code/public
        (Laravel)."""
        self.ensure_network(self.web_network)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        docroot_env = "/var/www/html" + (
            "/" + docroot.strip("/") if docroot else "")
        self._run([
            "create", "--name", name,
            "--network", self.web_network,
            "--memory", f"{plan['ram_mb']}m",
            "--memory-swap", f"{plan['ram_mb']}m",
            "--cpus", str(plan["cpus"]),
            "--pids-limit", "256",
            "--cap-drop", "ALL",
            "--cap-add", "NET_BIND_SERVICE",
            "--cap-add", "CHOWN",
            "--cap-add", "SETUID",
            "--cap-add", "SETGID",
            "--security-opt", "no-new-privileges",
            "--restart", "no",
            "--log-driver", "json-file",
            "--log-opt", "max-size=5m", "--log-opt", "max-file=2",
            "--env-file", env_file,
            "-e", f"APACHE_DOCUMENT_ROOT={docroot_env}",
            "--add-host", "host.docker.internal:host-gateway",
            "-p", f"127.0.0.1:{int(host_port)}:80",
            "-v", f"{code_dir}:/var/www/html",
            "-w", "/var/www/html",
            self.web_image,
        ], timeout=180)
    def exec(self, name, args, timeout=300):
        return self._run(["exec", name] + list(args), timeout=timeout)

    def create(self, name, code_dir, env_file, plan, startup_file="main.py",
               web_host_port=None, container_port=None):
        # Bot web port: publish ONLY on 127.0.0.1 (host nginx is
        # the public entry; the raw port must never be reachable
        # from the internet) and inject PORT so Flask/FastAPI
        # code can listen on it. The -e comes after --env-file
        # so the allocated container port wins over any PORT the
        # user set in the env editor. All limits/cap-drop/
        # no-new-privileges below stay exactly as for other bots.
        publish = []
        if web_host_port is not None and container_port is not None:
            host_port = int(web_host_port)
            c_port = int(container_port)
            if not (1024 <= host_port <= 65535
                    and 1024 <= c_port <= 65535):
                raise DockerError("Invalid web port")
            publish = ["-p", f"127.0.0.1:{host_port}:{c_port}",
                       "-e", f"PORT={c_port}"]
        self.ensure_network()
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        # Install requirements.txt (root, or beside the startup file)
        # before running the chosen startup file. Path is validated
        # by the API; shlex.quote keeps it a single shell word anyway.
        start_dir = startup_file.rsplit("/", 1)[0] \
            if "/" in startup_file else "."
        # pip unpacks wheels in TMPDIR. /tmp is a 64 MB tmpfs (see
        # below), which large wheels such as ntgcalls (43 MB wheel,
        # much bigger unpacked) overflow with "No space left on
        # device" even when the server disk quota is fine. Point
        # TMPDIR at the bot's disk volume instead and clean it up.
        # Skip pip entirely when requirements.txt is unchanged since
        # the last successful install (hash kept in .packages), so
        # restarts are fast and log-free. --upgrade makes a changed
        # requirements file replace old packages cleanly.
        cmd = (
            f"cd {shlex.quote(start_dir)} && "
            "REQ=''; "
            "if [ -f requirements.txt ]; then REQ=requirements.txt; "
            "elif [ -f /app/requirements.txt ]; then "
            "REQ=/app/requirements.txt; fi; "
            "if [ -n \"$REQ\" ]; then "
            "HASH=$(python -c \"import hashlib,sys;"
            "print(hashlib.sha256(open(sys.argv[1],'rb')"
            ".read()).hexdigest())\" \"$REQ\"); "
            "if [ \"$(cat /app/.packages/.req-hash 2>/dev/null)\" "
            "!= \"$HASH\" ]; then "
            "mkdir -p /app/.pip-tmp /app/.packages && "
            "TMPDIR=/app/.pip-tmp pip install -q --no-cache-dir "
            "--upgrade --target /app/.packages -r \"$REQ\" "
            "|| { rm -rf /app/.pip-tmp; exit 1; }; "
            "printf %s \"$HASH\" > /app/.packages/.req-hash; "
            "rm -rf /app/.pip-tmp; fi; fi; "
            f"exec python -u {shlex.quote(startup_file.rsplit('/', 1)[-1])}")
        self._run([
            "create", "--name", name,
            "--network", self.network,
            "--memory", f"{plan['ram_mb']}m",
            "--memory-swap", f"{plan['ram_mb']}m",  # no swap beyond RAM
            "--cpus", str(plan["cpus"]),
            "--pids-limit", "128",
            "--read-only",
            "--tmpfs", "/tmp:size=64m",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--restart", "no",  # backend crash worker owns restarts;
            # unless-stopped crash-looped missing startup files
            # inside the container while DB said "running"
            "--log-driver", "json-file",
            "--log-opt", "max-size=5m", "--log-opt", "max-file=2",
            "--env-file", env_file,
            "-e", "PYTHONPATH=/app/.packages",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
        ] + publish + [
            "-v", f"{code_dir}:/app",
            "-w", "/app",
            self.image, "sh", "-c", cmd,
        ], timeout=180)

    def start(self, name):
        self._run(["start", name])

    def stop(self, name):
        self._run(["stop", "-t", "10", name], timeout=30)

    def restart(self, name):
        self._run(["restart", "-t", "10", name], timeout=60)

    def set_restart_policy_no(self, name):
        """Migrate pre-existing containers off unless-stopped
        without recreating them (logs preserved)."""
        subprocess.run(["docker", "update", "--restart=no", name],
                       capture_output=True, text=True)

    def remove(self, name):
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)

    def state(self, name):
        r = subprocess.run(
            ["docker", "inspect", "-f",
             "{{.State.Status}} {{.State.ExitCode}}", name],
            capture_output=True, text=True)
        if r.returncode != 0:
            return ("missing", 0)
        parts = r.stdout.strip().split()
        return (parts[0], int(parts[1]) if len(parts) > 1 else 0)

    def logs(self, name, tail=200):
        r = subprocess.run(["docker", "logs", "--tail", str(tail), name],
                           capture_output=True, text=True)
        return (r.stdout + r.stderr)[-20000:]

    def open_log_stream(self, name, tail=50):
        return _RealLogStream(name, tail=tail)

    def clear_logs(self, name):
        """Truncate the container json log file. Needs the backend
        to run as root (or with write access to docker's log dir);
        otherwise raises DockerError and the API says so honestly."""
        r = subprocess.run(["docker", "inspect", "-f", "{{.LogPath}}", name],
                           capture_output=True, text=True)
        path = r.stdout.strip()
        if r.returncode != 0 or not path:
            raise DockerError("Log file not found for this container")
        try:
            with open(path, "w"):
                pass
        except OSError as e:
            raise DockerError(
                f"Cannot clear logs (backend needs root access to "
                f"docker logs): {e.strerror or e}")

    def stats(self, name):
        r = subprocess.run(
            ["docker", "stats", "--no-stream", "--format",
             "{{json .}}", name], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return (0, 0.0)
        try:
            d = json.loads(r.stdout.strip().splitlines()[0])
            cpu = float(str(d.get("CPUPerc", "0")).rstrip("%") or 0)
            mem = str(d.get("MemUsage", "0")).split("/")[0].strip()
            return (_to_mb(mem), cpu)
        except Exception:
            return (0, 0.0)


def _to_mb(s):
    units = {"B": 1e-6, "KB": 1e-3, "KIB": 1e-3, "MB": 1, "MIB": 1.048,
             "GB": 1000, "GIB": 1073}
    s = s.upper().replace(" ", "")
    for u in sorted(units, key=len, reverse=True):
        if s.endswith(u):
            try:
                return int(float(s[: -len(u)]) * units[u])
            except ValueError:
                return 0
    return 0


def make_docker(cfg):
    if cfg.docker_mode == "fake":
        return FakeDocker()
    return RealDocker(cfg.docker_image, cfg.docker_network,
                      web_image=getattr(cfg, "web_image",
                                        "yutahost-php:latest"),
                      web_network=getattr(cfg, "web_network",
                                          "bh-webs"))
