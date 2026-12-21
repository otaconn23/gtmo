from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv, ctypes, hashlib, json, os, re, shutil, subprocess, sys, threading, time, zipfile
from ctypes import wintypes
from datetime import datetime, timedelta, timezone

APP_VERSION = "0.4.0"

QDIR = os.path.join(os.path.expanduser("~"), "Desktop", "Google Photos")
EXIF = os.path.join(os.path.expanduser("~"), "Downloads", "exiftool", "exiftool.exe")
Z7D = r"C:\Program Files\7-Zip"
DUPD, LOGP = "Duplicates", os.path.join(QDIR, "log.txt")
MCSV, LFILE = "missing.csv", "rename_ledger.json"
VEXT = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".wmv", ".webm"}
SEXT = {".csv", ".ps1", ".py", ".txt", ".log", ".ini"}
FNDTR = (
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[\s_\-T]?([01]\d|2[0-3])[:_\-.]?([0-5]\d)[:_\-.]?([0-5]\d)(?!\d)"),
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12]\d|3[01])[\s_T]+([01]\d|2[0-3])[:.\-]([0-5]\d)(?:[:.\-]([0-5]\d))?(?!\d)"),
)
FNDR = (
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)"),
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12]\d|3[01])(?!\d)"),
)
TSR = (re.compile(r'"photoTakenTime"\s*:\s*\{[^}]*?"timestamp"\s*:\s*"(-?\d+)"'), re.compile(r'"creationTime"\s*:\s*\{[^}]*?"timestamp"\s*:\s*"(-?\d+)"'))
FMT, RTAG, VTAG = "%Y:%m:%d %H:%M:%S", ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate", "ModifyDate"), ("DateTimeOriginal", "CreateDate", "ModifyDate", "TrackCreateDate", "TrackModifyDate", "MediaCreateDate", "MediaModifyDate")
LKEY = "key: 1=no csv/fn/json/exif date | 4=flatten err | 5=sync err"

R, B, D, C, G, Y, E, U, K = "\x1b[0m", "\x1b[1m", "\x1b[2m", "\x1b[36m", "\x1b[32m", "\x1b[33m", "\x1b[31m", "\x1b[34m", "\x1b[K"
say = lambda s: print(s, flush=True)
def msg(a, b=None, t="i"):
    say({"s": f"  {C}{B}▸{R} {B}{a}{R}", "b": f"    {C}•{R} {D}{a}:{R} {b}", "w": f"\n    {Y}! {a}{R}", "e": f"\n    {E}✕ {a}{R}"}.get(t, f"    {D}{a}{R}"))

def tf(fn, *a, d=None):
    try: return fn(*a)
    except OSError: return d

if os.name == "nt":
    K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    CFW, SFT, CH = K32.CreateFileW, K32.SetFileTime, K32.CloseHandle
    CFW.argtypes, CFW.restype = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE], wintypes.HANDLE
    SFT.argtypes, SFT.restype = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)], wintypes.BOOL
    CH.argtypes, CH.restype = [wintypes.HANDLE], wintypes.BOOL
    E1601 = datetime(1601, 1, 1, tzinfo=timezone.utc)

class Itm:
    __slots__ = ("pth", "nam", "onam", "opth", "sz", "nst", "alb", "jpth", "sha", "dt", "frj", "dup")
    def __init__(self, pth, nam, sz, nst, alb=None):
        self.pth = self.opth = pth; self.nam = self.onam = nam; self.sz, self.nst, self.alb = sz, nst, alb
        self.jpth = self.sha = self.dt = None; self.frj = self.dup = False

class Bar:
    def __init__(self, lbl, tot): self.lbl, self.tot, self.dn, self.lk = lbl, max(0, tot), 0, threading.Lock()
    def upd(self, dn=None, dl=0):
        if self.tot <= 0: return
        with self.lk:
            self.dn = max(0, min(self.tot, self.dn + dl if dn is None else dn))
            sys.stdout.write(f"\r  {C}{B}▸{R} {U}{self.lbl:<24}{R} {G}{B}{(self.dn/self.tot)*100:5.1f}%{R} {D}({self.dn:,}/{self.tot:,}){R}{K}")
            sys.stdout.flush()
    def fin(self):
        if self.tot > 0: self.upd(self.tot); say("")

def setft(pth, dt):
    if os.name != "nt": ts = dt.timestamp(); os.utime(pth, (ts, ts)); return
    u = (dt.astimezone() if dt.tzinfo is None else dt).astimezone(timezone.utc)
    ns = (((u - E1601).days * 86_400 + (u - E1601).seconds) * 1_000_000 + (u - E1601).microseconds) * 10
    ft = wintypes.FILETIME(ns & 0xFFFFFFFF, (ns >> 32) & 0xFFFFFFFF)
    h = CFW(pth, 0x0100, 3, None, 3, 0x02000000, None)
    if h == wintypes.HANDLE(-1).value: raise OSError(ctypes.get_last_error(), f"CreateFileW {pth}")
    try:
        if not SFT(h, ctypes.byref(ft), None, ctypes.byref(ft)): raise OSError(ctypes.get_last_error(), f"SetFileTime {pth}")
    finally: CH(h)

class ExifS:
    def __init__(self, exe, tmo=240.0): self.exe, self.tmo, self.prc = exe, tmo, None; self.srt()
    def srt(self):
        self.prc = subprocess.Popen([self.exe, "-stay_open", "True", "-@", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    def rst(self): self.cls(); self.srt()
    def run(self, lns):
        if not self.prc or self.prc.poll() is not None: self.srt()
        out, rdy = [], threading.Event()
        def rd():
            try:
                for ln in self.prc.stdout:
                    if ln.strip() == "{ready}": return
                    out.append(ln.rstrip("\r\n"))
            except Exception: pass
            finally: rdy.set()
        threading.Thread(target=rd, daemon=True).start()
        try: self.prc.stdin.write("".join(f"{x}\n" for x in lns) + "-echo3\n{ready}\n-execute\n"); self.prc.stdin.flush()
        except OSError: self.rst(); return ""
        if not rdy.wait(timeout=self.tmo): msg("ExifTool timeout; restarting...", t="w"); self.rst(); return ""
        return "\n".join(out)
    def cls(self):
        if self.prc and self.prc.poll() is None:
            try: self.prc.stdin.write("-stay_open\nFalse\n"); self.prc.stdin.flush(); self.prc.wait(timeout=2.0)
            except Exception: tf(self.prc.kill)
        self.prc = None

def detslb(tr, fp):
    try: ps = os.path.relpath(os.path.abspath(fp), os.path.abspath(tr)).split(os.sep)
    except ValueError: return None
    ls = [p.lower() for p in ps]
    if "google photos" in ls and (i := ls.index("google photos")) + 1 < len(ps) - 1: return ps[i + 1]
    return ps[0] if len(ps) > 1 else None

class JIdx:
    def __init__(self, ens): self.ex = {jn.lower(): fp for fp, jn in ens}
    def fnd(self, nam, stm):
        nl, bl = nam.lower(), stm.lower()
        return next((self.ex[c] for c in (f"{nl}.supplemental-metadata.json", f"{nl}.json", f"{bl}.supplemental-metadata.json", f"{bl}.json") if c in self.ex), None)

def dtiso(ta, om):
    if not ta: return None
    try:
        dt = datetime.fromisoformat(str(ta).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        if om is not None and str(om).strip() != "": dt += timedelta(milliseconds=int(float(str(om).strip())))
        return dt.replace(tzinfo=None)
    except Exception: return None

def szint(v):
    try: return int(float(s)) if (s := (v or "").strip()) else None
    except ValueError: return None

def fcsvs(qd):
    return [e.path for e in os.scandir(qd) if e.is_file(follow_symlinks=False) and e.name.lower().endswith(".csv") and e.name.lower() not in ("log.txt", MCSV.lower())] if os.path.isdir(qd) else []

def ldcsv(qd):
    idx = defaultdict(list)
    for cp in fcsvs(qd):
        try:
            with open(cp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                for rw in csv.DictReader(f):
                    if (fn := (rw.get("fileName") or "").strip().lower()) and (dt := dtiso(rw.get("takenAt"), rw.get("timezoneOffsetMs"))):
                        idx[fn].append((dt, szint(rw.get("sizeBytes"))))
        except Exception: pass
    return idx

def lkcsv(idx, nam, sz):
    if not (ms := idx.get(nam.strip().lower())): return None
    return next((d for d, s in ms if sz is not None and s == sz), ms[0][0])

def pfndt(nam):
    for pats, tail in ((FNDTR, ()), (FNDR, (0, 1, 0))):
        for p in pats:
            if m := p.search(nam):
                try: return datetime(*(int(v) if v else 0 for v in m.groups()), *tail)
                except ValueError: pass
    return None

def pjts(jp):
    try:
        raw = open(jp, "r", encoding="utf-8", errors="replace").read()
        for p in TSR:
            if (m := p.search(raw)) and -2_208_988_800 <= (ts := int(m.group(1))) <= 4_102_444_800: return ts
        if isinstance(d := json.loads(raw), dict):
            for k in ("photoTakenTime", "creationTime"):
                if isinstance(b := d.get(k), dict) and b.get("timestamp") is not None and not isinstance(b.get("timestamp"), bool) and -2_208_988_800 <= (ts := int(str(b["timestamp"]).strip())) <= 4_102_444_800: return ts
    except Exception: pass
    return None

def sha256(p):
    try:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            while ch := f.read(524288): h.update(ch)
        return h.hexdigest()
    except OSError: return None

def udest(td, nam, usd, cch, ren=True, mk=False):
    if mk: os.makedirs(td, exist_ok=True)
    cnd = os.path.join(td, nam)
    if cnd.lower() not in usd: usd.add(cnd.lower()); return cnd
    if not ren: raise FileExistsError(f"Duplicate exists: {cnd}")
    st, ex = os.path.splitext(nam); ky = f"{st.lower()}|{ex.lower()}"; i = max(1, cch.get(ky, 1))
    while (alt := os.path.join(td, f"{st}_{i}{ex}")).lower() in usd: i += 1
    usd.add(alt.lower()); cch[ky] = i + 1; return alt

def rpool(fn, itms, wrk, lbl, ufn=lambda _: 1, tot=None):
    b, dn, out = Bar(lbl, len(itms) if tot is None else tot), 0, []
    b.upd(0)
    with ThreadPoolExecutor(max_workers=wrk) as pl:
        fs = {pl.submit(fn, x): x for x in itms}
        for f in as_completed(fs): x = fs[f]; out.append((x, f.result())); dn += ufn(x); b.upd(dn)
    b.fin(); return out

def rchk(exe, chk):
    fnd, s = {}, ExifS(exe)
    try: raw = s.run(["-charset", "filename=UTF8", "-json", "-fast2", "-m", "-d", FMT, *(f"-{t}" for t in RTAG), *chk])
    finally: s.cls()
    if raw.strip():
        try:
            for r in json.loads(raw):
                if isinstance(r, dict) and (sr := r.get("SourceFile")) and (vl := next((r.get(t) for t in RTAG if r.get(t)), None)):
                    try: fnd[os.path.abspath(sr).lower()] = datetime.strptime(str(vl).strip(), FMT)
                    except ValueError: pass
        except Exception: pass
    return fnd

rexe = lambda exf: exf if (exf and os.path.isfile(exf)) else shutil.which("exiftool")
clntmp = lambda qd: [tf(os.remove, os.path.join(dp, fn)) for dp, _, fs in os.walk(qd) for fn in fs if "_exiftool_tmp" in fn]
pbul = lambda rows: [msg(k, v, "b") for k, v in rows]
ap = lambda p: os.path.abspath(p).lower()
fmtb = lambda s: f"{s:,} B" if s is not None else "n/a"

def wlog(qd, rws, lmt, lp, mlb, kln, clb):
    shw = rws if lmt is None else rws[:lmt]
    with open(lp, "w", encoding="utf-8") as f:
        f.write("\n".join([f"ts={datetime.now().isoformat(timespec='seconds')} | mode={mlb} | dir={qd} | {clb}={len(rws)} | logged={len(shw)}", kln] + shw) + "\n")

def resbin(raw, dflt, names):
    s = raw.strip().strip('"').strip("'") if raw.strip() else dflt
    return next((fp for c in names if os.path.isfile(fp := os.path.join(s, c))), None) if os.path.isdir(s) else (s if os.path.isfile(s) else None)

def wmedia(qd):
    med, jcnt = [], 0
    for dp, _, fs in os.walk(qd):
        for fn in fs:
            lo = fn.lower()
            if "_exiftool_tmp" in lo or os.path.splitext(lo)[1] in SEXT: continue
            if lo.endswith(".json"): jcnt += 1
            elif (sz := tf(os.path.getsize, fp := os.path.join(dp, fn))) is not None: med.append((fp, fn, sz, lo))
    return med, jcnt

def vmeta(qd, lmt=None, lp=LOGP, exf=EXIF):
    say(f"\n  {C}{B}VERIFY RUN{R} {D}— checking CSV metadata & rename ledger{R}")
    if not os.path.isdir(qd): msg(f"Folder not found: {qd}", t="e"); return False
    cfs = fcsvs(qd)
    if not cfs: msg(f"No CSV metadata files found in {qd}", t="w"); return False
    recs, fns = [], []
    for cp in cfs:
        try:
            with open(cp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                rd = csv.DictReader(f)
                fns.extend(c for c in (rd.fieldnames or ()) if c not in fns)
                for i, rw in enumerate(rd, 1):
                    if fn := (rw.get("fileName") or "").strip():
                        recs.append({"csv": os.path.basename(cp), "row": i, "raw": dict(rw), "name": fn, "nl": fn.lower(), "sz": szint(rw.get("sizeBytes")), "dt": dtiso(rw.get("takenAt"), rw.get("timezoneOffsetMs"))})
        except Exception: pass
    ljp = os.path.join(qd, LFILE)
    ldg = [r for r in json.loads(open(ljp, "r", encoding="utf-8", errors="replace").read()) if isinstance(r, dict) and r.get("final_name")] if os.path.isfile(ljp) else []
    msg(f"Checking {len(cfs):,} CSV(s) ({len(recs):,} rows) & {len(ldg):,} ledger entry(ies)")

    med, jcnt = wmedia(qd)
    bx, lo = defaultdict(list), defaultdict(list)
    for e in med: bx[e[3]].append(e)
    for le in ldg:
        if on := (le.get("original_name") or "").strip().lower(): lo[on].append(le)

    mtc, mis, szd, lht, dtr = set(), [], {}, 0, 0
    for rc in recs:
        dtr += int(rc["dt"] is not None)
        cnd, vl = bx.get(rc["nl"]) or [], False
        if not cnd:
            cnd = [mf for h in lo.get(rc["nl"], ()) for fl, pl in (((h.get("final_name") or "").strip().lower(), (h.get("final_path") or "").strip().lower()),) for mf in med if mf[3] == fl or (pl and ap(mf[0]) == ap(pl))]
            vl = bool(cnd)
        if not cnd: mis.append(rc); continue
        if rc["sz"] is not None:
            if (ht := next((m for m in cnd if m[2] == rc["sz"]), None)) is not None: mtc.add(ap(ht[0])); lht += int(vl)
            else: szd[id(rc)] = cnd[0][2]; mis.append(rc)
        else: mtc.add(ap(cnd[0][0])); lht += int(vl)

    mcp = os.path.join(qd, MCSV)
    with open(mcp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(fns) + [c for c in ("sourceCsv", "sourceRow", "matchStatus") if c not in fns], extrasaction="ignore"); w.writeheader()
        for rc in mis: w.writerow({**rc["raw"], "sourceCsv": rc["csv"], "sourceRow": rc["row"], "matchStatus": f"SIZE_MISMATCH(local={szd[id(rc)]})" if id(rc) in szd else "NOT_FOUND"})

    ext = [(fp, fn, sz) for fp, fn, sz, _ in med if ap(fp) not in mtc]
    exe = rexe(exf)
    emb = {}
    if exe and ext:
        ep = [fp for fp, _, _ in ext]
        for _, fnd in rpool(lambda c: rchk(exe, c), [ep[i:i+500] for i in range(0, len(ep), 500)], min(4, (len(ep)+499)//500), "Auditing extra files", len, len(ep)): emb.update(fnd)
    na = [fn for fp, fn, _ in ext if pfndt(fn) is None and ap(fp) not in emb]
    rep = [f"{'SIZE_DIFF' if id(r) in szd else 'MISS_CSV'} | {r['csv']}:{r['row']} | {r['name']} | {fmtb(r['sz'])}" + (f" vs local={szd[id(r)]:,} B" if id(r) in szd else "") for r in mis] + [f"EXTRA_LOCAL | {fp} | {sz:,} B" for fp, _, sz in ext]
    wlog(qd, rep, lmt, lp, "VERIFY", "key: MISS_CSV=in CSV not local | SIZE_DIFF=size differs | EXTRA_LOCAL=local not in CSV", "issues")
    say(f"\n  {G}{B}Verification Summary:{R}")
    pbul((("Target folder", qd), ("CSV files read", f"{len(cfs):,}"), ("Total CSV rows", f"{len(recs):,}"), ("CSV rows with takenAt", f"{dtr:,}"), ("Local media files", f"{len(med):,}"), ("Remaining JSON sidecars", f"{jcnt:,}"), ("CSV rows matched", f"{len(recs)-len(mis):,}"), ("Matched via ledger", f"{lht:,}"), ("Unmatched rows", f"{len(mis):,}"), ("Size mismatches", f"{len(szd):,}"), ("Extra local media", f"{len(ext):,}"), ("Extra (no fn/EXIF)", f"{len(na):,}" if exe else f"{len([fn for _, fn, _ in ext if pfndt(fn) is None]):,} (no fn)"), ("Missing CSV", mcp), ("Audit log", lp)))
    return True

def rpass(qd, dry, bvid=True, dmod="1", lmt=None, lp=LOGP, z7e=None, exf=EXIF):
    os.makedirs(qd, exist_ok=True); clntmp(qd)
    say(f"\n  {Y if dry else G}{B}{'DRY RUN' if dry else 'LIVE RUN'}{R} {D}— {'preview only' if dry else 'resolving dates, flattening into album folders & stamping'}{R}")
    exe = rexe(exf)
    if not dry and not exe: msg(f"Missing ExifTool ({exf or EXIF}).", t="e"); return False
    gidx = ldcsv(qd)
    if gidx: msg(f"Loaded GPTK CSV dates for {len(gidx):,} file names")
    ljp = os.path.join(qd, LFILE)
    ldg, lrs = [], []
    skp = lambda it, c: f"{c} | {it.pth} | {round(it.sz/1024):,} KB"
    cod = lambda *cs: "".join(dict.fromkeys(str(x) for x in cs if x))[:5].ljust(5, "_")

    try:
        msg("Discovering archives and Takeout folders", t="s")
        zps, tos, ubd, cbd = [], [], defaultdict(set), defaultdict(dict)
        for e in os.scandir(qd):
            ubd[ap(qd)].add(e.path.lower())
            if e.is_file(follow_symlinks=False) and e.name.lower().endswith(".zip"): zps.append(e.path)
            elif e.is_dir(follow_symlinks=False) and (e.name.lower().startswith("takeout-") or e.name.lower() == "takeout"): tos.append(e.path)
        sgs = []
        if zps and not dry:
            zcs = [max(1, len(zipfile.ZipFile(zf, "r").infolist())) if tf(zipfile.is_zipfile, zf, d=False) else 1 for zf in zps]
            bar, lk = Bar("Extracting archives", sum(zcs)), threading.Lock()
            bar.upd(0)
            def ext(zf, zc):
                st = os.path.join(qd, f"_stage_{os.path.splitext(os.path.basename(zf))[0]}_{time.monotonic_ns()}")
                try:
                    os.makedirs(st, exist_ok=True)
                    if z7e:
                        p = subprocess.Popen([z7e, "x", zf, f"-o{st}", "-y", "-bsp1", "-bso0"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                        lst = 0
                        for ln in (p.stdout or ()):
                            if (m := re.search(r"(\d{1,3})%", ln)) and (pct := min(100, int(m.group(1)))) > lst:
                                dl = max(1, int(round(((pct - lst) / 100.0) * zc)))
                                with lk: bar.upd(dl=min(dl, max(0, zc - int(round((lst / 100.0) * zc)))))
                                lst = pct
                        _, se = p.communicate()
                        if p.returncode: raise RuntimeError((se or "").strip() or f"7z {p.returncode}")
                        with lk: bar.upd(dl=max(0, zc - int(round((lst / 100.0) * zc))))
                    else:
                        with zipfile.ZipFile(zf, "r") as zo:
                            for mem in zo.infolist(): zo.extract(mem, st); bar.upd(dl=1)
                    return True, st, zf
                except Exception as ex: shutil.rmtree(st, ignore_errors=True); return False, os.path.basename(zf), str(ex)
            with ThreadPoolExecutor(max_workers=min(3, len(zps))) as pl:
                for f in as_completed([pl.submit(ext, zf, zc) for zf, zc in zip(zps, zcs)]):
                    ok, a, b = f.result()
                    if ok: sgs.append(a)
                    else: msg(f"ZIP {a}: {b}", t="e")
            bar.fin()
        trs = list(sgs) + [d for d in tos if d not in sgs]

        msg("Indexing media and JSON sidecars", t="s")
        itms, ajs, rwj = [], [], defaultdict(list)
        def idx(fp, fn, nst, alb=None):
            lo = fn.lower()
            if "_exiftool_tmp" in lo or os.path.splitext(lo)[1] in SEXT: return
            if lo.endswith(".json"): ajs.append(fp); rwj[os.path.dirname(fp)].append((fp, fn))
            elif (sz := tf(os.path.getsize, fp)) is not None: itms.append(Itm(fp, fn, sz, nst, alb))
        for e in os.scandir(qd):
            if e.is_file(follow_symlinks=False) and not e.name.lower().endswith(".zip"): idx(e.path, e.name, False, None)
        for t in trs:
            if os.path.isdir(t):
                for dp, _, fs in os.walk(t):
                    if os.path.basename(dp).lower() == DUPD.lower(): continue
                    for fn in fs: fp = os.path.join(dp, fn); idx(fp, fn, True, detslb(t, fp))
        jdx = {d: JIdx(es) for d, es in rwj.items()}
        for it in itms:
            if jx := jdx.get(os.path.dirname(it.pth)): it.jpth = jx.fnd(it.nam, os.path.splitext(it.nam)[0])
        rcnt = sum(1 for it in itms if not it.nst)
        if not itms: msg(f"No media files found in {qd}", t="w"); wlog(qd, lrs, lmt, lp, "DRY" if dry else "LIVE", LKEY, "skipped"); return False

        msg("Step 1: Resolving capture dates (GPTK CSV -> filename -> JSON -> EXIF)", t="s")
        rdy, fbs, cnt = [], [], defaultdict(int)
        for it in itms:
            if (gdt := lkcsv(gidx, it.nam, it.sz)) is not None: it.dt, cnt["csv"] = gdt, cnt["csv"] + 1; rdy.append(it)
            elif (fdt := pfndt(it.nam)) is not None: it.dt, it.frj, cnt["fn"] = fdt, bool(it.jpth), cnt["fn"] + 1; rdy.append(it)
            else: fbs.append(it)
        jtg = list({it.jpth for it in fbs if it.jpth})
        tsm = dict(rpool(pjts, jtg, 8, "Reading JSON timestamps")) if jtg else {}
        fbs2 = []
        for it in fbs:
            if it.jpth and (ts := tsm.get(it.jpth)) is not None: it.dt, it.frj, cnt["j"] = datetime.fromtimestamp(ts), True, cnt["j"] + 1; rdy.append(it)
            else: fbs2.append(it)
        emb = {}
        if fbs2 and exe and not dry:
            trd = [it.pth for it in fbs2]
            for _, fnd in rpool(lambda c: rchk(exe, c), [trd[i:i+500] for i in range(0, len(trd), 500)], min(4, (len(trd)+499)//500), "Reading embedded dates", len, len(trd)): emb.update(fnd)
        for it in fbs2:
            if (dt := emb.get(ap(it.pth))) is not None: it.dt, cnt["emb"] = dt, cnt["emb"] + 1; rdy.append(it)
            else: cnt["ndt"] += 1; lrs.append(skp(it, cod("1")))

        msg("Step 2: Flattening into album folders & handling duplicates", t="s")
        bsz = defaultdict(list)
        for it in itms: bsz[it.sz].append(it)
        ssz = [it for g in bsz.values() if len(g) > 1 for it in g]
        if ssz:
            for it, h in rpool(lambda x: sha256(x.pth), ssz, 8, "Hashing same-size files"): it.sha = h
        ssh, aj = set(), set()
        for it in itms:
            if it.sha:
                if it.sha in ssh: it.dup = True
                else: ssh.add(it.sha)
        ad = lambda a: os.path.join(qd, a) if a else qd
        dd = lambda a: os.path.join(ad(a), DUPD)
        mov = drm = dsp = ren = ferr = 0
        kpt, nst = [it for it in itms if not it.nst], [it for it in itms if it.nst]
        for it in kpt:
            if it.jpth: aj.add(it.jpth)
        def rec(it, dst, fin, tg=None):
            r = {"original_name": it.onam, "original_path": it.opth, "final_name": fin, "final_path": dst, "size": it.sz, "resolved_dt": it.dt.strftime(FMT) if it.dt else None}
            if it.alb: r["album"] = it.alb
            if tg: r["kind"] = tg
            ldg.append(r)
        for it in kpt:
            if it.dup and dmod == "2":
                try:
                    d = dd(it.alb)
                    dst = udest(d, it.onam, ubd[ap(d)], cbd[ap(d)], ren=False, mk=not dry)
                    fin = os.path.basename(dst)
                    if not dry: shutil.move(it.pth, dst)
                    it.pth, it.nam = dst, fin; dsp += 1; rec(it, dst, fin, "duplicate_folder")
                except Exception as ex: ferr += 1; lrs.append(skp(it, cod("4"))); msg(f"Dup {it.nam}: {ex}", t="e")
        if nst:
            bar = Bar("Flattening nested media", len(nst)); bar.upd(0)
            for i, it in enumerate(nst, 1):
                try:
                    if it.dup and dmod == "3":
                        drm += 1
                        if not dry: os.remove(it.pth)
                        bar.upd(i); continue
                    tdp = it.dup and dmod == "2"
                    td = dd(it.alb) if tdp else ad(it.alb)
                    sn = it.onam if tdp else it.nam
                    dk = ap(td)
                    dst = udest(td, sn, ubd[dk], cbd[dk], ren=not tdp, mk=not dry)
                    fin = os.path.basename(dst); dr = fin != sn
                    if tdp: dsp += 1
                    else: ren += int(dr); mov += 1
                    if it.jpth and not tdp:
                        aj.add(it.jpth)
                        ald = ad(it.alb); ak = ap(ald)
                        if not dry and os.path.exists(it.jpth):
                            jd = udest(ald, os.path.basename(it.jpth), ubd[ak], cbd[ak], mk=True); shutil.move(it.jpth, jd); it.jpth = jd
                    if not dry: shutil.move(it.pth, dst)
                    it.pth, it.nam = dst, fin
                    if dr or ap(it.opth) != ap(dst) or tdp: rec(it, dst, fin, "duplicate_folder" if tdp else None)
                    kpt.append(it)
                except Exception as ex: ferr += 1; lrs.append(skp(it, cod("4"))); msg(f"Flatten {it.nam}: {ex}", t="e")
                bar.upd(i)
            bar.fin()
        prn = 0
        if not dry:
            for jp in ajs:
                if jp.startswith(qd) and jp not in aj and os.path.basename(jp).lower() != "metadata.json" and os.path.dirname(jp) != qd: tf(os.remove, jp)
            if ldg: json.dump(ldg, open(ljp, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
            for t in trs:
                for dp, _, _ in list(os.walk(t, topdown=False)) + ([(t, [], [])] if os.path.isdir(t) else []):
                    if os.path.isdir(dp) and tf(os.listdir, dp, d=[]) == [] and tf(os.rmdir, dp, d=False) is not False: prn += 1
        dkp, syn, cln, oer = [it for it in kpt if it.dt is not None], 0, 0, 0
        if dkp:
            bkt = defaultdict(list)
            for it in dkp: bkt[it.dt.strftime(FMT)].append(it.pth)
            if not dry and exe:
                for bk, cap, wk, vid, lbl in (({k: [p for p in v if os.path.splitext(p)[1].lower() not in VEXT] for k, v in bkt.items()}, 400, 3, False, "Writing photo metadata"), ({k: [p for p in v if os.path.splitext(p)[1].lower() in VEXT] for k, v in bkt.items()} if bvid else {}, 25, 2, True, "Writing video metadata")):
                    tb = sum(len(fls) for fls in bk.values())
                    if not tb: continue
                    chks, cur, n = [], [], 0
                    for ts, fls in bk.items():
                        if fls:
                            if cur and n + len(fls) > cap: chks.append(cur); cur, n = [], 0
                            cur.append((ts, fls)); n += len(fls)
                    if cur: chks.append(cur)
                    bar = Bar(lbl, tb); bar.upd(0)
                    def mw(gs, v=vid, b=bar):
                        s = ExifS(exe)
                        try:
                            lns, c = ["-charset", "filename=UTF8"], 0
                            for ts, fls in gs:
                                lns.extend(["-overwrite_original", "-q", "-m", *(f"-{t}={ts}" for t in (VTAG if v else ("AllDates",))), *fls, "-execute"]); c += len(fls)
                            s.run(lns); b.upd(dl=c)
                        finally: s.cls()
                    with ThreadPoolExecutor(max_workers=min(wk, len(chks))) as pl:
                        for f in as_completed([pl.submit(mw, g) for g in chks]): f.result()
                    bar.fin()
                clntmp(qd)
            def sync(it):
                rm = False
                try:
                    if not dry:
                        setft(it.pth, it.dt)
                        if it.frj and it.jpth and os.path.exists(it.jpth): os.remove(it.jpth); rm = True
                    elif it.frj and it.jpth: rm = True
                    return True, rm, it.nam, ""
                except Exception: return False, False, it.nam, cod("5")
            for it, (ok, rm, nm, cd) in rpool(sync, dkp, 8, "Syncing OS dates & JSONs"):
                if ok: syn += 1; cln += int(rm)
                else: oer += 1; lrs.append(skp(it, cd)); msg(f"SKIP ({cd}): {nm}", t="w")
        wlog(qd, lrs, lmt, lp, "DRY" if dry else "LIVE", LKEY, "skipped")
        say(f"\n  {G}{B}Summary:{R}")
        pbul((("Target folder", qd), ("ZIP archives", f"{len(zps):,}"), ("Takeout folders", f"{len(tos):,}"), ("Root media", f"{rcnt:,}"), ("Nested media", f"{len(itms)-rcnt:,}"), ("JSON sidecars", f"{len(ajs):,}"), ("Flattened & kept", f"{mov:,}"), ("Duplicates in separate dir", f"{dsp:,}"), ("Duplicates removed", f"{drm:,}"), ("Renamed collisions", f"{ren:,}"), ("Empty folders pruned", f"{prn:,}"), ("From GPTK CSV", f"{cnt['csv']:,}"), ("From filename", f"{cnt['fn']:,}"), ("From JSON", f"{cnt['j']:,}"), ("From embedded tags", f"{cnt['emb']:,}"), ("Unresolved", f"{cnt['ndt']:,}"), ("Synced OS dates", f"{syn:,}"), ("Cleaned JSONs", f"{cln:,}"), ("Skipped", f"{cnt['ndt']+oer+ferr:,}"), ("Skip log", lp)))
        return True
    finally:
        if os.path.isfile(ljp): tf(os.remove, ljp)

def ask(p):
    try: return input(p)
    except KeyboardInterrupt: say(K); return None

def main():
    say(f"\n  {B}GTMO v{APP_VERSION}{R}")
    if (raw := ask(f"  {C}?{R} Folder {D}[{QDIR}]{R}: ")) is None: return
    qd = os.path.abspath(raw.strip().strip('"').strip("'")) if raw.strip() else os.path.abspath(QDIR)
    if (efr := ask(f"  {C}?{R} ExifTool dir/exe {D}[{EXIF}]{R}: ")) is None: return
    exf = resbin(efr, EXIF, ("exiftool.exe", "exiftool"))
    if (z7r := ask(f"  {C}?{R} 7-Zip dir/exe {D}[{Z7D}]{R}: ")) is None: return
    z7e = resbin(z7r, Z7D, ("7z.exe", "7z"))
    lp = os.path.join(qd, "log.txt")
    say(f"\n  {B}Mode:{R}\n    {C}[1]{R} Dry then live {D}(default){R}\n    {C}[2]{R} Live now\n    {C}[3]{R} Dry only\n    {C}[4]{R} Verify CSV")
    if (mr := ask(f"  {C}?{R} [1/2/3/4]: ")) is None: return
    md = mr.strip()
    if (lr := ask(f"  {C}?{R} Log rows to {lp} [1..N/a, default a]: ")) is None: return
    ls = lr.strip().lower()
    lmt = None if (not ls or ls in ("a", "all")) else (max(1, int(ls)) if ls.isdigit() else None)
    if md == "4": vmeta(qd, lmt, lp, exf); return
    say(f"\n  {B}Dups:{R}\n    {C}[1]{R} Keep {D}(default){R}\n    {C}[2]{R} {DUPD} folder\n    {C}[3]{R} Delete")
    if (dr := ask(f"  {C}?{R} [1/2/3, default 1]: ")) is None: return
    dm = dr.strip() if dr.strip() in ("1", "2", "3") else "1"
    if (vr := ask(f"  {C}?{R} Burn video metadata? [Y/n, default Y]: ")) is None: return
    vd = vr.strip().lower() not in ("n", "no")
    if md == "2": rpass(qd, False, vd, dm, lmt, lp, z7e, exf)
    elif md == "3": rpass(qd, True, vd, dm, lmt, lp, z7e, exf)
    elif rpass(qd, True, vd, dm, lmt, lp, z7e, exf) and (go := ask(f"  {C}?{R} Run live? [y/N]: ")) is not None and go.strip().lower() in ("y", "yes"):
        rpass(qd, False, vd, dm, lmt, lp, z7e, exf)

if __name__ == "__main__": main()
