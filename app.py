"""ai-cap: pick a folder, crop, get webps + Ideogram bbox JSON (or plain captions). Run: python app.py"""
import base64, ctypes, io, json, os, re, shlex, subprocess, sys, threading, time, urllib.request, webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import gcd
from multiprocessing import Pool, freeze_support
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageOps
import pillow_heif

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = None

HERE = Path(__file__).parent
PORT = int(os.environ.get("AICAP_PORT", 8199))
PAGE = (HERE / "index.html").read_bytes()  # read once: a newer page would not fit this copy of the program
GPU = "0"  # the 5090, by PCI order (as in nvidia-smi)
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif"}
NO_WINDOW = 0x08000000

folder, images = None, []  # the open folder and its image names
results = []  # the last run, for the review: name, file (webp), kind, original (what the model wrote), saved (the edits)
job = {"stage": "idle"}
job_lock = threading.Lock()
cancel = threading.Event()
server_proc = None  # the running model server


# ---------------------------------------------------------------- settings

SETTINGS = HERE / "settings.json"  # only what differs from the defaults
# the llama-server ones are ming-lora's (scripts/vl-lora): infer.py's for finding boxes, with describe_test.py's
# context, since infer.py's 6144 is shorter than the Ideogram prompt
MODELS = r"D:\lmstudio\unsloth\Qwen3-VL-32B-Instruct-GGUF"
DEFAULTS = {"llama": r"C:\app\llama-cpp-cu13", "model": MODELS + r"\Qwen3-VL-32B-Instruct-Q4_K_S.gguf", "mmproj": MODELS + r"\mmproj-F32.gguf",
            "mp": 2, "webp": "lossless", "folder": "Captions-HH-MM", "ctx": 16384, "temp": 0, "max_tokens": 4096,
            "flash_attn": "on", "gpu_layers": 99, "image_min": 1300, "image_max": 1400, "dry": 0, "extra": "",
            "prompt_bbox": (HERE / "prompt-bbox.txt").read_text(encoding="utf-8"),
            "prompt_captions": (HERE / "prompt-captions.txt").read_text(encoding="utf-8")}
RANGES = {"mp": (0.5, 8), "ctx": (2048, 262144), "temp": (0, 2), "max_tokens": (64, 32768), "gpu_layers": (0, 999),
          "image_min": (1, 16384), "image_max": (1, 16384), "dry": (0, 1000)}
STAMP = re.compile(r"(?<![A-Za-z])(?:YYYY|MO|DD|HH|MM|SS)+(?![A-Za-z])")


def folder_name(pattern):
    now = datetime.now()
    parts = {"YYYY": "%Y", "MO": "%m", "DD": "%d", "HH": "%H", "MM": "%M", "SS": "%S"}
    return STAMP.sub(lambda m: re.sub("YYYY|MO|DD|HH|MM|SS", lambda t: now.strftime(parts[t[0]]), m[0]), pattern)


def check_settings(new):
    out = {}
    for key, default in DEFAULTS.items():
        v = new.get(key, default)
        if key in RANGES:
            v, (low, high) = float(v), RANGES[key]
            if not low <= v <= high:
                raise ValueError(f"{key} must be from {low} to {high}")
            out[key] = v if key in ("mp", "temp") else int(v)
        else:
            out[key] = str(v)
    if out["image_min"] > out["image_max"]:
        raise ValueError("The smallest image tokens cannot be more than the largest")
    if out["webp"] != "lossless" and not (out["webp"].isdigit() and 1 <= int(out["webp"]) <= 100):
        raise ValueError("WebP quality must be lossless or 1 to 100")
    if out["flash_attn"] not in ("on", "off", "auto"):
        raise ValueError("Unknown flash attention setting")
    if not out["folder"].strip() or re.search(r'[<>:"/\\|?*\x00-\x1f]|[. ]$', out["folder"]):
        raise ValueError('The folder name cannot be empty, end in a dot or space, or have any of < > : " / \\ | ? *')
    for key in ("prompt_bbox", "prompt_captions"):
        if not out[key].strip():
            raise ValueError("The prompt is empty")
    return out


def load_settings():
    try:
        return check_settings(json.loads(SETTINGS.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return dict(DEFAULTS)


def check_paths(cfg):
    """The server program, the model and its vision part. Apart from check_settings: a drive that is away must not
    make the saved settings unreadable."""
    server = Path(cfg["llama"])
    server = server / "llama-server.exe" if server.suffix.lower() != ".exe" else server
    files = {"llama-server.exe": server, "The model": Path(cfg["model"]), "The vision file": Path(cfg["mmproj"])}
    for what, path in files.items():
        if not path.is_file():
            raise ValueError(f"{what} is not there: {path}")
    return files.values()


def save_settings(new):
    for key in ("llama", "model", "mmproj"):
        if key in new:
            new[key] = str(new[key]).strip().strip('"')
    new = check_settings(new)
    check_paths(new)
    SETTINGS.write_text(json.dumps({k: v for k, v in new.items() if v != DEFAULTS[k]}, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- images

def load(path):
    return ImageOps.exif_transpose(Image.open(path))


def rgb(im):
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = im.convert("RGBA")
        return Image.alpha_composite(Image.new("RGBA", im.size, "white"), im).convert("RGB")
    return im.convert("RGB")


def crop_box(crop, w, h):
    x, y, cw, ch = crop
    left, top = min(w - 1, round(x * w)), min(h - 1, round(y * h))
    return left, top, min(w, left + max(1, round(cw * w))), min(h, top + max(1, round(ch * h)))


def make_webp(task):
    """One image: crop, then shrink to the megapixels (never enlarge), save. Runs in its own process."""
    src, dst, crop, mp, quality = task
    try:
        im = load(src)
        im = rgb(im.crop(crop_box(crop, *im.size)))  # transparency becomes white: the caption and the trainer see the same
        k = min(1, (mp * 1e6 / (im.width * im.height)) ** 0.5, 16383 / im.width, 16383 / im.height)  # 16383: webp's limit
        if k < 1:
            im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
        if quality == "lossless":
            im.save(dst, "WEBP", lossless=True, quality=60, method=4)  # here quality is only the effort
        else:
            im.save(dst, "WEBP", quality=int(quality), method=4)
    except Exception as e:
        return f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- the model

def kill_with_us(proc):
    """Windows ends the model server whenever this program ends, even if it crashes: no GPU memory left behind."""
    k = ctypes.windll.kernel32
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    handle = k.CreateJobObjectW(None, None)
    info = (ctypes.c_byte * 144)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
    if not (k.SetInformationJobObject(handle, 9, info, 144) and k.AssignProcessToJobObject(handle, int(proc._handle))):
        proc.kill()
        raise RuntimeError("could not tie the model server to this program")
    return handle


class Model:
    def __init__(self, cfg):
        self.cfg = cfg

    def __enter__(self):
        cfg = self.cfg
        server, model, mmproj = check_paths(cfg)
        # MiB: the files, about 1500 to work in, and a quarter for every token of context (as the 32B takes)
        need = (model.stat().st_size + mmproj.stat().st_size) // 2**20 + 1500 + cfg["ctx"] // 4
        free = int(subprocess.check_output(["nvidia-smi", "-i", GPU, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                                           creationflags=NO_WINDOW))
        if free < need and cfg["gpu_layers"] >= 99:  # with fewer layers part of it stays in system memory
            raise RuntimeError(f"The 5090 has {free / 1024:.0f} GB free and the model needs {need / 1024:.0f} GB. Close what is using it and try again.")
        env = {**os.environ, "CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": GPU}
        self.log = open(HERE / "llama.log", "w")
        self.p = subprocess.Popen([str(server), "-m", str(model), "--mmproj", str(mmproj), "-ngl", str(cfg["gpu_layers"]), "-fa", cfg["flash_attn"], "--jinja",
                                   "-c", str(cfg["ctx"]), "-np", "1", "--host", "127.0.0.1", "--port", str(PORT + 1),
                                   "--image-min-tokens", str(cfg["image_min"]), "--image-max-tokens", str(cfg["image_max"]),
                                   *[a.strip('"') for a in shlex.split(cfg["extra"], posix=False)]],
                                  env=env, stdout=self.log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        self.job = kill_with_us(self.p)
        global server_proc
        server_proc = self.p
        try:
            while not cancel.is_set():
                if self.p.poll() is not None:
                    raise RuntimeError("The model did not start, see llama.log")
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{PORT + 1}/health", timeout=2)
                    break
                except OSError:
                    time.sleep(0.5)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.p.kill()
        self.p.wait()
        self.log.close()

    def ask(self, im, prompt, schema=None, retry=False):
        buf = io.BytesIO()
        im.thumbnail((2048, 2048))
        im.save(buf, "JPEG", quality=95)
        body = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}},
            {"type": "text", "text": prompt}]}], "temperature": max(0.4, self.cfg["temp"]) if retry else self.cfg["temp"], "max_tokens": self.cfg["max_tokens"]}
        if n := self.cfg["dry"]:  # ming-lora's penalty against repeating itself, from runs of n tokens
            body.update(dry_multiplier=0.8 if n < 25 else 3.0, dry_base=1.75, dry_allowed_length=n, dry_penalty_last_n=8192, dry_sequence_breakers=["\n"])
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "caption", "strict": True, "schema": schema}}
        req = urllib.request.Request(f"http://127.0.0.1:{PORT + 1}/v1/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        choice = json.load(urllib.request.urlopen(req, timeout=600))["choices"][0]
        text = (choice["message"]["content"] or "").strip()
        if choice["finish_reason"] != "stop" or not text:
            raise ValueError("the caption was cut off or empty")
        return text


# ---------------------------------------------------------------- Ideogram JSON

def obj(**props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


MAX_ELEMENTS = 30  # without a limit the model can list a crowd person by person and never finish
STR = {"type": "string", "minLength": 1}
PALETTE = {"type": "array", "items": {"type": "string", "pattern": "^#[0-9A-F]{6}$"}, "minItems": 1, "maxItems": 16}
BOX = {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 1000}, "minItems": 4, "maxItems": 4}
SCHEMA = obj(
    high_level_description=STR,
    style_description={"anyOf": [
        obj(aesthetics=STR, lighting=STR, photo=STR, medium={"const": "photograph"}, color_palette=PALETTE),
        obj(aesthetics=STR, lighting=STR, medium={"enum": ["illustration", "3d_render", "painting", "graphic_design"]},
            art_style=STR, color_palette=PALETTE)]},
    compositional_deconstruction=obj(background=STR, elements={"type": "array", "items": {"anyOf": [
        obj(type={"const": "obj"}, bbox=BOX, desc=STR), obj(type={"const": "obj"}, desc=STR),  # a box is optional
        obj(type={"const": "text"}, bbox=BOX, text=STR, desc=STR), obj(type={"const": "text"}, text=STR, desc=STR)]},
        "maxItems": MAX_ELEMENTS}))


def ratio(w, h):
    """W:H with small numbers, as Ideogram's captions have it."""
    g = gcd(w, h)
    if max(w, h) // g <= 16:
        return f"{w // g}:{h // g}"
    q = min(range(1, 17), key=lambda q: abs(max(1, round(w / h * q)) / q - w / h))
    return f"{max(1, round(w / h * q))}:{q}"


def bbox_caption(model, im, retry):
    prompt = model.cfg["prompt_bbox"].replace("{{aspect_ratio}}", ratio(*im.size))
    data = json.loads(model.ask(im, prompt, SCHEMA, retry))
    for el in data["compositional_deconstruction"]["elements"]:
        if "bbox" in el:  # the model answers x1,y1,x2,y2; Ideogram wants y1,x1,y2,x2
            x1, y1, x2, y2 = el["bbox"]
            (x1, x2), (y1, y2) = sorted((x1, x2)), sorted((y1, y2))
            if x1 < x2 and y1 < y2:
                el["bbox"] = [y1, x1, y2, x2]
            else:
                del el["bbox"]
    return data


def text_caption(model, im, retry):
    return model.ask(im, model.cfg["prompt_captions"], None, retry)


def write_caption(webp, caption):
    if isinstance(caption, str):
        webp.with_suffix(".txt").write_text(caption, encoding="utf-8")
    else:
        webp.with_suffix(".json").write_text(json.dumps(caption, ensure_ascii=False, indent=2), encoding="utf-8")


def edited_element(e):
    """A box as the review sends it, checked and in Ideogram's key order."""
    out = {"type": e["type"]}
    if e["type"] not in ("obj", "text"):
        raise ValueError("Unknown box type")
    if e.get("bbox"):
        y1, x1, y2, x2 = box = [int(v) for v in e["bbox"]]
        if not (0 <= y1 < y2 <= 1000 and 0 <= x1 < x2 <= 1000):
            raise ValueError("A box is outside its image")
        out["bbox"] = box
    for key in ("text", "desc") if e["type"] == "text" else ("desc",):
        out[key] = str(e[key]).strip()
        if not out[key]:
            raise ValueError("A box has no caption")
    return out


def save_edits(items):
    todo = []
    for item in items:  # everything is checked before anything is written
        r = results[int(item["i"])]
        if r["kind"] == "captions":
            if not item["text"].strip():
                raise ValueError(f"{r['name']} has no caption")
            todo.append((r, item["text"].strip(), item["text"].strip()))
        else:
            data = json.loads(json.dumps(r["original"]))
            data["compositional_deconstruction"]["elements"] = [edited_element(e) for e in item["elements"]]
            todo.append((r, data, item["elements"]))
    for r, caption, edits in todo:
        write_caption(r["file"], caption)
        r["saved"] = edits  # so a reloaded page shows them, not the original


# ---------------------------------------------------------------- the job

def run_job(src, names, crops, fmt, cfg):
    try:
        base = src / folder_name(cfg["folder"])
        out, n = base, 2
        while out.exists():
            out, n = base.with_name(f"{base.name}-{n}"), n + 1
        out.mkdir()
        job.update(out=str(out))
        stems, tasks, files = set(), [], []
        for name in names:
            p = Path(name)
            stem = p.stem if p.stem.lower() not in stems else f"{p.stem}_{p.suffix[1:]}"
            stems.add(stem.lower())
            files.append((name, out / f"{stem}.webp"))
            tasks.append((str(src / name), str(files[-1][1]), crops.get(name, [0, 0, 1, 1]), cfg["mp"], cfg["webp"]))
        good = []
        with Pool(min(32, len(tasks))) as pool:
            for (name, dst), err in zip(files, pool.imap(make_webp, tasks)):
                if cancel.is_set():
                    break
                job["done"] += 1
                job["errors"].append(f"{name}: {err}") if err else good.append((name, dst))
        if not cancel.is_set() and good:
            job.update(stage="model", done=0, total=len(good))
            with Model(cfg) as model:
                job.update(stage="captions")
                make = bbox_caption if fmt == "bbox" else text_caption
                for name, dst in good:
                    caption = None
                    for retry in (False, True):
                        if cancel.is_set():
                            break
                        try:
                            caption = make(model, rgb(Image.open(dst)), retry)
                            write_caption(dst, caption)
                            break
                        except Exception as e:
                            if retry and not cancel.is_set():
                                job["errors"].append(f"{name}: no caption ({e})")
                    if cancel.is_set():
                        break
                    if model.p.poll() is not None:
                        raise RuntimeError("The model stopped, see llama.log")
                    results.append({"name": name, "file": dst, "kind": fmt, "original": caption})
                    job["done"] += 1
        job.update(stage="stopped" if cancel.is_set() else "finished")
    except Exception as e:
        job["errors"].append(str(e))
        job.update(stage="failed")


# ---------------------------------------------------------------- the page

# the Windows picker for a folder or a GGUF, opened where the field points now
PICK = """import os, sys, tkinter as t, tkinter.filedialog as f
r = t.Tk(); r.withdraw(); r.attributes('-topmost', 1)
kind, at = sys.argv[1:]
at = at if os.path.isdir(at) else os.path.dirname(at)
got = f.askopenfilename(parent=r, initialdir=at, filetypes=[('GGUF', '*.gguf')]) if kind == 'gguf' else f.askdirectory(parent=r, initialdir=at)
sys.stdout.buffer.write((os.path.normpath(got) if got else '').encode())"""


def open_folder(path):
    global folder, images
    folder = Path(path)
    if not path or not folder.is_dir():
        raise ValueError("That folder does not exist")
    names = sorted((p.name for p in folder.iterdir() if p.is_file() and p.suffix.lower() in EXTS), key=str.lower)
    found, images = [], []
    for name in names:
        try:
            with Image.open(folder / name) as im:
                w, h = im.size
                if im.getexif().get(274, 1) >= 5:  # a photo stored on its side
                    w, h = h, w
            found.append({"name": name, "w": w, "h": h})
            images.append(name)
        except Exception:
            pass  # not a readable image
    if not found:
        raise ValueError("No images in that folder")
    return {"images": found, "skipped": [n for n in names if n not in images]}


def preview(path):
    im = Image.open(path)
    im.draft("RGB", (1200, 1200))
    im = ImageOps.exif_transpose(im)
    im.thumbnail((1200, 1200))
    buf = io.BytesIO()
    rgb(im).save(buf, "JPEG", quality=85)
    return buf.getvalue()


def result_list():
    out = []
    for r in results:
        with Image.open(r["file"]) as im:
            out.append({"name": r["file"].name, "w": im.width, "h": im.height, "kind": r["kind"], "original": r["original"], "saved": r.get("saved")})
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, data, kind="application/json", code=200):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        """Only this page: other sites open in the browser must not reach local files."""
        own = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in own and (not origin or urlparse(origin).netloc in own)

    def handle_one(self, fn):
        try:
            self.send({"error": "refused"}, code=403) if not self.allowed() else fn()
        except ConnectionError:
            pass
        except Exception as e:
            self.send({"error": str(e)}, code=400)

    def do_GET(self):
        self.handle_one(self.get)

    def do_POST(self):
        self.handle_one(self.post)

    def get(self):
        url = urlparse(self.path)
        if url.path == "/":
            self.send(PAGE, "text/html; charset=utf-8")
        elif url.path == "/job":
            self.send(job)
        elif url.path in ("/img", "/out"):
            i = int(parse_qs(url.query)["i"][0])
            self.send(preview(folder / images[i] if url.path == "/img" else results[i]["file"]), "image/jpeg")
        elif url.path == "/results":
            self.send(result_list())
        elif url.path == "/settings":
            self.send({"now": load_settings(), "defaults": DEFAULTS})
        else:
            self.send({"error": "not found"}, code=404)

    def post(self):
        global job
        a = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path == "/pick":
            r = subprocess.run([sys.executable, "-c", PICK, "gguf" if a.get("kind") == "gguf" else "folder", str(a.get("at", ""))], capture_output=True, creationflags=NO_WINDOW)
            self.send({"path": r.stdout.decode()})
        elif self.path == "/open":
            self.send(open_folder(a["path"].strip().strip('"')))
        elif self.path == "/start":
            with job_lock:
                if job["stage"] in ("images", "model", "captions"):
                    raise ValueError("Already running")
                if a["format"] not in ("bbox", "captions"):
                    raise ValueError("Unknown format")
                cancel.clear()
                results.clear()
                job = {"stage": "images", "done": 0, "total": len(images), "errors": [], "out": ""}
                threading.Thread(target=run_job, args=(folder, list(images), a["crops"], a["format"], load_settings()), daemon=True).start()
            self.send({})
        elif self.path == "/settings":
            save_settings(a)
            self.send({})
        elif self.path == "/save":
            save_edits(a["items"])
            self.send({})
        elif self.path == "/stop":
            cancel.set()
            if server_proc:
                server_proc.kill()  # frees the GPU now, not after the current image
            self.send({})
        elif self.path == "/show":
            os.startfile(job["out"])
            self.send({})
        else:
            self.send({"error": "not found"}, code=404)


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # or Windows lets a second copy share the port, and either one answers


def start_server():
    """On the first free port, so a second copy does not mix with the first."""
    global PORT
    for PORT in range(PORT, PORT + 20, 2):  # the model server takes the port after it
        try:
            return Server(("127.0.0.1", PORT), Handler)
        except OSError:
            pass
    sys.exit("No free port")


if __name__ == "__main__":
    freeze_support()
    server = start_server()
    print(f"ai-cap: http://127.0.0.1:{PORT}  (close this window to quit)")
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
