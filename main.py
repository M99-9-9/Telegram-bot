"""PyRunner — لوحة ويب لإدارة وتشغيل مشاريع بايثون وبوتات تليجرام عبر Webhook."""
import os, io, json, asyncio, secrets, zipfile
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Form, File, UploadFile, Depends, Cookie, HTTPException
from fastapi.responses import (
    HTMLResponse, JSONResponse, Response, StreamingResponse, RedirectResponse,
)

from auth import ADMIN_PASSWORD, create_token, verify_token
from manager import MANAGER, Project, _is_syncable_file

app = FastAPI(title="PyRunner")

TEMPLATES = Path(__file__).parent / "templates"
COOKIE_NAME = "session"


@app.on_event("startup")
async def on_startup():
    MANAGER.resume_autostart()


# ==================== المصادقة ====================
def require_auth(session: str | None = Cookie(default=None)):
    if not verify_token(session):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>تسجيل الدخول — PyRunner</title>
<style>
* {{
    box-sizing:border-box;margin:0;font-family:'Segoe UI',Tahoma,sans-serif
}}
body {{
    min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:#0f1420;color:#e8ecf4
}}
.card {{
    background:#1a2233;padding:36px;border-radius:14px;width:340px
}}
h1 {{
    font-size:20px;margin-bottom:20px;text-align:center
}}
input {{
    width:100%;padding:11px;border-radius:8px;border:1px solid #2a3550;
    background:#0b0f18;color:#e8ecf4;margin-bottom:12px
}}
button {{
    width:100%;padding:11px;border:0;border-radius:8px;background:#4f8cff;
    color:#fff;font-size:15px;cursor:pointer
}}
.err {{
    color:#e74c3c;font-size:13px;margin-bottom:10px;text-align:center
}}
</style></head><body>
<form class="card" method="post" action="/login">
<h1>🔐 PyRunner</h1>
{
    '<div class="err">كلمة المرور خاطئة</div>' if '' else ''
}
<input type="password" name="password" placeholder="كلمة المرور" required autofocus>
<button>دخول</button>
</form></body></html>"""


@app.post("/login")
async def login_post(password: str = Form(...)):
    if not ADMIN_PASSWORD:
        raise HTTPException(500, "لم يتم ضبط ADMIN_PASSWORD في متغيرات البيئة")
    if not secrets.compare_digest(password, ADMIN_PASSWORD):
        return RedirectResponse("/login?err=1", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(
        COOKIE_NAME, create_token(), httponly=True,
        samesite="lax", max_age=60 * 60 * 12
    )
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not verify_token(request.cookies.get(COOKIE_NAME)):
        return RedirectResponse("/login", status_code=303)
    return (TEMPLATES / "index.html").read_text(encoding="utf-8")


# ==================== المشاريع ====================

@app.get("/api/projects")
async def api_list(_: None = Depends(require_auth)):
    return [pr.info() for pr in MANAGER.projects.values()]


@app.post("/api/projects")
async def api_create(
    name: str = Form(...),
    entry: str = Form("main.py"),
    _: None = Depends(require_auth),
):
    clean_name = name.strip() or "project"
    clean_entry = entry.strip() or "main.py"
    pr = MANAGER.create(clean_name, clean_entry)
    entry_file = pr.dir / pr.entry
    entry_file.parent.mkdir(parents=True, exist_ok=True)
    default_code = '# مشروعك الأول\nprint("Hello from PyRunner!")\n'
    entry_file.write_text(default_code, encoding="utf-8")
    rel_entry = entry_file.relative_to(pr.dir).as_posix()
    if _is_syncable_file(rel_entry, entry_file):
        pr.sync_file_to_db(rel_entry, default_code)
    return pr.info()


@app.post("/api/projects/{pid}/start")
async def api_start(pid: str, _: None = Depends(require_auth)):
    pr = MANAGER.get(pid)
    pr.start(MANAGER.alloc_port())
    return pr.info()


@app.post("/api/projects/{pid}/stop")
async def api_stop(pid: str, _: None = Depends(require_auth)):
    MANAGER.get(pid).stop()
    return MANAGER.get(pid).info()


@app.post("/api/projects/{pid}/restart")
async def api_restart(pid: str, _: None = Depends(require_auth)):
    pr = MANAGER.get(pid)
    pr.restart(MANAGER.alloc_port())
    return pr.info()


@app.delete("/api/projects/{pid}")
async def api_delete(pid: str, _: None = Depends(require_auth)):
    MANAGER.get(pid).delete()
    del MANAGER.projects[pid]
    return {"ok": True}


# ==================== الملفات ====================

def safe_path(pr: Project, path: str) -> Path:
    f = (pr.dir / path).resolve()
    if not str(f).startswith(str(pr.dir.resolve())) or "venv" in f.parts:
        raise HTTPException(400, "مسار غير صالح")
    return f


@app.get("/api/projects/{pid}/files")
async def files_list(pid: str, _: None = Depends(require_auth)):
    pr = MANAGER.get(pid)
    out = []
    for f in pr.dir.rglob("*"):
        if "venv" in f.parts or ".git" in f.parts:
            continue
        out.append({"path": f.relative_to(pr.dir).as_posix(), "is_dir": f.is_dir()})
    return sorted(out, key=lambda x: x["path"])


@app.get("/api/projects/{pid}/file")
async def file_read(pid: str, path: str, _: None = Depends(require_auth)):
    f = safe_path(MANAGER.get(pid), path)
    if not f.is_file():
        raise HTTPException(404, "الملف غير موجود")
    return {"content": f.read_text(encoding="utf-8", errors="replace")}


@app.post("/api/projects/{pid}/file")
async def file_write(
    pid: str,
    path: str = Form(...),
    content: str = Form(...),
    _: None = Depends(require_auth),
):
    pr = MANAGER.get(pid)
    f = safe_path(pr, path)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content, encoding="utf-8")
    rel = f.relative_to(pr.dir).as_posix()
    if _is_syncable_file(rel, f):
        pr.sync_file_to_db(rel, content)
    return {"ok": True}


@app.post("/api/projects/{pid}/newfile")
async def file_new(pid: str, path: str = Form(...), _: None = Depends(require_auth)):
    pr = MANAGER.get(pid)
    f = safe_path(pr, path)
    if f.exists():
        raise HTTPException(400, "الملف موجود مسبقاً")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.touch()
    rel = f.relative_to(pr.dir).as_posix()
    if _is_syncable_file(rel, f):
        pr.sync_file_to_db(rel, "")
    return {"ok": True}


@app.post("/api/projects/{pid}/upload")
async def upload_zip(
    pid: str,
    file: UploadFile = File(...),
    _: None = Depends(require_auth),
):
    """رفع ملف مضغوط ZIP واستخراجه داخل مجلد المشروع."""
    pr = MANAGER.get(pid)
    zf = zipfile.ZipFile(io.BytesIO(await file.read()))
    count = 0
    for m in zf.namelist():
        if m.startswith("__MACOSX") or "/." in m:
            continue
        dest = (pr.dir / m).resolve()
        if not str(dest).startswith(str(pr.dir.resolve())) or "venv" in dest.parts:
            continue
        if m.endswith("/"):
            dest.mkdir(parents=True, exist_ok=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(m))
        count += 1
    pr.sync_all_files_to_db()
    return {"ok": True, "extracted": count}


# ==================== متغيرات البيئة ====================

@app.get("/api/projects/{pid}/env")
async def env_get(pid: str, _: None = Depends(require_auth)):
    return MANAGER.get(pid).load_env()


@app.post("/api/projects/{pid}/env")
async def env_set(pid: str, content: str = Form(...), _: None = Depends(require_auth)):
    pr = MANAGER.get(pid)
    pr.env_file.write_text(content, encoding="utf-8")
    pr.sync_file_to_db(".env", content)
    return {"ok": True}


# ==================== المكاتب (pip) ====================

@app.post("/api/projects/{pid}/install")
async def packages_install(
    pid: str,
    pkgs: str = Form(...),
    _: None = Depends(require_auth),
):
    pr = MANAGER.get(pid)
    pr.ensure_venv()
    pip_exe = "pip.exe" if os.name == "nt" else "pip"
    pip = str(pr.venv_python.parent / pip_exe)
    pr.log(f"$ pip install {pkgs}")
    proc = await asyncio.create_subprocess_exec(
        pip, "install", *pkgs.split(), cwd=str(pr.dir),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    async for line in proc.stdout:
        pr.log(line.decode(errors="replace"))
    await proc.wait()
    ok = proc.returncode == 0
    pr.log(f"[ pip finished with code {proc.returncode} ]")

    # حفظ تلقائي في requirements.txt
    req = pr.dir / "requirements.txt"
    existing = req.read_text().split() if req.exists() else []
    merged = sorted(set(existing) | {p.strip() for p in pkgs.split()})
    req_text = "\n".join(merged) + "\n"
    req.write_text(req_text, encoding="utf-8")
    pr.sync_file_to_db("requirements.txt", req_text)
    return {"ok": ok, "requirements": merged}


@app.get("/api/projects/{pid}/packages")
async def packages_list(pid: str, _: None = Depends(require_auth)):
    pr = MANAGER.get(pid)
    pip_exe = "pip.exe" if os.name == "nt" else "pip"
    pip = str(pr.venv_python.parent / pip_exe)
    if not Path(pip).exists():
        return []
    proc = await asyncio.create_subprocess_exec(
        pip, "list", "--format=freeze", cwd=str(pr.dir),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return [ln.strip() for ln in out.decode().splitlines() if ln.strip()]


# ==================== السجلات المباشرة (SSE) ====================

@app.get("/api/projects/{pid}/logs")
async def logs_stream(
    pid: str,
    request: Request,
    since: int = 0,
    _: None = Depends(require_auth),
):
    pr = MANAGER.get(pid)

    async def gen():
        pos = since
        while True:
            if await request.is_disconnected():
                break
            while pos < len(pr.logs):
                yield f"data: {json.dumps({'i': pos, 't': pr.logs[pos]})}\n\n"
                pos += 1
            yield ": ping\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.delete("/api/projects/{pid}/logs")
async def logs_clear(pid: str, _: None = Depends(require_auth)):
    MANAGER.get(pid).logs.clear()
    return {"ok": True}


# ==================== Webhook تليجرام ====================

@app.api_route("/webhook/{pid}/{rest:path}", methods=["GET", "POST"])
@app.api_route("/webhook/{pid}", methods=["GET", "POST"])
async def telegram_webhook(pid: str, request: Request, rest: str = ""):
    """يستقبل تحديثات تليجرام ويحوّلها داخلياً للبوت على منفذه المحلي."""
    pr = MANAGER.projects.get(pid)
    if not pr or pr.status != "running" or not pr.port:
        return JSONResponse({"ok": False, "error": "project not running"}, status_code=503)
    url = f"http://127.0.0.1:{pr.port}{request.url.path}"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.request(
                request.method, url, content=await request.body(),
                headers={"Content-Type": request.headers.get("content-type", "application/json")},
            )
        return Response(
            r.content, status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json")
        )
    except httpx.ConnectError:
        return JSONResponse({"ok": False, "error": "bot unreachable"}, status_code=502)


@app.post("/api/projects/{pid}/set-webhook")
async def set_webhook(
    pid: str,
    bot_token: str = Form(...),
    base_url: str = Form(...),
    _: None = Depends(require_auth),
):
    """يسجّل الـ Webhook لدى تليجرام تلقائياً — بدون أي نفق."""
    pr = MANAGER.get(pid)
    hook_url = f"{base_url.rstrip('/')}/webhook/{pid}"
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(
            f"https://api.telegram.org/bot{bot_token}/setWebhook",
            params={"url": hook_url},
        )
    data = r.json()
    pr.log(f"[ setWebhook -> {hook_url} : {data.get('description')} ]")
    return data


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
