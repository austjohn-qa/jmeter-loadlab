"""LoadLab - run JMeter step-load tests, watch them live and browse the HTML reports.

One run at a time. Each run is a list of steps (users per step); every step is a
separate JMeter non-GUI run with its own .jtl and HTML report, followed by a
combined report with one row per step.
"""
import csv
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

# ---------------------------------------------------------------- settings
DATA = Path(os.environ.get("DATA_DIR", "/data"))
PLANS, DATAFILES, RUNS = DATA / "plans", DATA / "datafiles", DATA / "runs"
for d in (PLANS, DATAFILES, RUNS):
    d.mkdir(parents=True, exist_ok=True)
STATIC = Path(__file__).parent / "static"

JMETER_HOME = Path(os.environ.get("JMETER_HOME", "/opt/jmeter"))
JMETER = str(JMETER_HOME / "bin" / "jmeter")
JMETER_HEAP = os.environ.get("JMETER_HEAP", "-Xms1g -Xmx4g -XX:MaxMetaspaceSize=256m")
# Cache DNS answers and never cache failures: avoids the UnknownHostException storm
# seen when thousands of threads resolve the host at once.
JMETER_JVM_ARGS = os.environ.get(
    "JMETER_JVM_ARGS", "-Xss256k -Dsun.net.inetaddr.ttl=300 -Dsun.net.inetaddr.negative.ttl=0")
MAX_USERS = int(os.environ.get("MAX_USERS_PER_STEP", "3000"))
CONFIRM_THRESHOLD = int(os.environ.get("CONFIRM_THRESHOLD_REQUESTS", "100"))
CONFIRM_WORD = "SEND SMS"

VERIFY_BASE_URL = os.environ.get("VERIFY_BASE_URL", "").rstrip("/")
VERIFY_HOST = os.environ.get("VERIFY_HOST_HEADER", "")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
VERIFY_INSECURE = os.environ.get("VERIFY_INSECURE_TLS", "0") == "1"
VERIFY_TZ = ZoneInfo(os.environ.get("VERIFY_TZ", "Africa/Nairobi"))
VERIFY_DOCTYPES = [d.strip() for d in os.environ.get(
    "VERIFY_DOCTYPES", "Visit Consent,OTP Records,SMS Log").split(",") if d.strip()]

APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
if not APP_USER or len(APP_PASSWORD) < 12:
    raise SystemExit("Set APP_USER and APP_PASSWORD (12+ characters) in the environment")

NAME_RE = re.compile(r"^[A-Za-z0-9 ._()-]{1,120}$")
PROP_RE = re.compile(r"^[A-Za-z0-9_.]{1,80}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

# ---------------------------------------------------------------- auth
security = HTTPBasic()


def auth(c: HTTPBasicCredentials = Depends(security)):
    ok_u = secrets.compare_digest(c.username.encode(), APP_USER.encode())
    ok_p = secrets.compare_digest(c.password.encode(), APP_PASSWORD.encode())
    if not (ok_u and ok_p):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})


app = FastAPI(title="LoadLab", dependencies=[Depends(auth)], docs_url=None, redoc_url=None)

# ---------------------------------------------------------------- helpers


def now() -> float:
    return time.time()


def safe_name(name: str) -> str:
    name = os.path.basename(name or "")
    if not NAME_RE.match(name) or name.startswith("."):
        raise HTTPException(400, f"Invalid file name: {name!r}")
    return name


def run_dir(run_id: str) -> Path:
    if not RUN_ID_RE.match(run_id or ""):
        raise HTTPException(400, "Invalid run id")
    d = RUNS / run_id
    if not d.is_dir():
        raise HTTPException(404, "Run not found")
    return d


def write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    tmp.replace(path)


def pct(sorted_vals: List[int], p: float) -> Optional[int]:
    if not sorted_vals:
        return None
    k = min(len(sorted_vals) - 1, max(0, int(round(p / 100 * (len(sorted_vals) - 1)))))
    return sorted_vals[k]


# ---------------------------------------------------------------- jtl reading


class JtlTail:
    """Incrementally reads a growing CSV .jtl file."""

    def __init__(self, path: Path):
        self.path, self.offset, self.header, self.rows, self.buf = path, 0, None, [], b""

    def poll(self):
        if not self.path.exists():
            return self.rows
        with open(self.path, "rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read()
            self.offset = fh.tell()
        data = self.buf + chunk
        cut = data.rfind(b"\n")
        if cut < 0:
            self.buf = data
            return self.rows
        self.buf = data[cut + 1:]
        lines = data[: cut + 1].decode("utf-8", "replace").splitlines()
        for row in csv.reader(lines):
            if not row:
                continue
            if self.header is None:
                self.header = row
                continue
            if len(row) != len(self.header):
                continue
            r = dict(zip(self.header, row))
            try:
                self.rows.append((int(r["timeStamp"]), int(r["elapsed"]), r["label"],
                                  r["responseCode"], r.get("success") == "true",
                                  (r.get("failureMessage") or r.get("responseMessage") or "")[:120],
                                  int(r.get("allThreads") or 0)))
            except (KeyError, ValueError):
                continue
        return self.rows


_tails: Dict[str, JtlTail] = {}


def jtl_rows(path: Path):
    key = str(path)
    t = _tails.get(key)
    if t is None or (path.exists() and path.stat().st_size < t.offset):
        t = _tails[key] = JtlTail(path)
    return t.poll()


def summarize(rows, label_re: Optional[re.Pattern] = None) -> dict:
    rows = [r for r in rows if label_re is None or label_re.match(r[2])]
    if not rows:
        return {"requests": 0}
    t_all = sorted(r[1] for r in rows)
    t_ok = sorted(r[1] for r in rows if r[4])
    start = min(r[0] for r in rows)
    end = max(r[0] + r[1] for r in rows)
    dur = max(1.0, (end - start) / 1000)
    codes = Counter(r[3] for r in rows)
    fails = Counter((r[3], r[5]) for r in rows if not r[4])
    return {
        "requests": len(rows), "ok": len(t_ok),
        "error_pct": round(100 * (1 - len(t_ok) / len(rows)), 2),
        "duration_s": round(dur, 1),
        "throughput": round(len(rows) / dur, 2), "ok_throughput": round(len(t_ok) / dur, 2),
        "all_ms": {k: pct(t_all, p) for k, p in (("p50", 50), ("p90", 90), ("p95", 95), ("p99", 99))} | {"max": t_all[-1]},
        "ok_ms": {k: pct(t_ok, p) for k, p in (("p50", 50), ("p90", 90), ("p95", 95), ("p99", 99))},
        "peak_threads": max(r[6] for r in rows),
        "codes": codes.most_common(10),
        "top_errors": [[c, m, n] for (c, m), n in fails.most_common(8)],
    }


def window(rows, seconds=30):
    if not rows:
        return {}
    last = max(r[0] + r[1] for r in rows)
    recent = [r for r in rows if r[0] + r[1] >= last - seconds * 1000]
    s = summarize(recent)
    s["throughput"] = round(len(recent) / seconds, 2)
    s["ok_throughput"] = round(sum(1 for r in recent if r[4]) / seconds, 2)
    s["threads"] = recent[-1][6] if recent else 0
    return s


# ---------------------------------------------------------------- plans


P_RE = re.compile(r"\$\{__P\(([A-Za-z0-9_.]+),([^)]*)\)\}")


def plan_props(plan: str) -> dict:
    path = PLANS / safe_name(plan)
    if not path.exists():
        raise HTTPException(404, "Plan not found")
    defaults = {}
    for k, v in P_RE.findall(path.read_text(encoding="utf-8", errors="replace")):
        defaults.setdefault(k, v)
    sidecar = {}
    side = path.with_suffix(".properties")
    if side.exists():
        for line in side.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                sidecar[k.strip()] = v.strip()
    return {"plan_defaults": defaults, "sidecar": sidecar,
            "sidecar_file": side.name if side.exists() else None}


def headless_copy(src: Path, dst: Path) -> None:
    """Copy the plan with every listener disabled: results go to the -l file only."""
    s = src.read_text(encoding="utf-8")

    def off(m):
        tag = m.group(0)
        if 'enabled="' in tag:
            return re.sub(r'enabled="[^"]*"', 'enabled="false"', tag)
        return tag[:-1] + ' enabled="false">'

    dst.write_text(re.sub(r"<ResultCollector\b[^>]*>", off, s), encoding="utf-8")


# ---------------------------------------------------------------- runs


class RunReq(BaseModel):
    plan: str
    steps: List[int] = Field(..., min_length=1, max_length=20)
    ramp_seconds: int = Field(60, ge=1, le=3600)
    hold_seconds: int = Field(180, ge=1, le=7200)
    cooldown_seconds: int = Field(60, ge=0, le=1800)
    think_min_ms: int = Field(1000, ge=0, le=60000)
    think_range_ms: int = Field(2000, ge=0, le=60000)
    expected_response_s: float = Field(2.0, gt=0, le=120)
    props: Dict[str, str] = {}
    users_prop: str = "USERS"
    ramp_prop: str = "RAMP_SECONDS"
    hold_prop: str = "HOLD_SECONDS"
    think_min_prop: str = "THINK_MIN_MS"
    think_range_prop: str = "THINK_RANGE_MS"
    report_filter: str = "^[^_].*"
    note: str = Field("", max_length=500)
    confirm: str = ""


def estimate(r: RunReq) -> int:
    cycle = r.think_min_ms / 1000 + r.think_range_ms / 2000 + r.expected_response_s
    return sum(int(u * (r.hold_seconds + r.ramp_seconds / 2) / cycle) for u in r.steps)


def validate(r: RunReq) -> None:
    safe_name(r.plan)
    if not (PLANS / r.plan).exists() or not r.plan.endswith(".jmx"):
        raise HTTPException(400, "Plan not found")
    if any(u < 1 or u > MAX_USERS for u in r.steps):
        raise HTTPException(400, f"Users per step must be 1..{MAX_USERS}")
    names = [r.users_prop, r.ramp_prop, r.hold_prop, r.think_min_prop, r.think_range_prop, *r.props]
    if any(not PROP_RE.match(n) for n in names):
        raise HTTPException(400, "Invalid property name")
    if any(("\n" in v or "\r" in v or len(v) > 2000) for v in r.props.values()):
        raise HTTPException(400, "Invalid property value")
    try:
        re.compile(r.report_filter)
    except re.error:
        raise HTTPException(400, "Invalid report filter regex")


CUR = {"id": None, "proc": None, "stop": False}
LOCK = threading.Lock()


def load_run(run_id: str) -> dict:
    d = run_dir(run_id)
    f = d / "run.json"
    if f.exists():
        return json.loads(f.read_text())
    return import_run(d)


def save_run(run: dict) -> None:
    write_json(RUNS / run["id"] / "run.json", run)


def import_run(d: Path) -> dict:
    """Build run.json for a results folder copied in from elsewhere (step_NNNN.jtl files)."""
    steps = []
    for jtl in sorted(d.glob("step_*.jtl")):
        m = re.match(r"step_(\d+)\.jtl", jtl.name)
        if not m:
            continue
        rows = JtlTail(jtl).poll()
        summ = summarize(rows, re.compile(r"^[^_].*"))
        t0 = min((x[0] for x in rows), default=0) / 1000
        t1 = max((x[0] + x[1] for x in rows), default=0) / 1000
        steps.append({"users": int(m.group(1)), "status": "done", "started": t0, "finished": t1,
                      "summary": summ, "tag": m.group(1)})
    run = {"id": d.name, "plan": "(imported)", "status": "imported", "note": "Imported results folder",
           "created": min((s["started"] for s in steps), default=d.stat().st_mtime),
           "steps": [s["users"] for s in steps], "step_results": steps,
           "combined_report": (d / "report_all_steps" / "index.html").exists()}
    save_run(run)
    return run


def proc_env() -> dict:
    env = dict(os.environ)
    env["HEAP"] = JMETER_HEAP
    env["JVM_ARGS"] = JMETER_JVM_ARGS
    for k in ("APP_PASSWORD", "VERIFY_TOKEN"):  # never hand secrets to JMeter
        env.pop(k, None)
    return env


def send_stop(cmd: str = "StopTestNow") -> None:
    """JMeter non-GUI listens on UDP 4445 (or the next free port up to 4455) for stop commands."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for port in range(4445, 4456):
            s.sendto(cmd.encode(), ("127.0.0.1", port))


def wait_proc(proc: subprocess.Popen) -> int:
    stop_sent = None
    while proc.poll() is None:
        time.sleep(1)
        if CUR["stop"] and stop_sent is None:
            stop_sent = now()
            send_stop()
        if stop_sent and now() - stop_sent > 90:  # still alive: force it
            os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode


def execute(run: dict) -> None:
    rid = run["id"]
    d = RUNS / rid
    r = RunReq(**run["request"])
    plan_copy = d / ("headless_" + r.plan)
    headless_copy(PLANS / r.plan, plan_copy)
    sidecar = (PLANS / r.plan).with_suffix(".properties")
    label_re = re.compile(r.report_filter)
    run["status"] = "running"
    run["started"] = now()
    save_run(run)
    try:
        for i, users in enumerate(r.steps):
            if CUR["stop"]:
                break
            tag = f"{users:04d}"
            if any(s["tag"] == tag for s in run["step_results"]):
                tag = f"{users:04d}_{i}"
            step = {"users": users, "tag": tag, "status": "running", "started": now()}
            run["step_results"].append(step)
            run["current_step"] = i
            save_run(run)
            cmd = [JMETER, "-n", "-t", str(plan_copy),
                   "-l", str(d / f"step_{tag}.jtl"), "-j", str(d / f"step_{tag}.log"),
                   "-e", "-o", str(d / f"report_step_{tag}"),
                   f"-Jjmeter.reportgenerator.sample_filter={r.report_filter}",
                   "-Jsummariser.interval=10"]
            if sidecar.exists():
                # {DATA_DIR} in the sidecar becomes the real data folder (Docker: /data, local: ./data)
                resolved = d / ("resolved_" + sidecar.name)
                resolved.write_text(sidecar.read_text().replace("{DATA_DIR}", str(DATA)))
                cmd += ["-q", str(resolved)]
            props = {k: v.replace("{DATA_DIR}", str(DATA)) for k, v in r.props.items()}
            props.update({r.users_prop: str(users), r.ramp_prop: str(r.ramp_seconds),
                          r.hold_prop: str(r.hold_seconds), r.think_min_prop: str(r.think_min_ms),
                          r.think_range_prop: str(r.think_range_ms)})
            cmd += [f"-J{k}={v}" for k, v in props.items()]
            with open(d / "console.log", "a") as con:
                con.write(f"\n=== {datetime.now().strftime('%H:%M:%S')} step {i + 1}/{len(r.steps)}: "
                          f"{users} users, ramp {r.ramp_seconds}s, hold {r.hold_seconds}s\n")
                con.flush()
                proc = subprocess.Popen(cmd, cwd=d, env=proc_env(), stdout=con,
                                        stderr=subprocess.STDOUT, start_new_session=True)
                CUR["proc"] = proc
                rc = wait_proc(proc)
            CUR["proc"] = None
            step["finished"] = now()
            step["exit_code"] = rc
            step["status"] = "stopped" if CUR["stop"] else ("done" if rc == 0 else "failed")
            step["summary"] = summarize(jtl_rows(d / f"step_{tag}.jtl"), label_re)
            step["report"] = (d / f"report_step_{tag}" / "index.html").exists()
            save_run(run)
            if i < len(r.steps) - 1 and not CUR["stop"]:
                run["cooling_until"] = now() + r.cooldown_seconds
                save_run(run)
                while now() < run["cooling_until"] and not CUR["stop"]:
                    time.sleep(1)
                run.pop("cooling_until", None)
        combined_report(run, label_re)
        run["status"] = "stopped" if CUR["stop"] else "done"
    except Exception as e:  # keep the app alive, record the failure
        run["status"] = "failed"
        run["error"] = str(e)[:500]
    finally:
        run["finished"] = now()
        run.pop("current_step", None)
        save_run(run)
        with LOCK:
            CUR.update(id=None, proc=None, stop=False)


def combined_report(run: dict, label_re: re.Pattern) -> None:
    d = RUNS / run["id"]
    header, rows = None, []
    for s in run["step_results"]:
        f = d / f"step_{s['tag']}.jtl"
        if not f.exists():
            continue
        with open(f, newline="") as fh:
            rd = csv.reader(fh)
            h = next(rd, None)
            if not h:
                continue
            header = header or h
            li = h.index("label")
            for row in rd:
                if len(row) == len(h) and label_re.match(row[li]):
                    row[li] = f"{row[li]} @ {s['users']:04d} users"
                    rows.append(row)
    if not rows:
        return
    rows.sort(key=lambda x: int(x[0]))
    merged = d / "all_steps.jtl"
    with open(merged, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    out = d / "report_all_steps"
    shutil.rmtree(out, ignore_errors=True)
    with open(d / "console.log", "a") as con:
        con.write("\n=== building combined report\n")
        con.flush()
        subprocess.run([JMETER, "-g", str(merged), "-o", str(out)], cwd=d, env=proc_env(),
                       stdout=con, stderr=subprocess.STDOUT, timeout=1800)
    run["combined_report"] = (out / "index.html").exists()


# ---------------------------------------------------------------- read-only record checks


def frappe_get(doctype: str, params: dict):
    q = urllib.parse.urlencode({k: json.dumps(v) if not isinstance(v, str) else v for k, v in params.items()})
    url = f"{VERIFY_BASE_URL}/api/resource/{urllib.parse.quote(doctype)}?{q}"
    req = urllib.request.Request(url, method="GET", headers={"Authorization": f"token {VERIFY_TOKEN}",
                                                             "Accept": "application/json"})
    if VERIFY_HOST:
        req.add_header("Host", VERIFY_HOST)
    ctx = ssl._create_unverified_context() if VERIFY_INSECURE else ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
        return json.loads(resp.read().decode())["data"]


def server_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(VERIFY_TZ).strftime("%Y-%m-%d %H:%M:%S")


def verify(run: dict) -> dict:
    out = {"checked_at": now(), "windows": [], "error_log": [], "errors": []}
    for s in run.get("step_results", []):
        if not s.get("started"):
            continue
        a, b = server_time(s["started"]), server_time(s.get("finished") or now())
        w = {"users": s["users"], "from": a, "to": b, "counts": {}}
        for dt in VERIFY_DOCTYPES:
            try:
                data = frappe_get(dt, {"fields": ["count(name) as c"],
                                       "filters": [["creation", ">=", a], ["creation", "<", b]]})
                w["counts"][dt] = data[0]["c"] if data else 0
            except Exception as e:
                w["counts"][dt] = None
                out["errors"].append(f"{dt}: {str(e)[:150]}")
        out["windows"].append(w)
    if run.get("started"):
        a = server_time(run["started"])
        b = server_time((run.get("finished") or now()) + 300)
        try:
            out["error_log"] = frappe_get("Error Log", {
                "fields": ["method", "count(name) as c", "min(creation) as first", "max(creation) as last"],
                "filters": [["creation", ">=", a], ["creation", "<", b]],
                "group_by": "method", "order_by": "c desc", "limit_page_length": 20})
        except Exception as e:
            out["errors"].append(f"Error Log: {str(e)[:150]}")
    out["errors"] = sorted(set(out["errors"]))
    return out


# ---------------------------------------------------------------- startup: mark interrupted runs
for f in RUNS.glob("*/run.json"):
    try:
        r0 = json.loads(f.read_text())
        if r0.get("status") in ("running", "queued", "stopping"):
            r0["status"] = "interrupted"
            write_json(f, r0)
    except Exception:
        pass

# ---------------------------------------------------------------- API


@app.get("/api/config")
def api_config():
    return {"max_users_per_step": MAX_USERS, "confirm_threshold": CONFIRM_THRESHOLD,
            "confirm_word": CONFIRM_WORD, "verify_enabled": bool(VERIFY_BASE_URL and VERIFY_TOKEN),
            "verify_doctypes": VERIFY_DOCTYPES, "running": CUR["id"]}


@app.get("/api/files")
def api_files():
    def ls(p):
        return [{"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime}
                for f in sorted(p.iterdir()) if f.is_file() and not f.name.startswith(".")]
    return {"plans": ls(PLANS), "datafiles": ls(DATAFILES), "datafiles_dir": str(DATAFILES)}


@app.post("/api/files/{kind}")
async def api_upload(kind: str, file: UploadFile = File(...)):
    allowed = {"plans": (PLANS, (".jmx", ".properties")), "datafiles": (DATAFILES, (".csv", ".txt", ".json"))}
    if kind not in allowed:
        raise HTTPException(404)
    folder, exts = allowed[kind]
    name = safe_name(file.filename)
    if not name.lower().endswith(exts):
        raise HTTPException(400, f"Allowed: {', '.join(exts)}")
    data = await file.read()
    if len(data) > 200 * 1024 * 1024:
        raise HTTPException(413, "File too large")
    (folder / name).write_bytes(data)
    return {"saved": name}


@app.get("/api/files/{kind}/{name}")
def api_download(kind: str, name: str):
    folder = {"plans": PLANS, "datafiles": DATAFILES}.get(kind)
    if not folder:
        raise HTTPException(404)
    f = folder / safe_name(name)
    if not f.exists():
        raise HTTPException(404)
    return FileResponse(f, filename=f.name)


@app.get("/api/plans/{name}/props")
def api_plan_props(name: str):
    return plan_props(name)


@app.post("/api/estimate")
def api_estimate(r: RunReq):
    est = estimate(r)
    return {"estimated_requests": est, "needs_confirm": est > CONFIRM_THRESHOLD}


@app.post("/api/runs")
def api_start(r: RunReq):
    validate(r)
    est = estimate(r)
    if est > CONFIRM_THRESHOLD and r.confirm.strip().upper() != CONFIRM_WORD:
        raise HTTPException(400, f"About {est} requests (each may send an SMS). Type {CONFIRM_WORD} to confirm.")
    with LOCK:
        if CUR["id"]:
            raise HTTPException(409, f"Run {CUR['id']} is still running")
        rid = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        (RUNS / rid).mkdir()
        req = r.model_dump()
        req["confirm"] = ""
        run = {"id": rid, "plan": r.plan, "status": "queued", "note": r.note, "created": now(),
               "steps": r.steps, "estimated_requests": est, "request": req, "step_results": []}
        save_run(run)
        CUR.update(id=rid, stop=False)
    threading.Thread(target=execute, args=(run,), daemon=True).start()
    return {"id": rid}


@app.get("/api/runs")
def api_runs():
    out = []
    for d in sorted(RUNS.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        try:
            r = load_run(d.name)
        except Exception:
            continue
        ok = [s.get("summary", {}) for s in r.get("step_results", [])]
        out.append({"id": r["id"], "plan": r.get("plan"), "status": r.get("status"), "note": r.get("note", ""),
                    "created": r.get("created"), "steps": r.get("steps"),
                    "peak_ok_throughput": max((s.get("ok_throughput") or 0 for s in ok), default=0)})
    return out


@app.get("/api/runs/{run_id}")
def api_run(run_id: str):
    return load_run(run_id)


@app.get("/api/runs/{run_id}/live")
def api_live(run_id: str):
    run = load_run(run_id)
    d = RUNS / run_id
    res = {"status": run.get("status"), "cooling_until": run.get("cooling_until")}
    cur = [s for s in run.get("step_results", []) if s.get("status") == "running"]
    if cur:
        s = cur[-1]
        rows = jtl_rows(d / f"step_{s['tag']}.jtl")
        flt = re.compile(run["request"]["report_filter"])
        rows = [x for x in rows if flt.match(x[2])]
        res.update(step_users=s["users"], step_elapsed_s=round(now() - s["started"]),
                   step_total=summarize(rows), last_30s=window(rows))
    con = d / "console.log"
    if con.exists():
        res["console_tail"] = con.read_text(errors="replace").splitlines()[-25:]
    return res


@app.post("/api/runs/{run_id}/stop")
def api_stop(run_id: str):
    run_dir(run_id)
    if CUR["id"] != run_id:
        raise HTTPException(409, "This run is not running")
    CUR["stop"] = True
    return {"stopping": True}


@app.post("/api/runs/{run_id}/verify")
def api_verify(run_id: str):
    if not (VERIFY_BASE_URL and VERIFY_TOKEN):
        raise HTTPException(400, "Record checks are not configured (VERIFY_* settings)")
    run = load_run(run_id)
    run["verify"] = verify(run)
    if CUR["id"] != run_id:
        save_run(run)
    return run["verify"]


@app.delete("/api/runs/{run_id}")
def api_delete(run_id: str):
    d = run_dir(run_id)
    if CUR["id"] == run_id:
        raise HTTPException(409, "Stop the run first")
    shutil.rmtree(d)
    return {"deleted": run_id}


@app.get("/runs/{run_id}/files/{path:path}")
def run_file(run_id: str, path: str):
    base = run_dir(run_id).resolve()
    f = (base / path).resolve()
    if base not in f.parents or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f)


@app.get("/static/{name}")
def static(name: str):
    f = STATIC / safe_name(name)
    if not f.exists():
        raise HTTPException(404)
    return FileResponse(f)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"
