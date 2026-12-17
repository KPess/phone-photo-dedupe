# Phone Photo Dedupe

Copies photos off your phone over USB, finds duplicates, keeps the best copy, and names
photos by what's in them using a local vision model. Nothing leaves your PC.

## Run it
Double-click **run.bat**. It walks you through:
1. **Copy from phone** (if one is plugged in): copies DCIM and Pictures to
   `C:\Users\Kevin\Pictures\PhoneImport\<phone name>\...`. The phone is only read, never changed.
   Re-running only copies new photos. (No phone? It asks for a PC folder instead.)
2. **Find duplicates (dry run)**: exact copies (SHA-256) plus near-duplicates (pHash + dHash,
   so resized / recompressed / re-saved copies match). Opens a visual report. Only after you say
   **y** are the lower-resolution copies MOVED to `_duplicates\group_NNNN\`. Nothing is deleted.
   In each group it keeps the most pixels, then the biggest file.
3. **Name photos**: starts a local vision model (Qwen3-VL 8B) on port 8081, describes each kept
   photo and proposes names like `2026-07-04_red-bmw-e30-in-garage.jpg`. You see the list first;
   files are renamed only when you say **y**. The model is stopped afterward to free the GPU.

Photos without a date (no EXIF or date in the file name) get `undated_...`.

## Qwen4 / Hermes
The vision model needs the GPU, so your Qwen4 server (port 8080) can't run at the same time.
If it's running, the tool tells you and asks: **y** stop it (it offers to restart it afterward),
**c** run the vision model on the CPU instead (slow, about 10-20 s a photo), or **n** cancel.
It never stops Qwen4 without asking. Don't stop it while Hermes is mid-job.

## Undo
Double-click **undo.bat** (or drag the photo folder onto it). It lists the logs in
`_reports\` (`undo_dedupe_*.csv`, `undo_rename_*.csv`) and reverses the one you pick.

## Files
- `_reports\duplicates_*.html / .csv`: duplicate groups (what was kept, what was moved).
- `_reports\rename_proposal.csv` / `rename_applied_*.csv`: old name, new name and the model's description.
- `config.json`: work folder, model paths, ports, duplicate sensitivity (lower thresholds = stricter).

## Command line (optional)
```
.venv\Scripts\python photodedupe.py phones
.venv\Scripts\python photodedupe.py copy --dest D:\PhoneImport
.venv\Scripts\python photodedupe.py dedupe <folder> [--apply]
.venv\Scripts\python photodedupe.py name <folder> [--apply] [--cpu] [--limit 20]
.venv\Scripts\python photodedupe.py undo <folder>
```

## Phone tips
- **Android**: unlock it and pick **File transfer** in the USB notification.
- **iPhone**: unlock it and tap **Trust**. For original HEIC files, set iPhone Settings > Photos >
  Transfer to Mac or PC: **Keep Originals** (Automatic converts to JPG while copying). Both work.
- Videos are skipped.

## Model
- `C:\llm\models\qwen3-vl-8b\Qwen3VL-8B-Instruct-Q4_K_M.gguf` + `mmproj-Qwen3VL-8B-Instruct-F16.gguf`
  from https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct-GGUF, run by `C:\llm\llama.cpp\llama-server.exe`.

## Memes folder (memes.bat)
Double-click **memes.bat**. It finds a folder with "meme" in its name on the phone (looks 4 levels
deep, e.g. Pictures\Memes, DCIM\Memes, Download\Memes), copies it read-only to
C:\Users\Kevin\Pictures\Memes-from-phone\<folder name>, shows the proposed names (dry run), and renames
the PC copies only after you say y. Names come from ai-renamer (github.com/ozgrozer/ai-renamer, installed
in .\ai-renamer) using the local Qwen3-VL vision model on port 8081, like
orange-cat-stares-seriously.jpg. Undo: undo.bat (drag the memes folder onto it) or
.\ai-renamer\node_modules\.bin\ai-renamer.cmd --undo
Options: memes.bat --folder "D:\some\folder" (skip the phone), --find reaction (other folder word), --cpu.
Videos/GIF-videos (.mp4) are skipped. iPhones only expose DCIM over USB, so an iPhone "Memes" album
can't be reached this way; export it from Photos first and use --folder.
