#!/usr/bin/env python3
"""
phone-photo-dedupe
Find duplicate photos (exact + near-duplicate), keep the highest-resolution copy,
and name photos by what is in them using a LOCAL vision model (llama.cpp).

Nothing here ever touches the phone except reading/copying (see phone_copy.ps1).
Duplicates are MOVED to a _duplicates folder, never deleted. Every move/rename
is logged to a CSV so it can be undone (undo.bat).
"""
import argparse
import base64
import csv
import datetime as dt
import hashlib
import html
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff", ".gif"}
DUP_DIR = "_duplicates"
REPORT_DIR = "_reports"
SKIP_DIRS = {DUP_DIR, REPORT_DIR}
NAMED_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}|undated)_[a-z0-9-]+(-\d+)?$")

DEFAULT_CONFIG = {
    "work_folder": str(Path.home() / "Pictures" / "PhoneImport"),
    "llama_server": r"C:\llm\llama.cpp\llama-server.exe",
    "vision_model": r"C:\llm\models\qwen3-vl-8b\Qwen3VL-8B-Instruct-Q4_K_M.gguf",
    "vision_mmproj": r"C:\llm\models\qwen3-vl-8b\mmproj-Qwen3VL-8B-Instruct-F16.gguf",
    "vision_port": 8081,
    "vision_ctx": 8192,
    "qwen4_port": 8080,
    "qwen4_launcher": r"C:\llm\llama.cpp\start-qwen4-server.bat",
    "phash_threshold": 4,
    "dhash_threshold": 6,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    p = TOOL_DIR / "config.json"
    if p.exists():
        try:
            cfg.update(json.loads(p.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[warn] config.json unreadable ({e}); using defaults")
    return cfg


CFG = load_config()


# --------------------------------------------------------------------------- helpers
def ask(prompt, default="n"):
    """Yes/no prompt. Returns True for yes."""
    suffix = " [Y/n] " if default == "y" else " [y/N] "
    try:
        ans = input(prompt + suffix).strip().lower()
    except EOFError:
        ans = ""
    if not ans:
        ans = default
    return ans.startswith("y")


def now_stamp():
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def iter_images(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if Path(fn).suffix.lower() in IMAGE_EXTS:
                yield Path(dirpath) / fn


def unique_path(target: Path, taken=None) -> Path:
    """Return a path that doesn't exist (and isn't in 'taken'), adding -2, -3..."""
    taken = taken if taken is not None else set()
    cand = target
    i = 2
    while cand.exists() or str(cand).lower() in taken:
        cand = target.with_name(f"{target.stem}-{i}{target.suffix}")
        i += 1
    return cand


def _libs():
    from PIL import Image, ImageOps
    import pillow_heif
    pillow_heif.register_heif_opener()
    Image.MAX_IMAGE_PIXELS = None
    return Image, ImageOps


def photo_date(img, path: Path):
    """EXIF DateTimeOriginal -> date in file name -> file modified time."""
    try:
        ex = img.getexif()
        sub = ex.get_ifd(0x8769)
        v = sub.get(36867) or sub.get(36868) or ex.get(306)
        if v:
            d = dt.datetime.strptime(str(v).strip().replace("\x00", "")[:19], "%Y:%m:%d %H:%M:%S")
            if 1990 <= d.year <= 2100:
                return d, "exif"
    except Exception:
        pass
    m = re.search(r"(19\d{2}|20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})", path.stem)
    if m:
        try:
            d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if 1990 <= d.year <= 2100:
                return d, "filename"
        except ValueError:
            pass
    return dt.datetime.fromtimestamp(path.stat().st_mtime), "file-modified"


# --------------------------------------------------------------------------- analysis
def analyze_one(path_str):
    """Runs in a worker process. Returns a dict of facts about one image."""
    p = Path(path_str)
    rec = {"path": path_str, "error": ""}
    try:
        st = p.stat()
        rec["size"] = st.st_size
        rec["mtime_ns"] = st.st_mtime_ns
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        rec["sha256"] = h.hexdigest()
        Image, ImageOps = _libs()
        import imagehash
        with Image.open(p) as im:
            w, h2 = im.size
            d, src = photo_date(im, p)
            try:
                im.draft("RGB", (1024, 1024))
            except Exception:
                pass
            im2 = ImageOps.exif_transpose(im).convert("RGB")
        im2.thumbnail((512, 512))
        rec.update(
            width=w, height=h2, pixels=w * h2,
            aspect=round(im2.width / max(1, im2.height), 4),
            phash=str(imagehash.phash(im2)), dhash=str(imagehash.dhash(im2)),
            date=d.strftime("%Y-%m-%d %H:%M:%S"), date_source=src,
        )
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
    return rec


def scan(root: Path, workers=None):
    reports = root / REPORT_DIR
    reports.mkdir(parents=True, exist_ok=True)
    cache_file = reports / "scan_cache.json"
    cache = {}
    if cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    paths = list(iter_images(root))
    todo, recs = [], []
    for p in paths:
        st = p.stat()
        c = cache.get(str(p))
        if c and c.get("size") == st.st_size and c.get("mtime_ns") == st.st_mtime_ns and not c.get("error"):
            recs.append(c)
        else:
            todo.append(str(p))
    print(f"Found {len(paths)} images ({len(recs)} cached, analysing {len(todo)})...")
    if todo:
        workers = workers or max(1, min(8, (os.cpu_count() or 4) - 2))
        done = 0
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for rec in ex.map(analyze_one, todo, chunksize=4):
                recs.append(rec)
                done += 1
                if done % 50 == 0 or done == len(todo):
                    print(f"  analysed {done}/{len(todo)}", flush=True)
    cache = {r["path"]: r for r in recs}
    cache_file.write_text(json.dumps(cache), encoding="utf-8")
    return recs


# --------------------------------------------------------------------------- grouping
def find_groups(recs, phash_t, dhash_t):
    import numpy as np
    good = [r for r in recs if not r.get("error")]
    n = len(good)
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    first = {}
    for i, r in enumerate(good):
        if r["sha256"] in first:
            union(first[r["sha256"]], i)
        else:
            first[r["sha256"]] = i
    if n > 1:
        ph = np.array([int(r["phash"], 16) for r in good], dtype=np.uint64)
        dh = np.array([int(r["dhash"], 16) for r in good], dtype=np.uint64)
        ar = np.log(np.array([r["aspect"] for r in good], dtype=np.float64))
        for i in range(n - 1):
            dp = np.bitwise_count(ph[i + 1:] ^ ph[i])
            dd = np.bitwise_count(dh[i + 1:] ^ dh[i])
            da = np.abs(ar[i + 1:] - ar[i])
            for j in np.nonzero((dp <= phash_t) & (dd <= dhash_t) & (da < 0.03))[0]:
                union(i, i + 1 + int(j))
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(good[i])
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (-r["pixels"], -r["size"], r["date_source"] != "exif", "dcim" not in r["path"].lower(), len(Path(r["path"]).name), r["path"]))
        keep = members[0]
        kind = "exact" if len({m["sha256"] for m in members}) == 1 else "near"
        kp, kd = int(keep["phash"], 16), int(keep["dhash"], 16)
        for m in members:
            m["phash_dist"] = bin(int(m["phash"], 16) ^ kp).count("1")
            m["dhash_dist"] = bin(int(m["dhash"], 16) ^ kd).count("1")
            m["exact_copy_of_keeper"] = m["sha256"] == keep["sha256"]
        out.append({"kind": kind, "keep": keep, "dups": members[1:]})
    out.sort(key=lambda g: g["keep"]["path"])
    for i, g in enumerate(out, 1):
        g["id"] = f"group_{i:04d}"
    return out


def make_thumb(src: Path, dest: Path):
    if dest.exists():
        return
    try:
        Image, ImageOps = _libs()
        with Image.open(src) as im:
            try:
                im.draft("RGB", (400, 400))
            except Exception:
                pass
            t = ImageOps.exif_transpose(im).convert("RGB")
        t.thumbnail((220, 220))
        t.save(dest, "JPEG", quality=80)
    except Exception:
        pass


def write_reports(root: Path, groups, errors, applied: bool, planned_targets):
    reports = root / REPORT_DIR
    thumbs = reports / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    stamp = now_stamp()
    tag = "applied" if applied else "dryrun"
    csv_path = reports / f"duplicates_{tag}_{stamp}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["group", "kind", "role", "original_path", "path_after", "width", "height", "pixels",
                    "file_size", "phash_dist_to_kept", "dhash_dist_to_kept", "identical_bytes_to_kept", "date", "date_source"])
        for g in groups:
            for role, m in [("KEEP", g["keep"])] + [("duplicate", d) for d in g["dups"]]:
                after = m["path"] if role == "KEEP" else planned_targets.get(m["path"], "")
                w.writerow([g["id"], g["kind"], role, m["path"], after, m["width"], m["height"], m["pixels"],
                            m["size"], m["phash_dist"], m["dhash_dist"], m["exact_copy_of_keeper"], m["date"], m["date_source"]])
    # HTML
    parts = [f"""<!doctype html><meta charset="utf-8"><title>Duplicate report</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;background:#f4f4f6;margin:20px}}
.g{{background:#fff;border-radius:8px;padding:12px;margin:12px 0;box-shadow:0 1px 3px #0002}}
.row{{display:flex;flex-wrap:wrap;gap:12px}}.c{{width:230px;font-size:12px;word-break:break-all}}
.c img{{max-width:220px;max-height:220px;display:block;margin-bottom:4px;border:3px solid #ccc}}
.keep img{{border-color:#2a9d4b}}.dup img{{border-color:#d9822b}}.b{{font-weight:bold}}
.keep .b{{color:#2a9d4b}}.dup .b{{color:#d9822b}}</style>
<h1>Duplicate photos ({'moved' if applied else 'DRY RUN - nothing moved yet'})</h1>
<p>Folder: {html.escape(str(root))}<br>{len(groups)} groups, {sum(len(g['dups']) for g in groups)} duplicates,
{human(sum(d['size'] for g in groups for d in g['dups']))} reclaimable. Green = kept, orange = moved to {DUP_DIR}.</p>"""]
    for g in groups:
        parts.append(f'<div class="g"><b>{g["id"]}</b> &middot; {g["kind"]} duplicates<div class="row">')
        for role, m in [("keep", g["keep"])] + [("dup", d) for d in g["dups"]]:
            src = Path(m["path"])
            tname = m["sha256"][:20] + ".jpg"
            make_thumb(src, thumbs / tname)
            label = "KEEP" if role == "keep" else ("identical copy" if m["exact_copy_of_keeper"] else f"near-duplicate (pHash dist {m['phash_dist']})")
            dest = "" if role == "keep" else f"<br>&rarr; {html.escape(planned_targets.get(m['path'], ''))}"
            parts.append(f'<div class="c {role}"><img src="thumbs/{tname}"><span class="b">{label}</span><br>'
                         f'{m["width"]}&times;{m["height"]} &middot; {human(m["size"])}<br>{html.escape(src.name)}'
                         f'<br><small>{html.escape(str(src.parent))}</small>{dest}</div>')
        parts.append("</div></div>")
    if errors:
        parts.append("<h2>Could not read</h2><ul>" + "".join(f"<li>{html.escape(e['path'])}: {html.escape(e['error'])}</li>" for e in errors) + "</ul>")
    html_path = reports / f"duplicates_{tag}_{stamp}.html"
    html_path.write_text("\n".join(parts), encoding="utf-8")
    return csv_path, html_path


def cmd_dedupe(args):
    root = Path(args.folder).resolve()
    if not root.is_dir():
        sys.exit(f"Folder not found: {root}")
    recs = scan(root)
    errors = [r for r in recs if r.get("error")]
    groups = find_groups(recs, args.phash, args.dhash)
    dup_root = root / DUP_DIR
    planned, taken = {}, set()
    for g in groups:
        for d in g["dups"]:
            t = unique_path(dup_root / g["id"] / Path(d["path"]).name, taken)
            taken.add(str(t).lower())
            planned[d["path"]] = str(t)
    ndups = len(planned)
    nbytes = sum(d["size"] for g in groups for d in g["dups"])
    print(f"\n{len(groups)} duplicate groups: {sum(g['kind']=='exact' for g in groups)} exact, "
          f"{sum(g['kind']=='near' for g in groups)} near-duplicate (resized/recompressed).")
    print(f"{ndups} files would be moved to {dup_root} ({human(nbytes)}).")
    for g in groups[:10]:
        k = g["keep"]
        print(f"  {g['id']} [{g['kind']}] keep {Path(k['path']).name} ({k['width']}x{k['height']})  "
              f"move: " + ", ".join(f"{Path(d['path']).name} ({d['width']}x{d['height']})" for d in g["dups"]))
    if len(groups) > 10:
        print(f"  ... and {len(groups) - 10} more groups (see report)")
    if errors:
        print(f"[warn] {len(errors)} files could not be read (listed in the report).")
    if not args.apply:
        c, h = write_reports(root, groups, errors, False, planned)
        print(f"\nDRY RUN - nothing was moved.\nReport: {h}\nCSV:    {c}")
        if args.open_report and groups:
            os.startfile(h)
        return {"groups": len(groups), "dups": ndups, "report": str(h)}
    if not ndups:
        print("Nothing to move.")
        return {"groups": 0, "dups": 0}
    log = root / REPORT_DIR / f"undo_dedupe_{now_stamp()}.csv"
    moved = 0
    # build thumbnails before moving so the report can show them
    with open(log, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["from", "to"])
        for src, dst in planned.items():
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(src, dst)  # same drive -> rename; keeps bytes, EXIF and timestamps
            w.writerow([src, dst])
            f.flush()
            moved += 1
    # update paths for the report (thumbnails generated from new location)
    for g in groups:
        for d in g["dups"]:
            d["_orig"] = d["path"]
    c, h = write_reports_after_move(root, groups, errors, planned)
    print(f"\nMoved {moved} duplicates to {dup_root}.\nReport: {h}\nUndo log: {log}  (run undo.bat to put them back)")
    if args.open_report:
        os.startfile(h)
    return {"groups": len(groups), "dups": moved, "report": str(h), "undo": str(log)}


def write_reports_after_move(root, groups, errors, planned):
    # thumbnails need a readable path: temporarily point duplicates at their new location
    for g in groups:
        for d in g["dups"]:
            d["path_now"] = planned[d["path"]]
    reports = root / REPORT_DIR
    thumbs = reports / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    for g in groups:
        for d in g["dups"]:
            make_thumb(Path(d["path_now"]), thumbs / (d["sha256"][:20] + ".jpg"))
    return write_reports(root, groups, errors, True, planned)


# --------------------------------------------------------------------------- vision server
def port_open(port, host="127.0.0.1"):
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def http_json(url, payload=None, timeout=600):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def pid_listening(port):
    ps = (f"$c = Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; "
          "if ($c) { $p = Get-Process -Id $c.OwningProcess; \"$($p.Id)|$($p.ProcessName)\" }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout.strip()
    if "|" in out:
        pid, name = out.split("|", 1)
        return int(pid), name
    return None, None


class VisionServer:
    def __init__(self, cpu=False, log_dir=None):
        self.cpu = cpu
        self.port = int(CFG["vision_port"])
        self.proc = None
        self.reused = False
        self.log_path = (log_dir or TOOL_DIR) / "vision-server.log"

    def __enter__(self):
        if port_open(self.port):
            try:
                http_json(f"http://127.0.0.1:{self.port}/health", timeout=5)
                print(f"Using the vision server already running on port {self.port}.")
                self.reused = True
                return self
            except Exception:
                sys.exit(f"Something else is using port {self.port}. Close it and try again.")
        for key in ("llama_server", "vision_model", "vision_mmproj"):
            if not Path(CFG[key]).exists():
                sys.exit(f"Missing {key}: {CFG[key]} (see README)")
        cmd = [CFG["llama_server"], "-m", CFG["vision_model"], "--mmproj", CFG["vision_mmproj"],
               "--host", "127.0.0.1", "--port", str(self.port), "-c", str(CFG["vision_ctx"]), "-np", "1",
               "--alias", "vision"]
        if self.cpu:
            cmd += ["-ngl", "0", "--device", "none", "--no-mmproj-offload"]
        else:
            cmd += ["-ngl", "99", "-fa", "on"]
        print(f"Starting local vision model on port {self.port} ({'CPU - slow' if self.cpu else 'GPU'})...")
        self.log = open(self.log_path, "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT,
                                     cwd=str(Path(CFG["llama_server"]).parent),
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        t0 = time.time()
        while time.time() - t0 < 600:
            if self.proc.poll() is not None:
                self.log.close()
                tail = Path(self.log_path).read_text(encoding="utf-8", errors="replace")[-1500:]
                sys.exit(f"Vision server exited early (code {self.proc.returncode}). Log tail:\n{tail}")
            try:
                if http_json(f"http://127.0.0.1:{self.port}/health", timeout=3).get("status") == "ok":
                    print(f"Vision model ready ({time.time() - t0:.0f}s).")
                    return self
            except Exception:
                pass
            time.sleep(1)
        self.__exit__(None, None, None)
        sys.exit("Vision server did not become ready in 10 minutes.")

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            print("Stopping vision model (frees the GPU)...")
            self.proc.terminate()
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.proc:
            self.log.close()

    def describe(self, img_path: Path):
        Image, ImageOps = _libs()
        with Image.open(img_path) as im:
            try:
                im.draft("RGB", (1600, 1600))
            except Exception:
                pass
            t = ImageOps.exif_transpose(im).convert("RGB")
        t.thumbnail((768, 768))
        buf = io.BytesIO()
        t.save(buf, "JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode()
        payload = {
            "model": "vision",
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": (
                    "Write a short file name describing this photo: 3 to 6 words naming the main subject "
                    "and setting, like 'golden retriever on beach' or 'red bmw e30 in garage' or "
                    "'receipt from home depot'. Be specific (brands, objects, places) when clearly visible. "
                    "Reply with only the words, lowercase, no punctuation.")},
            ]}],
            "temperature": 0.2,
            "max_tokens": 40,
        }
        r = http_json(f"http://127.0.0.1:{self.port}/v1/chat/completions", payload)
        return r["choices"][0]["message"].get("content") or ""


def slugify(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip().splitlines()[0] if text.strip() else ""
    text = text.lower().replace("'", "")
    text = re.sub(r"^(a|an|the|photo of|image of|picture of)\s+", "", text)
    words = re.sub(r"[^a-z0-9]+", " ", text).split()[:8]
    s = "-".join(words)[:60].strip("-")
    return s or "photo"


def handle_gpu_conflict(args):
    """Returns 'gpu' or 'cpu', and whether we stopped Qwen4."""
    if args.cpu:
        return "cpu", False
    qport = int(CFG["qwen4_port"])
    if not port_open(qport):
        return "gpu", False
    pid, name = pid_listening(qport)
    print(f"\nYour Qwen4 text model server is running on port {qport} (process {name} {pid}) and is using the GPU memory.")
    print("The vision model can't fit next to it, so Qwen4 has to be stopped first.")
    print("If Hermes is in the middle of a job, stopping Qwen4 will interrupt that job.")
    choice = args.stop_qwen4
    if choice is None:
        try:
            choice = input("Stop Qwen4 now? [y = stop it / c = run the vision model on the CPU instead (slow) / n = cancel]: ").strip().lower()[:1]
        except EOFError:
            choice = "n"
    if choice == "y":
        if not name or "llama" not in name.lower():
            sys.exit(f"The program on port {qport} is '{name}', not llama-server; not stopping it. Close it yourself and retry.")
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        for _ in range(30):
            if not port_open(qport):
                break
            time.sleep(1)
        print("Qwen4 stopped.")
        time.sleep(2)
        return "gpu", True
    if choice == "c":
        return "cpu", False
    sys.exit("Cancelled. Nothing was renamed.")


def offer_restart_qwen4(auto=None):
    launcher = CFG["qwen4_launcher"]
    if not Path(launcher).exists():
        print(f"Qwen4 launcher not found at {launcher}; start it yourself when you need Hermes.")
        return
    if auto is None:
        auto = ask("Restart the Qwen4 server for Hermes now?", "y")
    if auto:
        subprocess.Popen(f'start "Qwen4 server" /min "{launcher}"', shell=True)
        print("Qwen4 server is starting in its own (minimized) window.")
    else:
        print(f"Start it later with {launcher}")


def collect_to_name(root: Path, force: bool):
    items = []
    for p in sorted(iter_images(root)):
        if not force and NAMED_RE.match(p.stem):
            continue
        items.append(p)
    return items


def cmd_name(args):
    root = Path(args.folder).resolve()
    reports = root / REPORT_DIR
    reports.mkdir(parents=True, exist_ok=True)
    proposal = reports / "rename_proposal.csv"
    if args.apply and args.use_proposal:
        return apply_proposal(root, proposal)
    items = collect_to_name(root, args.force)
    if args.limit:
        items = items[: args.limit]
    if not items:
        print("No photos need naming (already-named files are skipped; use --force to redo).")
        return {}
    cache_file = reports / "descriptions.json"
    cache = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    Image, ImageOps = _libs()

    def sha(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    keyed = [(p, sha(p)) for p in items]
    need = [(p, k) for p, k in keyed if k not in cache]
    print(f"{len(items)} photos to name ({len(items) - len(need)} already described).")
    stopped_qwen4 = False
    if need:
        mode, stopped_qwen4 = handle_gpu_conflict(args)
        try:
            with VisionServer(cpu=(mode == "cpu"), log_dir=reports) as vs:
                t0 = time.time()
                for i, (p, k) in enumerate(need, 1):
                    try:
                        raw = vs.describe(p)
                        cache[k] = {"raw": raw.strip(), "slug": slugify(raw)}
                    except Exception as e:
                        print(f"  [warn] {p.name}: {e}")
                        continue
                    cache_file.write_text(json.dumps(cache, indent=1), encoding="utf-8")
                    el = time.time() - t0
                    print(f"  {i}/{len(need)} {p.name} -> {cache[k]['slug']}   ({el / i:.1f}s/photo)", flush=True)
        finally:
            if stopped_qwen4:
                offer_restart_qwen4(args.restart_qwen4)
    # build proposal
    rows, taken = [], set()
    for p, k in keyed:
        if k not in cache:
            continue
        with Image.open(p) as im:
            d, src = photo_date(im, p)
        prefix = d.strftime("%Y-%m-%d") if src != "file-modified" else (d.strftime("%Y-%m-%d") if args.trust_mtime else "undated")
        ext = p.suffix.lower().replace(".jpeg", ".jpg")
        target = p.with_name(f"{prefix}_{cache[k]['slug']}{ext}")
        if target.name.lower() == p.name.lower():
            continue
        # avoid clashing with existing files (other than itself) and with other proposals
        cand, i = target, 2
        while (cand.exists() and cand.resolve() != p.resolve()) or str(cand).lower() in taken:
            cand = target.with_name(f"{target.stem}-{i}{target.suffix}")
            i += 1
        taken.add(str(cand).lower())
        rows.append([str(p), str(cand), cache[k]["raw"], d.strftime("%Y-%m-%d"), src])
    with open(proposal, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["from", "to", "model_description", "date", "date_source"])
        w.writerows(rows)
    print(f"\nProposed names ({len(rows)}):")
    for r in rows[:25]:
        print(f"  {Path(r[0]).name}  ->  {Path(r[1]).name}")
    if len(rows) > 25:
        print(f"  ... {len(rows) - 25} more in {proposal}")
    if not args.apply:
        print(f"\nDRY RUN - nothing renamed. Full list: {proposal}")
        return {"proposed": len(rows), "proposal": str(proposal)}
    return apply_proposal(root, proposal)


def apply_proposal(root: Path, proposal: Path):
    if not proposal.exists():
        sys.exit("No rename proposal found; run the naming step first.")
    with open(proposal, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    log = root / REPORT_DIR / f"undo_rename_{now_stamp()}.csv"
    done = skipped = 0
    with open(log, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["from", "to"])
        for r in rows:
            src, dst = Path(r["from"]), Path(r["to"])
            if not src.exists() or dst.exists():
                skipped += 1
                continue
            src.rename(dst)  # rename only: file bytes, EXIF and timestamps untouched
            w.writerow([str(src), str(dst)])
            f.flush()
            done += 1
    proposal.rename(proposal.with_name(f"rename_applied_{now_stamp()}.csv"))
    print(f"Renamed {done} photos ({skipped} skipped). Undo log: {log}  (run undo.bat to reverse)")
    return {"renamed": done, "skipped": skipped, "undo": str(log)}


# --------------------------------------------------------------------------- undo
def cmd_undo(args):
    if args.log:
        log = Path(args.log)
    else:
        root = Path(args.folder).resolve()
        logs = sorted((root / REPORT_DIR).glob("undo_*.csv"), key=lambda p: p.stat().st_mtime)
        logs = [l for l in logs if not l.name.endswith(".undone.csv")]
        if not logs:
            sys.exit("No undo logs found.")
        print("Undo logs (newest last):")
        for i, l in enumerate(logs, 1):
            print(f"  {i}. {l.name}")
        log = logs[-1]
        if not args.yes:
            sel = input(f"Which one to undo? [Enter = {len(logs)} (newest)]: ").strip()
            if sel:
                log = logs[int(sel) - 1]
    with open(log, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not args.yes and not ask(f"Reverse {len(rows)} moves/renames from {log.name}?", "n"):
        return
    ok = bad = 0
    for r in reversed(rows):
        src, dst = Path(r["from"]), Path(r["to"])
        if dst.exists() and not src.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            ok += 1
        else:
            bad += 1
    log.rename(log.with_name(log.stem + ".undone.csv"))
    # clean up empty duplicate group folders
    for r in rows:
        d = Path(r["to"]).parent
        try:
            if DUP_DIR in d.parts and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    print(f"Restored {ok} files ({bad} skipped because the file had moved or the original name was taken).")


# --------------------------------------------------------------------------- phone
def phone_ps(*extra):
    return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(TOOL_DIR / "phone_copy.ps1"), *extra]


def list_phones():
    out = subprocess.run(phone_ps("-List"), capture_output=True, text=True, encoding="utf-8", errors="replace")
    txt = out.stdout.strip()
    try:
        data = json.loads(txt) if txt else []
    except json.JSONDecodeError:
        print(out.stdout, out.stderr)
        return []
    return data if isinstance(data, list) else [data]


def cmd_phones(args):
    phones = list_phones()
    if not phones:
        print("No phone found. Plug it in with USB, unlock it, and choose 'File transfer' (Android) or tap 'Trust' (iPhone).")
    for p in phones:
        print(f"- {p['Name']} [{p['Kind']}]  storage: {', '.join(p['Storages']) or '(none visible - unlock the phone / allow access)'}  "
              f"photo folders: {', '.join(p['PhotoFolders']) or '(none)'}")
    return phones


def cmd_copy(args):
    dest = Path(args.dest or CFG["work_folder"]).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    cmd = phone_ps("-Dest", str(dest)) + (["-Device", args.device] if args.device else [])
    print(f"Copying photos from the phone to {dest} (read-only on the phone; already-copied files are skipped)...")
    r = subprocess.run(cmd)
    if r.returncode != 0:
        sys.exit("Phone copy failed.")
    return dest


# --------------------------------------------------------------------------- wizard
def cmd_wizard(args):
    print("=" * 70)
    print(" Phone Photo Dedupe  -  copies, de-duplicates and names your photos")
    print(" The phone is only READ. Nothing is ever deleted; duplicates are moved")
    print(" to a _duplicates folder and every change can be undone (undo.bat).")
    print("=" * 70)
    folder = None
    phones = list_phones()
    if phones:
        for i, p in enumerate(phones, 1):
            print(f" {i}. {p['Name']} [{p['Kind']}]  photo folders: {', '.join(p['PhotoFolders']) or '(none visible - unlock it / allow access)'}")
        if ask("Copy photos from the phone to the PC now?", "y"):
            dev = phones[0]["Name"]
            if len(phones) > 1:
                sel = input(f"Which phone? [1-{len(phones)}, Enter = 1]: ").strip()
                dev = phones[int(sel) - 1]["Name"] if sel else dev
            base = Path(CFG["work_folder"])
            entered = input(f"Copy to which PC folder? [Enter = {base}]: ").strip().strip('"')
            folder = cmd_copy(argparse.Namespace(dest=entered or str(base), device=dev))
    else:
        print("No phone detected over USB. (Unlock it and pick 'File transfer' / tap 'Trust', then rerun.)")
    if folder is None:
        default = CFG["work_folder"]
        entered = input(f"Folder of photos on the PC to process [Enter = {default}]: ").strip().strip('"')
        folder = Path(entered or default)
    if not folder.is_dir():
        sys.exit(f"Folder not found: {folder}")
    ns = argparse.Namespace(folder=str(folder), apply=False, phash=CFG["phash_threshold"],
                            dhash=CFG["dhash_threshold"], open_report=False)
    print("\n--- Step 1: find duplicates (dry run) ---")
    res = cmd_dedupe(ns)
    if res.get("dups"):
        if ask("Open the visual report in your browser to check?", "y"):
            os.startfile(res["report"])
        if ask(f"Move the {res['dups']} duplicates into the _duplicates folder?", "n"):
            ns.apply = True
            cmd_dedupe(ns)
    print("\n--- Step 2: name photos by what's in them (local vision model) ---")
    if ask("Name the photos now?", "y"):
        nargs = argparse.Namespace(folder=str(folder), apply=False, use_proposal=False, force=False, limit=0,
                                   cpu=False, stop_qwen4=None, restart_qwen4=None, trust_mtime=False)
        r = cmd_name(nargs)
        if r.get("proposed") and ask(f"Rename these {r['proposed']} photos?", "n"):
            nargs.apply = True
            nargs.use_proposal = True
            cmd_name(nargs)
    print(f"\nDone. Your photos are in {folder}. Reports and undo logs: {folder / REPORT_DIR}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("wizard", help="interactive: copy from phone, dedupe, name (default)")
    sub.add_parser("phones", help="list phones connected over USB")
    c = sub.add_parser("copy", help="copy DCIM/Pictures from the phone (read-only)")
    c.add_argument("--dest")
    c.add_argument("--device")
    d = sub.add_parser("dedupe", help="find duplicates (dry run unless --apply)")
    d.add_argument("folder")
    d.add_argument("--apply", action="store_true")
    d.add_argument("--phash", type=int, default=CFG["phash_threshold"])
    d.add_argument("--dhash", type=int, default=CFG["dhash_threshold"])
    d.add_argument("--open-report", action="store_true")
    n = sub.add_parser("name", help="describe + rename photos (dry run unless --apply)")
    n.add_argument("folder")
    n.add_argument("--apply", action="store_true")
    n.add_argument("--use-proposal", action="store_true", help="apply the last proposal without re-running the model")
    n.add_argument("--force", action="store_true", help="also rename files that already look named")
    n.add_argument("--limit", type=int, default=0)
    n.add_argument("--cpu", action="store_true", help="run the vision model on the CPU (slow, leaves the GPU alone)")
    n.add_argument("--stop-qwen4", choices=["y", "c", "n"], default=None)
    n.add_argument("--restart-qwen4", type=lambda s: s.lower().startswith("y"), default=None)
    n.add_argument("--trust-mtime", action="store_true", help="use file-modified date when there is no EXIF/file-name date")
    u = sub.add_parser("undo", help="reverse a dedupe or rename log")
    u.add_argument("folder", nargs="?", default=CFG["work_folder"])
    u.add_argument("--log")
    u.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    {"wizard": cmd_wizard, None: cmd_wizard, "phones": cmd_phones, "copy": cmd_copy,
     "dedupe": cmd_dedupe, "name": cmd_name, "undo": cmd_undo}[args.cmd](args)


if __name__ == "__main__":
    main()
