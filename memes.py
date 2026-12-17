#!/usr/bin/env python3
"""
memes.py - copy the phone's memes folder to the PC (read-only on the phone) and rename the
PC copies by what's in each image, using ai-renamer (github.com/ozgrozer/ai-renamer) talking
to a local llama.cpp vision model (Qwen3-VL 8B) on port 8081. Falls back to this tool's own
renamer if ai-renamer can't run.

  python memes.py                      # find "meme" folder on the phone, copy, rename (asks first)
  python memes.py --folder <PC folder> # skip the phone, just rename a folder on the PC
  python memes.py --cpu                # leave the GPU / Qwen4 alone, run the vision model on the CPU
"""
import argparse, csv, json, re, shutil, subprocess, sys, time
from pathlib import Path
import photodedupe as pd

TOOL = Path(__file__).resolve().parent
AIR = TOOL / "ai-renamer" / "node_modules" / ".bin" / "ai-renamer.cmd"
DEST_BASE = Path.home() / "Pictures" / "Memes-from-phone"
PATTERN = "*.{jpg,jpeg,png,webp,gif,heic,heif,bmp,tif,tiff,avif}"


def find_meme_folders(word):
    out = subprocess.run(pd.phone_ps("-Find", word), capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        data = json.loads(out.stdout.strip() or "[]")
    except json.JSONDecodeError:
        print(out.stdout, out.stderr)
        return []
    return data if isinstance(data, list) else [data]


def run_stream(cmd):
    lines = []
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    for line in p.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    p.wait()
    return p.returncode, "".join(lines)


def ai_renamer_args(folder):
    port = pd.CFG["vision_port"]
    return [str(AIR), str(folder), "-s", "-g", PATTERN, "--provider=custom",
            f"--base-url=http://127.0.0.1:{port}/v1", "--model=vision", "--api-key=local",
            "--source=content", "--chars=50", "--case=kebab-case",
            "--custom-prompt=These are memes, reaction images and screenshots. Name each by its subject and any key caption words. Do not add the words meme or joke."]


def save_undo(folder, log_csv):
    rep = folder / pd.REPORT_DIR
    rep.mkdir(exist_ok=True)
    dst = rep / f"undo_memes_{pd.now_stamp()}.csv"
    with open(log_csv, newline="", encoding="utf-8") as f, open(dst, "w", newline="", encoding="utf-8") as g:
        w = csv.writer(g)
        w.writerow(["from", "to"])
        n = 0
        for r in csv.DictReader(f):
            w.writerow([r["old"], r["new"]])
            n += 1
    return dst, n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder")
    ap.add_argument("--find", default="meme")
    ap.add_argument("--cpu", action="store_true")
    ap.add_argument("--stop-qwen4", choices=["y", "c", "n"], default=None)
    ap.add_argument("--restart-qwen4", type=lambda s: s.lower().startswith("y"), default=None)
    ap.add_argument("--yes", action="store_true", help="rename without the confirm prompt")
    args = ap.parse_args()

    print("=" * 70)
    print(" Memes renamer - copies the phone's memes folder to the PC (phone is only READ)")
    print(" and renames the PC copies by what's in each image. Undo with undo.bat.")
    print("=" * 70)
    if args.folder:
        folder = Path(args.folder).resolve()
    else:
        print(f"Looking for a '{args.find}' folder on the phone...")
        hits = find_meme_folders(args.find)
        if not hits:
            phones = pd.list_phones()
            if not phones:
                sys.exit("No phone found. Plug it in, unlock it, pick 'File transfer' (Android) or tap 'Trust' (iPhone), and rerun.")
            sys.exit(f"Phone found, but no folder with '{args.find}' in its name. Rerun with --find <word>, or copy the folder yourself and use --folder.")
        for i, h in enumerate(hits, 1):
            print(f"  {i}. {h['Device']}: {h['Path']}  ({h['Images']} images)")
        h = hits[0]
        if len(hits) > 1:
            sel = input(f"Which folder? [1-{len(hits)}, Enter = 1]: ").strip()
            h = hits[int(sel) - 1] if sel else h
        folder = DEST_BASE / re.sub(r'[\\/:*?"<>|]', "_", h["Path"].split("\\")[-1])
        print(f"Copying {h['Path']} -> {folder}")
        r = subprocess.run(pd.phone_ps("-Device", h["Device"], "-SourcePath", h["Path"], "-Dest", str(folder), "-Flat"))
        if r.returncode != 0:
            sys.exit("Copy from the phone failed.")
    if not folder.is_dir():
        sys.exit(f"Folder not found: {folder}")
    n_imgs = sum(1 for _ in pd.iter_images(folder))
    print(f"\n{n_imgs} images in {folder}")
    if not n_imgs:
        return

    mode, stopped = pd.handle_gpu_conflict(args)
    try:
        with pd.VisionServer(cpu=(mode == "cpu"), log_dir=TOOL) as vs:
            if AIR.exists():
                print("\n--- Proposed names (dry run, nothing renamed yet) ---")
                code, out = run_stream(ai_renamer_args(folder) + ["--dry-run"])
                m = re.search(r"Saved these names in (.+?\.csv)", out)
                if code != 0 or not m:
                    print("ai-renamer didn't produce a plan; using the built-in renamer instead.")
                    return fallback(folder, args)
                plan = m.group(1).strip()
                shutil.copy2(plan, (folder / pd.REPORT_DIR).mkdir(exist_ok=True) or folder / pd.REPORT_DIR / f"memes_plan_{pd.now_stamp()}.csv")
                if not (args.yes or pd.ask("Rename the PC copies to these names?", "n")):
                    print("Nothing renamed. (The plan is saved; rerun anytime.)")
                    return
                started = time.time()
                code, out = run_stream([str(AIR), f"--apply={plan}"])
                m = re.search(r"Saved the old names in (.+?\.csv)", out)
                if m:
                    dst, n = save_undo(folder, m.group(1).strip())
                    print(f"\nRenamed {n} memes. Undo log: {dst}  (undo.bat, or: ai-renamer --undo)")
            else:
                fallback(folder, args)
    finally:
        if stopped:
            pd.offer_restart_qwen4(args.restart_qwen4)


def fallback(folder, args):
    ns = argparse.Namespace(folder=str(folder), apply=False, use_proposal=False, force=True, limit=0,
                            cpu=True, stop_qwen4="c", restart_qwen4=False, trust_mtime=False)
    r = pd.cmd_name(ns)  # VisionServer already running -> reused
    if r.get("proposed") and (args.yes or pd.ask(f"Rename these {r['proposed']} memes?", "n")):
        ns.apply = ns.use_proposal = True
        pd.cmd_name(ns)


if __name__ == "__main__":
    main()
