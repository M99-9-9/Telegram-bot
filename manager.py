"""إدارة المشاريع: venv معزول لكل مشروع، تشغيل/إيقاف، سجلات، متغيرات بيئة، ومزامنة قاعدة بيانات."""
import os, sys, json, shutil, secrets, subprocess, threading, collections
from pathlib import Path

try:
    import psycopg
except ImportError:
    psycopg = None

BASE = Path(os.getenv("DATA_DIR", "./data")).resolve()
PROJECTS_DIR = BASE / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
IS_WIN = os.name == "nt"

TEXT_EXTENSIONS = {
    ".py", ".txt", ".md", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".env", ".sh", ".bat", ".ps1", ".html", ".css", ".js", ".ts", ".sql",
    ".csv", ".log", ".xml", ".conf",
}
SKIP_DIRS = {"venv", ".git", "__pycache__", ".pytest_cache", ".mypy_cache"}


def _is_syncable_file(rel_path: str, file_path: Path) -> bool:
    parts = set(Path(rel_path).parts)
    if parts & SKIP_DIRS:
        return False
    if file_path.name == "meta.json" or file_path.name.endswith(".tmp"):
        return False
    if file_path.name in {".env", "requirements.txt", "Dockerfile"}:
        return True
    return file_path.suffix.lower() in TEXT_EXTENSIONS


class DBStore:
    """مخزن خارجي اختياري عبر PostgreSQL لحفظ واستعادة المشاريع وملفاتها."""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self.enabled = bool(dsn and psycopg is not None)
        self._lock = threading.RLock()
        if self.enabled:
            self._init_schema()

    def _connect(self):
        return psycopg.connect(self.dsn, autocommit=True)

    def _init_schema(self):
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS pyrunner_projects (
                            pid TEXT PRIMARY KEY,
                            name TEXT NOT NULL,
                            entry TEXT NOT NULL DEFAULT 'main.py',
                            auto_start BOOLEAN NOT NULL DEFAULT FALSE,
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        );
                        CREATE TABLE IF NOT EXISTS pyrunner_files (
                            pid TEXT NOT NULL REFERENCES pyrunner_projects(pid) ON DELETE CASCADE,
                            rel_path TEXT NOT NULL,
                            content TEXT NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            PRIMARY KEY (pid, rel_path)
                        );
                        """
                    )
            except Exception as e:
                print(f"[DBStore] init schema error: {e}")

    def upsert_project(self, pid: str, name: str, entry: str, auto_start: bool):
        if not self.enabled:
            return
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO pyrunner_projects (pid, name, entry, auto_start, updated_at)
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (pid) DO UPDATE SET
                            name = EXCLUDED.name,
                            entry = EXCLUDED.entry,
                            auto_start = EXCLUDED.auto_start,
                            updated_at = NOW();
                        """,
                        (pid, name, entry, bool(auto_start)),
                    )
            except Exception as e:
                print(f"[DBStore] upsert_project error ({pid}): {e}")

    def upsert_file(self, pid: str, rel_path: str, content: str):
        if not self.enabled:
            return
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO pyrunner_files (pid, rel_path, content, updated_at)
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (pid, rel_path) DO UPDATE SET
                            content = EXCLUDED.content,
                            updated_at = NOW();
                        """,
                        (pid, rel_path, content),
                    )
            except Exception as e:
                print(f"[DBStore] upsert_file error ({pid}/{rel_path}): {e}")

    def delete_project(self, pid: str):
        if not self.enabled:
            return
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute("DELETE FROM pyrunner_projects WHERE pid = %s;", (pid,))
            except Exception as e:
                print(f"[DBStore] delete_project error ({pid}): {e}")

    def fetch_all(self) -> dict[str, dict]:
        """يعيد قاموساً بكل المشاريع وملفاتها من قاعدة البيانات."""
        if not self.enabled:
            return {}
        result: dict[str, dict] = {}
        with self._lock:
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        "SELECT pid, name, entry, auto_start FROM pyrunner_projects ORDER BY pid ASC;"
                    ).fetchall()
                    for pid, name, entry, auto_start in rows:
                        result[pid] = {
                            "pid": pid,
                            "name": name,
                            "entry": entry,
                            "auto_start": bool(auto_start),
                            "files": {},
                        }
                    frows = conn.execute(
                        "SELECT pid, rel_path, content FROM pyrunner_files;"
                    ).fetchall()
                    for pid, rel_path, content in frows:
                        if pid in result:
                            result[pid]["files"][rel_path] = content
            except Exception as e:
                print(f"[DBStore] fetch_all error: {e}")
        return result


DB = DBStore(DATABASE_URL)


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

    def save_meta(self, sync_db: bool = True):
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
            if sync_db:
                DB.upsert_project(self.pid, self.name, self.entry, self.auto_start)

    def sync_file_to_db(self, rel_path: str, content: str):
        DB.upsert_project(self.pid, self.name, self.entry, self.auto_start)
        DB.upsert_file(self.pid, rel_path, content)

    def sync_all_files_to_db(self):
        if not DB.enabled or not self.dir.exists():
            return
        DB.upsert_project(self.pid, self.name, self.entry, self.auto_start)
        for f in self.dir.rglob("*"):
            if not f.is_file():
                continue
            rel = f.relative_to(self.dir).as_posix()
            if _is_syncable_file(rel, f):
                try:
                    DB.upsert_file(self.pid, rel, f.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    pass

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
                self.save_meta(sync_db=True)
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
                self.save_meta(sync_db=True)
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
        DB.delete_project(self.pid)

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

    def restore_from_db(self):
        """استعادة المشاريع وملفاتها من قاعدة البيانات الخارجية إلى القرص عند الحاجة."""
        if not DB.enabled:
            return
        remote_projects = DB.fetch_all()
        for pid, pdata in remote_projects.items():
            pdir = PROJECTS_DIR / pid
            pdir.mkdir(parents=True, exist_ok=True)
            pr = self.projects.get(pid)
            if pr is None:
                pr = Project(
                    pid,
                    name=pdata["name"],
                    entry=pdata["entry"],
                    auto_start=pdata["auto_start"],
                )
                self.projects[pid] = pr
            else:
                pr.name = pdata["name"] or pr.name
                pr.entry = pdata["entry"] or pr.entry
                pr.auto_start = bool(pdata["auto_start"])

            for rel_path, content in pdata.get("files", {}).items():
                dest = (pdir / rel_path).resolve()
                if not str(dest).startswith(str(pdir.resolve())) or "venv" in dest.parts:
                    continue
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8")

            pr.save_meta(sync_db=False)

    def _load_all(self):
        """إعادة اكتشاف المشاريع من القرص ثم استعادة أي بيانات مفقودة من قاعدة البيانات."""
        for d in sorted(PROJECTS_DIR.iterdir()):
            if d.is_dir():
                self.projects[d.name] = Project(d.name)
        self.restore_from_db()

    def resume_autostart(self):
        """إعادة تشغيل المشاريع التي كانت مضبوطة على auto_start."""
        self.restore_from_db()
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
        pr.save_meta(sync_db=True)
        self.projects[pid] = pr
        return pr

    def get(self, pid: str) -> Project:
        if pid not in self.projects:
            raise KeyError(pid)
        return self.projects[pid]


MANAGER = Manager()
