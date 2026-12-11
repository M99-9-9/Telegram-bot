"""إدارة المشاريع: venv معزول لكل مشروع، تشغيل/إيقاف، سجلات، متغيرات بيئة."""
import os, sys, json, shutil, secrets, subprocess, threading, collections
from pathlib import Path

BASE = Path(os.getenv("DATA_DIR", "./data")).resolve()
PROJECTS_DIR = BASE / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

IS_WIN = os.name == "nt"


class Project:
    def __init__(self, pid: str, name: str | None = None, entry: str = "main.py", auto_start: bool = False):
        self.pid = pid
        self.dir = PROJECTS_DIR / pid
        self.proc = None
        self.status = "stopped"   # stopped | running | error
        self.exit_code = None
        self.port = None
        self.name = name or pid
        self.entry = entry
        self.auto_start = bool(auto_start)
        self.logs = collections.deque(maxlen=2000)
        self.lock = threading.RLock()
        self._load_meta()

    # ---------- المسارات ----------
    @property
    def venv_python(self) -> Path:
        sub = "Scripts" if IS_WIN else "bin"
        exe = "python.exe" if IS_WIN else "python"
        return self.dir / "venv" / sub / exe

    @property
    def env_file(self) -> Path:
        return self.dir / ".env"

    @property
    def meta_file(self) -> Path:
        return self.dir / "meta.json"

    # ---------- بيانات المشروع الوصفية ----------
    def _load_meta(self):
        if self.meta_file.exists():
            try:
                data = json.loads(self.meta_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.name = data.get("name") or self.name
                    self.entry = data.get("entry") or self.entry
                    self.auto_start = bool(data.get("auto_start", self.auto_start))
            except Exception:
                pass

    def save_meta(self):
        with self.lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "id": self.pid,
                "name": self.name,
                "entry": self.entry,
                "auto_start": self.auto_start,
            }
            tmp_file = self.meta_file.with_suffix(".json.tmp")
            tmp_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_file.replace(self.meta_file)

    # ---------- متغيرات البيئة ----------
    def load_env(self) -> dict:
        env = {}
        if self.env_file.exists():
            for line in self.env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
        return env

    def build_env(self) -> dict:
        e = os.environ.copy()
        e.update(self.load_env())
        e["PORT"] = str(self.port or "")
        e["WEBHOOK_PATH"] = f"/webhook/{self.pid}"
        e["PYTHONUNBUFFERED"] = "1"
        return e

    # ---------- السجلات ----------
    def log(self, text: str):
        for ln in text.splitlines():
            self.logs.append(ln.rstrip())

    def _pump(self, stream):
        try:
            for raw in iter(stream.readline, ""):
                if raw:
                    self.log(raw)
        finally:
            stream.close()

    def _watch(self):
        proc_ref = self.proc
        if proc_ref is None:
            return
        code = proc_ref.wait()
        with self.lock:
            if self.proc is proc_ref:
                self.status = "error" if code not in (0, None) else "stopped"
                self.exit_code = code
                self.proc = None
                self.log(f"[ process exited with code {code} ]")

    # ---------- دورة الحياة ----------
    def ensure_venv(self):
        if not self.venv_python.exists():
            self.log("[ creating isolated virtual environment ... ]")
            subprocess.run(
                [sys.executable, "-m", "venv", str(self.dir / "venv")],
                capture_output=True, text=True, timeout=300,
            )

    def start(self, port: int, persist_auto_start: bool = True):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            self.ensure_venv()
            entry_path = self.dir / self.entry
            if not entry_path.exists():
                self.status = "error"
                self.log(f"[ entry file not found: {self.entry} ]")
                return
            if persist_auto_start:
                self.auto_start = True
                self.save_meta()
            self.port = port
            self.exit_code = None
            self.status = "running"
            self.proc = subprocess.Popen(
                [str(self.venv_python), self.entry],
                cwd=str(self.dir), env=self.build_env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            threading.Thread(target=self._pump, args=(self.proc.stdout,), daemon=True).start()
            threading.Thread(target=self._watch, daemon=True).start()
            self.log(f"[ started on internal port {port} ]")

    def stop(self, persist_auto_start: bool = True):
        with self.lock:
            if persist_auto_start:
                self.auto_start = False
                self.save_meta()
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.status = "stopped"
            self.proc = None

    def restart(self, port: int):
        self.stop(persist_auto_start=False)
        self.start(port, persist_auto_start=True)

    def delete(self):
        self.stop(persist_auto_start=False)
        shutil.rmtree(self.dir, ignore_errors=True)

    def info(self) -> dict:
        running = self.proc is not None and self.proc.poll() is None
        return {
            "id": self.pid,
            "name": self.name,
            "entry": self.entry,
            "auto_start": self.auto_start,
            "status": "running" if running else self.status,
            "exit_code": self.exit_code,
            "port": self.port,
            "webhook": f"/webhook/{self.pid}",
        }


class Manager:
    def __init__(self):
        self.projects: dict[str, Project] = {}
        self._load_all()

    def _load_all(self):
        """إعادة اكتشاف المشاريع من القرص بعد إعادة تشغيل اللوحة."""
        for d in sorted(PROJECTS_DIR.iterdir()):
            if d.is_dir():
                self.projects[d.name] = Project(d.name)

    def resume_autostart(self):
        """إعادة تشغيل المشاريع التي كانت مضبوطة على auto_start."""
        for pr in self.projects.values():
            if pr.auto_start:
                pr.log("[ auto-starting project after manager startup ... ]")
                pr.start(self.alloc_port(), persist_auto_start=False)

    def alloc_port(self) -> int:
        used = {p.port for p in self.projects.values() if p.port}
        port = 9001
        while port in used:
            port += 1
        return port

    def create(self, name: str, entry: str = "main.py") -> Project:
        pid = secrets.token_hex(4)
        pr = Project(pid, name=name, entry=entry, auto_start=False)
        pr.dir.mkdir(parents=True, exist_ok=True)
        pr.save_meta()
        self.projects[pid] = pr
        return pr

    def get(self, pid: str) -> Project:
        if pid not in self.projects:
            raise KeyError(pid)
        return self.projects[pid]


MANAGER = Manager()
