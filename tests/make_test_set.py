r"""Build a fake 'phone' folder with known duplicates for testing photodedupe.py.
Usage: ..\.venv\Scripts\python make_test_set.py
"""
import shutil
from pathlib import Path
from PIL import Image
import pillow_heif
pillow_heif.register_heif_opener()

here = Path(__file__).parent
src = here / "source"
out = here / "sample_phone"
if out.exists():
    shutil.rmtree(out)
cam = out / "DCIM" / "Camera"
pics = out / "Pictures" / "WhatsApp"
shots = out / "Pictures" / "Edited"
for d in (cam, pics, shots):
    d.mkdir(parents=True)

def exif_with_date(date):
    ex = Image.Exif()
    ex[306] = date
    sub = ex.get_ifd(0x8769)
    sub[36867] = date
    return ex

dates = {"cat": "2025:03:14 09:26:53", "sunflower": "2024:08:02 17:45:10", "dog": "2023:11:20 12:00:00",
         "apple": "2026:01:05 08:30:00", "burger": None, "empire": "2022:06:30 19:10:00"}
expected = []
for name, date in dates.items():
    im = Image.open(src / f"{name}.jpg").convert("RGB")
    if max(im.size) > 2400:
        im.thumbnail((2400, 2400))
    ex = exif_with_date(date) if date else Image.Exif()
    orig = cam / f"IMG_{name.upper()}_0001.jpg"
    im.save(orig, "JPEG", quality=95, exif=ex)
    if name in ("cat", "dog", "empire"):
        small = im.resize((im.width // 2, im.height // 2), Image.LANCZOS)   # WhatsApp-style resized + recompressed
        small.save(pics / f"IMG-WA{name}.jpg", "JPEG", quality=60)
    if name in ("sunflower", "apple"):
        shutil.copy2(orig, shots / f"{name}_copy.jpg")                      # exact copy
    if name == "dog":
        im.save(cam / "IMG_DOG_0001.heic", quality=80, exif=ex)            # HEIC version, same resolution
        tiny = im.resize((im.width // 4, im.height // 4))
        tiny.save(shots / "dog_thumb.png")                                  # PNG, quarter size
    if name == "burger":
        w, h = im.size
        im.crop((0, 0, w // 2, h)).save(shots / "burger_left_half.jpg", quality=90)  # a crop: NOT a duplicate
print("Built", out)
for p in sorted(out.rglob("*")):
    if p.is_file():
        with Image.open(p) as i:
            print(f"  {p.relative_to(out)}  {i.size[0]}x{i.size[1]}  {p.stat().st_size//1024} KB")
