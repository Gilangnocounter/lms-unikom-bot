#!/usr/bin/env python3
"""
Cek LMS UNIKOM (Moodle) harian: cari materi & tugas baru, simpan laporan + file ke Google Drive.

Kredensial cuma dari environment variable (di GitHub Actions: Secrets):
  LMS_NIM, LMS_PASSWORD
  GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN, GDRIVE_FOLDER_ID

Opsional:
  LMS_URL              default https://lms.unikom.ac.id
  LMS_MODE             auto (default) | token | web
  COURSE_IDS           batasi ke id kursus tertentu, pisah koma (mis. 16449,16503)
  MAX_FILE_MB          default 25
  DOWNLOAD_ON_FIRST_RUN  default false (run pertama cuma nyatet baseline, tanpa upload file)
  BACKFILL             true = mode tarik modul lama: upload semua file materi yang belum pernah
                       diupload ke folder "<Matkul>", tanpa mengubah deteksi materi baru.

Semua file materi disimpan di folder "<Matkul>/" langsung di folder Drive. File dari susunan lama
("<tanggal>/<Matkul>/" dan "modul-lama/<Matkul>/") dipindah otomatis ke sana tiap run.
                       Dipakai lewat run manual di tab Actions, tidak pernah di jadwal.
  LOCAL_OUTPUT         kalau diisi folder lokal, hasil disimpan di situ, bukan di Drive (buat tes)

Script ini tidak pernah mencetak password atau token.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse, unquote
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

WIB = ZoneInfo("Asia/Jakarta")
ALLOWED_EXT = {".pdf", ".ppt", ".pptx", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar", ".txt", ".md", ".ipynb", ".py", ".java"}
UA = "Mozilla/5.0 (X11; Linux x86_64) lms-personal-checker/1.0"
STATE_NAME = "state.json"

# ---------------------------------------------------------------- logging aman
_SECRETS: list[str] = []


def redact(text: str) -> str:
    text = str(text)
    for s in _SECRETS:
        if s:
            text = text.replace(s, "***")
    text = re.sub(r"(token|wstoken|password|sesskey|logintoken)=[^&\s]+", r"\1=***", text, flags=re.I)
    return text


class RedactFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


log = logging.getLogger("lms")
_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
_h.addFilter(RedactFilter())
log.addHandler(_h)
log.setLevel(logging.INFO)


# ---------------------------------------------------------------- model data
@dataclass
class FileItem:
    filename: str
    url: str
    size: int = 0
    timemodified: int = 0


@dataclass
class Module:
    course_id: int
    course_name: str
    cmid: int
    modname: str
    name: str
    section: str = ""
    url: str = ""
    files: list[FileItem] = field(default_factory=list)


@dataclass
class Assignment:
    course_id: int
    course_name: str
    cmid: int
    name: str
    due_ts: int | None = None  # epoch detik
    due_text: str = ""
    status_text: str = ""
    submitted: bool = False
    url: str = ""


class LoginError(Exception):
    pass


# ---------------------------------------------------------------- helper tanggal
MONTHS = {
    "january": 1, "januari": 1, "jan": 1,
    "february": 2, "februari": 2, "feb": 2,
    "march": 3, "maret": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5, "mei": 5,
    "june": 6, "juni": 6, "jun": 6,
    "july": 7, "juli": 7, "jul": 7,
    "august": 8, "agustus": 8, "aug": 8, "agu": 8, "agt": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oktober": 10, "oct": 10, "okt": 10,
    "november": 11, "nov": 11, "nop": 11,
    "december": 12, "desember": 12, "dec": 12, "des": 12,
}
HARI = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
BULAN = ["", "Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus",
         "September", "Oktober", "November", "Desember"]


def parse_moodle_date(text: str) -> int | None:
    """'Friday, 18 December 2026, 7:00 AM' / 'Jumat, 18 Desember 2026, 07:00' -> epoch (anggap WIB)."""
    if not text:
        return None
    t = text.strip().lower()
    m = re.search(r"(\d{1,2})\s+([a-z]+)\s+(\d{4})(?:,?\s+(\d{1,2})[:.](\d{2})\s*(am|pm)?)?", t)
    if not m:
        return None
    day, mon, year = int(m.group(1)), MONTHS.get(m.group(2)), int(m.group(3))
    if not mon:
        return None
    hour = int(m.group(4) or 0)
    minute = int(m.group(5) or 0)
    ampm = m.group(6)
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    try:
        return int(datetime(year, mon, day, hour, minute, tzinfo=WIB).timestamp())
    except ValueError:
        return None


def fmt_wib(ts: int | None) -> str:
    if not ts:
        return "tanpa tenggat"
    d = datetime.fromtimestamp(ts, WIB)
    return f"{HARI[d.weekday()]}, {d.day} {BULAN[d.month]} {d.year} {d:%H.%M} WIB"


def human_size(n: int) -> str:
    if not n:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def is_submitted(status: str) -> bool:
    s = status.lower()
    if any(x in s for x in ("no submission", "not submitted", "tidak ada", "belum", "draft", "new")):
        return False
    return any(x in s for x in ("submitted", "dikirim", "diserahkan", "terkirim", "sudah"))


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip()[:150] or "file"


# ---------------------------------------------------------------- klien Moodle
class Moodle:
    def __init__(self, base: str, username: str, password: str):
        self.base = base.rstrip("/") + "/"
        self.username = username
        self.password = password
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.token: str | None = None
        self.sesskey: str | None = None
        self.mode = ""
        self.userid: int | None = None

    def _url(self, path: str) -> str:
        return urljoin(self.base, path.lstrip("/"))

    # ---------- login
    def login(self, mode: str = "auto"):
        if mode in ("auto", "token"):
            try:
                self._login_token()
                self.mode = "token"
                return
            except LoginError as e:
                log.info(f"Login web service gagal ({e}).")
                if mode == "token":
                    raise
        log.info("Pakai login halaman web.")
        self._login_web()
        self.mode = "web"

    def _login_token(self):
        r = self.s.post(self._url("login/token.php"), data={
            "username": self.username, "password": self.password, "service": "moodle_mobile_app"},
            timeout=30)
        try:
            data = r.json()
        except ValueError:
            raise LoginError(f"respons bukan JSON (HTTP {r.status_code})")
        if "token" not in data:
            raise LoginError(data.get("errorcode") or data.get("error") or "tanpa token")
        self.token = data["token"]
        _SECRETS.append(self.token)
        info = self.ws("core_webservice_get_site_info")
        self.userid = info["userid"]
        log.info(f"Login web service OK (Moodle {info.get('release', '?')}).")

    def _login_web(self):
        r = self.s.get(self._url("login/index.php"), timeout=30)
        soup = BeautifulSoup(r.text, "html.parser")
        tok = soup.find("input", {"name": "logintoken"})
        payload = {"username": self.username, "password": self.password, "anchor": ""}
        if tok:
            payload["logintoken"] = tok.get("value", "")
        r = self.s.post(self._url("login/index.php"), data=payload, timeout=30, allow_redirects=True)
        if "login/logout.php" not in r.text:
            soup = BeautifulSoup(r.text, "html.parser")
            err = soup.select_one("#loginerrormessage, .loginerrors, .alert-danger")
            raise LoginError(err.get_text(" ", strip=True) if err else "halaman login tidak lanjut")
        m = re.search(r'"sesskey":"([^"]+)"', r.text)
        self.sesskey = m.group(1) if m else None
        if self.sesskey:
            _SECRETS.append(self.sesskey)
        log.info("Login web OK.")

    def logout(self):
        try:
            if self.mode == "web" and self.sesskey:
                self.s.get(self._url(f"login/logout.php?sesskey={self.sesskey}"), timeout=20)
        except requests.RequestException:
            pass

    # ---------- web service
    def ws(self, fn: str, **params):
        data = {"wstoken": self.token, "wsfunction": fn, "moodlewsrestformat": "json"}
        data.update(flatten(params))
        r = self.s.post(self._url("webservice/rest/server.php"), data=data, timeout=60)
        out = r.json()
        if isinstance(out, dict) and out.get("exception"):
            raise RuntimeError(f"{fn}: {out.get('errorcode')} {out.get('message')}")
        return out

    def ajax(self, fn: str, args: dict):
        r = self.s.post(self._url(f"lib/ajax/service.php?sesskey={self.sesskey}&info={fn}"),
                        json=[{"index": 0, "methodname": fn, "args": args}], timeout=60)
        out = r.json()[0]
        if out.get("error"):
            raise RuntimeError(f"{fn}: {out.get('exception', {}).get('errorcode')}")
        return out["data"]

    # ---------- kursus
    def courses(self) -> list[dict]:
        if self.mode == "token":
            cs = self.ws("core_enrol_get_users_courses", userid=self.userid)
            now = time.time()
            active = [c for c in cs if not c.get("hidden") and (c.get("startdate", 0) <= now)
                      and (not c.get("enddate") or c["enddate"] >= now)]
            cs = active or cs
            return [{"id": c["id"], "name": c.get("fullname") or c.get("shortname")} for c in cs]
        # web
        try:
            data = self.ajax("core_course_get_enrolled_courses_by_timeline_classification",
                             {"offset": 0, "limit": 0, "classification": "inprogress", "sort": "fullname"})
            cs = [{"id": c["id"], "name": c["fullname"]} for c in data.get("courses", [])]
            if cs:
                return cs
        except Exception as e:  # noqa: BLE001
            log.info(f"AJAX daftar kursus gagal ({e}), parse halaman.")
        found = {}
        for path in ("my/", "my/courses.php"):
            r = self.s.get(self._url(path), timeout=30)
            for a in BeautifulSoup(r.text, "html.parser").select('a[href*="course/view.php?id="]'):
                m = re.search(r"id=(\d+)", a["href"])
                name = a.get_text(" ", strip=True)
                if m and name and int(m.group(1)) > 1:
                    found.setdefault(int(m.group(1)), name)
        return [{"id": k, "name": v} for k, v in found.items()]

    # ---------- isi kursus
    def modules(self, course: dict) -> list[Module]:
        return self._modules_ws(course) if self.mode == "token" else self._modules_web(course)

    def _modules_ws(self, course) -> list[Module]:
        out = []
        for sec in self.ws("core_course_get_contents", courseid=course["id"]):
            for m in sec.get("modules", []):
                if m.get("visible") == 0 or m.get("uservisible") is False:
                    continue
                mod = Module(course["id"], course["name"], m["id"], m.get("modname", ""), m.get("name", ""),
                             sec.get("name", ""), m.get("url", ""))
                if m.get("modname") in ("resource", "folder"):
                    for c in m.get("contents", []) or []:
                        if c.get("type") == "file":
                            mod.files.append(FileItem(c["filename"], c["fileurl"], c.get("filesize", 0),
                                                      c.get("timemodified", 0)))
                out.append(mod)
        return out

    def _modules_web(self, course) -> list[Module]:
        r = self.s.get(self._url(f"course/view.php?id={course['id']}"), timeout=60)
        soup = BeautifulSoup(r.text, "html.parser")
        out = []
        for sec in soup.select("li.section"):
            h = sec.select_one(".sectionname")
            secname = h.get_text(" ", strip=True) if h else ""
            for act in sec.select("li.activity"):
                m = re.search(r"module-(\d+)", act.get("id", ""))
                tm = re.search(r"modtype_(\w+)", " ".join(act.get("class", [])))
                if not m or not tm:
                    continue
                inst = act.select_one(".instancename")
                if inst:
                    for hidden in inst.select(".accesshide"):
                        hidden.decompose()
                    name = inst.get_text(" ", strip=True)
                else:
                    name = act.get_text(" ", strip=True)[:120]
                a = act.select_one("a[href]")
                mod = Module(course["id"], course["name"], int(m.group(1)), tm.group(1), name, secname,
                             a["href"] if a else "")
                out.append(mod)
        return out

    def resolve_files_web(self, mod: Module):
        """Cari URL file asli untuk resource/folder di mode web (dipanggil hanya untuk modul baru)."""
        if mod.modname == "resource":
            url = self._url(f"mod/resource/view.php?id={mod.cmid}&redirect=1")
            r = self.s.get(url, timeout=60, stream=True, allow_redirects=True)
            ctype = r.headers.get("content-type", "")
            if "pluginfile.php" in r.url and "text/html" not in ctype:
                mod.files.append(FileItem(filename_from(r), r.url, int(r.headers.get("content-length") or 0)))
                r.close()
                return
            html = r.text
            links = re.findall(r'https?://[^"\'\s<>]+pluginfile\.php[^"\'\s<>]+', html)
            for link in dict.fromkeys(links):
                mod.files.append(FileItem(unquote(urlparse(link).path.split("/")[-1]), link.replace("&amp;", "&")))
        elif mod.modname == "folder":
            r = self.s.get(self._url(f"mod/folder/view.php?id={mod.cmid}"), timeout=60)
            for a in BeautifulSoup(r.text, "html.parser").select('a[href*="pluginfile.php"]'):
                href = a["href"]
                mod.files.append(FileItem(unquote(urlparse(href).path.split("/")[-1]), href))

    def download(self, f: FileItem, max_bytes: int) -> bytes | None:
        url = f.url
        if self.mode == "token" and "pluginfile.php" in url:
            if "/webservice/pluginfile.php" not in url:
                url = url.replace("/pluginfile.php", "/webservice/pluginfile.php")
            url +=("&" if "?" in url else "?") + f"token={self.token}"
        r = self.s.get(url, timeout=120, stream=True)
        r.raise_for_status()
        size = int(r.headers.get("content-length") or 0)
        if size and size > max_bytes:
            r.close()
            return None
        buf = io.BytesIO()
        for chunk in r.iter_content(64 * 1024):
            buf.write(chunk)
            if buf.tell() > max_bytes:
                r.close()
                return None
        return buf.getvalue()

    # ---------- tugas
    def assignments(self, courses: list[dict]) -> list[Assignment]:
        return self._assign_ws(courses) if self.mode == "token" else self._assign_web(courses)

    def _assign_ws(self, courses) -> list[Assignment]:
        names = {c["id"]: c["name"] for c in courses}
        data = self.ws("mod_assign_get_assignments", courseids=list(names))
        out = []
        for c in data.get("courses", []):
            for a in c.get("assignments", []):
                st = ""
                try:
                    s = self.ws("mod_assign_get_submission_status", assignid=a["id"])
                    sub = (s.get("lastattempt") or {}).get("submission") or \
                          (s.get("lastattempt") or {}).get("teamsubmission") or {}
                    st = sub.get("status", "")
                except Exception as e:  # noqa: BLE001
                    log.info(f"Status tugas {a['id']} gagal dibaca: {e}")
                out.append(Assignment(c["id"], names.get(c["id"], c.get("fullname", "")), a["cmid"], a["name"],
                                      a.get("duedate") or None, "", st or "unknown", st == "submitted",
                                      self._url(f"mod/assign/view.php?id={a['cmid']}")))
        return out

    def _assign_web(self, courses) -> list[Assignment]:
        out = []
        for c in courses:
            r = self.s.get(self._url(f"mod/assign/index.php?id={c['id']}"), timeout=60)
            soup = BeautifulSoup(r.text, "html.parser")
            table = soup.select_one("table.generaltable")
            if not table:
                continue
            for tr in table.select("tbody tr"):
                a = tr.select_one('a[href*="mod/assign/view.php"]')
                if not a:
                    continue
                cmid = int(re.search(r"id=(\d+)", a["href"]).group(1))
                cells = [td.get_text(" ", strip=True) for td in tr.select("td")]
                due_text = next((x for x in cells if parse_moodle_date(x)), "")
                # kolom status pengumpulan biasanya sesudah kolom tenggat
                status = ""
                if due_text and due_text in cells:
                    i = cells.index(due_text)
                    status = cells[i + 1] if i + 1 < len(cells) else ""
                out.append(Assignment(c["id"], c["name"], cmid, a.get_text(" ", strip=True),
                                      parse_moodle_date(due_text), due_text, status, is_submitted(status),
                                      a["href"]))
            time.sleep(0.5)
        return out


def flatten(params: dict) -> dict:
    out = {}
    for k, v in params.items():
        if isinstance(v, (list, tuple)):
            for i, item in enumerate(v):
                out[f"{k}[{i}]"] = item
        else:
            out[k] = v
    return out


def filename_from(r: requests.Response) -> str:
    cd = r.headers.get("content-disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    return unquote(m.group(1)) if m else unquote(urlparse(r.url).path.split("/")[-1])


# ---------------------------------------------------------------- penyimpanan
class DriveStorage:
    def __init__(self, folder_id: str):
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        creds = Credentials(None, refresh_token=os.environ["GDRIVE_REFRESH_TOKEN"],
                            token_uri="https://oauth2.googleapis.com/token",
                            client_id=os.environ["GDRIVE_CLIENT_ID"],
                            client_secret=os.environ["GDRIVE_CLIENT_SECRET"],
                            scopes=["https://www.googleapis.com/auth/drive"])
        self.svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.root = folder_id

    def _find(self, name: str, parent: str, folder: bool = False):
        q = f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and '{parent}' in parents and trashed = false"
        if folder:
            q += " and mimeType = 'application/vnd.google-apps.folder'"
        res = self.svc.files().list(q=q, fields="files(id,name)", pageSize=1,
                                    supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        files = res.get("files", [])
        return files[0]["id"] if files else None

    def folder(self, path: list[str]) -> str:
        parent = self.root
        for part in path:
            fid = self._find(part, parent, folder=True)
            if not fid:
                fid = self.svc.files().create(body={"name": part, "parents": [parent],
                                                    "mimeType": "application/vnd.google-apps.folder"},
                                              fields="id", supportsAllDrives=True).execute()["id"]
            parent = fid
        return parent

    def _children(self, parent: str, folders: bool | None = None) -> list[dict]:
        q = f"'{parent}' in parents and trashed = false"
        if folders is True:
            q += " and mimeType = 'application/vnd.google-apps.folder'"
        elif folders is False:
            q += " and mimeType != 'application/vnd.google-apps.folder'"
        out, token = [], None
        while True:
            res = self.svc.files().list(q=q, fields="nextPageToken, files(id,name)", pageSize=200, pageToken=token,
                                        supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
            out += res.get("files", [])
            token = res.get("nextPageToken")
            if not token:
                return out

    def merge_into_course_folders(self, is_old) -> list[str]:
        """Pindahin file dari <tanggal>/<Matkul>/ atau modul-lama/<Matkul>/ ke <Matkul>/ di root."""
        moved = []
        for top in self._children(self.root, folders=True):
            if not is_old(top["name"]):
                continue
            for sub in self._children(top["id"], folders=True):
                target = self.folder([sub["name"]])
                existing = {f["name"] for f in self._children(target, folders=False)}
                left = 0
                for f in self._children(sub["id"], folders=False):
                    if f["name"] in existing:
                        left += 1
                        continue
                    self.svc.files().update(fileId=f["id"], addParents=target, removeParents=sub["id"],
                                            fields="id", supportsAllDrives=True).execute()
                    moved.append(f"{top['name']}/{sub['name']}/{f['name']}")
                if not left and not self._children(sub["id"]):
                    self.svc.files().update(fileId=sub["id"], body={"trashed": True}, supportsAllDrives=True).execute()
            if not self._children(top["id"]):
                self.svc.files().update(fileId=top["id"], body={"trashed": True}, supportsAllDrives=True).execute()
        return moved

    def read_text(self, name: str) -> str | None:
        fid = self._find(name, self.root)
        if not fid:
            return None
        return self.svc.files().get_media(fileId=fid, supportsAllDrives=True).execute().decode("utf-8")

    def write(self, path: list[str], name: str, data: bytes, mime: str):
        from googleapiclient.http import MediaIoBaseUpload
        parent = self.folder(path) if path else self.root
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=len(data) > 5 * 1024 * 1024)
        fid = self._find(name, parent)
        if fid:
            self.svc.files().update(fileId=fid, media_body=media, supportsAllDrives=True).execute()
        else:
            self.svc.files().create(body={"name": name, "parents": [parent]}, media_body=media,
                                    fields="id", supportsAllDrives=True).execute()


class LocalStorage:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def read_text(self, name):
        p = os.path.join(self.root, name)
        return open(p, encoding="utf-8").read() if os.path.exists(p) else None

    def merge_into_course_folders(self, is_old) -> list[str]:
        import shutil
        moved = []
        for top in sorted(os.listdir(self.root)):
            tp = os.path.join(self.root, top)
            if not os.path.isdir(tp) or not is_old(top):
                continue
            for sub in os.listdir(tp):
                sp = os.path.join(tp, sub)
                os.makedirs(os.path.join(self.root, sub), exist_ok=True)
                for f in os.listdir(sp):
                    dst = os.path.join(self.root, sub, f)
                    if not os.path.exists(dst):
                        shutil.move(os.path.join(sp, f), dst)
                        moved.append(f"{top}/{sub}/{f}")
                if not os.listdir(sp):
                    os.rmdir(sp)
            if not os.listdir(tp):
                os.rmdir(tp)
        return moved

    def write(self, path, name, data, mime):
        d = os.path.join(self.root, *path)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "wb") as fh:
            fh.write(data)


def guess_mime(name: str) -> str:
    import mimetypes
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


# ---------------------------------------------------------------- laporan
def build_report(now: datetime, mode: str, first_run: bool, new_mods: list[Module], uploaded: dict,
                 skipped: list[str], assigns: list[Assignment], new_assign_ids: set, notes: list[str]) -> str:
    L = [f"# Laporan LMS UNIKOM, {HARI[now.weekday()]} {now.day} {BULAN[now.month]} {now.year}", "",
         f"Dicek: {now:%H.%M} WIB · jalur: {mode}", ""]
    if first_run:
        L += ["> Run pertama: semua materi yang ada sekarang dicatat sebagai baseline. "
              "Mulai besok yang dilaporkan cuma yang baru.", ""]

    L.append("## Materi baru")
    if not new_mods or first_run:
        L.append("Tidak ada materi baru." if not first_run else f"Baseline: {len(new_mods)} item tercatat.")
    else:
        by_course: dict[str, list[Module]] = {}
        for m in new_mods:
            by_course.setdefault(m.course_name, []).append(m)
        for cname, mods in by_course.items():
            L.append(f"### {cname}")
            for m in mods:
                line = f"- **{m.name}** ({m.modname}"
                line += f", bagian: {m.section})" if m.section else ")"
                L.append(line)
                for f in m.files:
                    where = uploaded.get(f.url)
                    L.append(f"  - {f.filename} ({human_size(f.size)})" + (f", tersimpan di `{where}`" if where else ""))
            L.append("")
    L.append("")

    now_ts = int(now.timestamp())
    pending = sorted([a for a in assigns if not a.submitted and (not a.due_ts or a.due_ts >= now_ts - 7 * 86400)],
                     key=lambda a: a.due_ts or 2 ** 40)
    L.append("## Tugas belum dikumpulkan")
    if not pending:
        L.append("Semua tugas sudah dikumpulkan.")
    for a in pending:
        due = fmt_wib(a.due_ts) if a.due_ts else (a.due_text or "tanpa tenggat")
        if a.due_ts:
            days = (a.due_ts - now_ts) / 86400
            due += " (LEWAT TENGGAT)" if days < 0 else f" ({int(days)} hari lagi)" if days >= 1 else " (HARI INI)"
        tag = " [BARU]" if a.cmid in new_assign_ids and not first_run else ""
        L.append(f"- [{a.course_name}] {a.name}{tag}: tenggat {due}")
    L += ["", "## Semua tugas", "| Mata kuliah | Tugas | Tenggat | Status |", "|---|---|---|---|"]
    for a in sorted(assigns, key=lambda a: a.due_ts or 2 ** 40):
        due = fmt_wib(a.due_ts) if a.due_ts else (a.due_text or "-")
        L.append(f"| {a.course_name} | {a.name} | {due} | {'sudah' if a.submitted else 'belum'} ({a.status_text}) |")
    if skipped or notes:
        L += ["", "## Catatan"]
        L += [f"- File dilewati (terlalu besar / gagal): {s}" for s in skipped]
        L += [f"- {n}" for n in notes]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- upload
def upload_files(lms: "Moodle", store, mods: list[Module], folder_fn, state: dict, max_bytes: int,
                 uploaded: dict, skipped: list[str]):
    done = state.setdefault("uploaded", {})
    for m in mods:
        for f in m.files:
            key = f"{m.cmid}:{f.filename}"
            ext = os.path.splitext(f.filename)[1].lower()
            if ext not in ALLOWED_EXT:
                continue
            if done.get(key, {}).get("timemodified") == f.timemodified and key in done:
                uploaded[f.url] = done[key]["path"]
                continue
            if f.size and f.size > max_bytes:
                skipped.append(f"{f.filename} ({human_size(f.size)})")
                continue
            try:
                data = lms.download(f, max_bytes)
            except Exception as e:  # noqa: BLE001
                skipped.append(f"{f.filename} (gagal unduh: {redact(e)[:80]})")
                continue
            if data is None:
                skipped.append(f"{f.filename} (> {max_bytes // 1048576} MB)")
                continue
            f.size = f.size or len(data)
            path = folder_fn(m)
            store.write(path, safe_name(f.filename), data, guess_mime(f.filename))
            uploaded[f.url] = "/".join(path) + "/"
            done[key] = {"path": uploaded[f.url], "timemodified": f.timemodified}
            log.info(f"Upload: {f.filename}")
            time.sleep(0.3)


def run_backfill(lms: "Moodle", store, all_mods: list[Module], state: dict, max_bytes: int,
                 now: datetime, notes: list[str]) -> int:
    mods = [m for m in all_mods if m.modname in ("resource", "folder")]
    if lms.mode == "web":
        for m in mods:
            if not m.files:
                try:
                    lms.resolve_files_web(m)
                except Exception as e:  # noqa: BLE001
                    notes.append(f"File di {m.name} gagal dicari: {redact(e)}")
                time.sleep(0.3)
    uploaded, skipped = {}, []
    before = len(state.get("uploaded", {}))
    upload_files(lms, store, mods, lambda m: [safe_name(m.course_name)], state, max_bytes,
                 uploaded, skipped)
    added = len(state.get("uploaded", {})) - before
    L = [f"# Tarik modul lama, {HARI[now.weekday()]} {now.day} {BULAN[now.month]} {now.year}", "",
         f"Dicek: {now:%H.%M} WIB · jalur: {lms.mode}", "",
         f"{added} file baru diupload ke folder per mata kuliah; file yang sudah pernah diupload dilewati.", ""]
    by_course: dict[str, list[Module]] = {}
    for m in mods:
        by_course.setdefault(m.course_name, []).append(m)
    for cname, ms in by_course.items():
        L.append(f"## {cname}")
        for m in ms:
            files = [f for f in m.files if f.url in uploaded]
            if not files:
                continue
            L.append(f"- **{m.name}**" + (f" ({m.section})" if m.section else ""))
            L += [f"  - {f.filename} ({human_size(f.size)}), di `{uploaded[f.url]}`" for f in files]
        L.append("")
    if skipped or notes:
        L += ["## Catatan"] + [f"- File dilewati: {s}" for s in skipped] + [f"- {n}" for n in notes]
    store.write([], f"modul-lama-{now:%Y-%m-%d}.md", ("\n".join(L) + "\n").encode("utf-8"), "text/markdown")
    store.write([], STATE_NAME, json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8"),
                "application/json")
    log.info(f"Selesai tarik modul lama: {added} file diupload, {len(skipped)} dilewati.")
    return 0


# ---------------------------------------------------------------- main
def main() -> int:
    nim = os.environ.get("LMS_NIM", "").strip()
    pw = os.environ.get("LMS_PASSWORD", "")
    _SECRETS.extend([pw, os.environ.get("GDRIVE_REFRESH_TOKEN", ""), os.environ.get("GDRIVE_CLIENT_SECRET", "")])
    if not nim or not pw:
        log.error("LMS_NIM / LMS_PASSWORD belum diisi.")
        return 2
    base = os.environ.get("LMS_URL", "https://lms.unikom.ac.id")
    max_bytes = int(float(os.environ.get("MAX_FILE_MB", "25")) * 1024 * 1024)
    only = {int(x) for x in os.environ.get("COURSE_IDS", "").split(",") if x.strip()}
    dl_first = os.environ.get("DOWNLOAD_ON_FIRST_RUN", "false").lower() == "true"
    backfill = os.environ.get("BACKFILL", "false").lower() == "true"

    store = LocalStorage(os.environ["LOCAL_OUTPUT"]) if os.environ.get("LOCAL_OUTPUT") \
        else DriveStorage(os.environ["GDRIVE_FOLDER_ID"])

    now = datetime.now(WIB)
    day = now.strftime("%Y-%m-%d")
    report_name = f"laporan-{day}.md"

    raw = store.read_text(STATE_NAME)
    state = json.loads(raw) if raw else {"modules": {}, "files": {}, "assignments": {}}
    first_run = raw is None

    try:
        old = lambda n: n == "modul-lama" or re.fullmatch(r"\d{4}-\d{2}-\d{2}", n) is not None
        moved = store.merge_into_course_folders(old)
        if moved:
            log.info(f"Dipindah ke folder per matkul: {len(moved)} file.")
            for k, v in state.get("uploaded", {}).items():
                parts = v["path"].strip("/").split("/")
                if len(parts) == 2 and old(parts[0]):
                    v["path"] = parts[1] + "/"
    except Exception as e:  # noqa: BLE001
        moved = []
        log.info(f"Pindah folder lama gagal, lanjut: {redact(e)[:120]}")

    lms = Moodle(base, nim, pw)
    try:
        lms.login(os.environ.get("LMS_MODE", "auto"))
    except (LoginError, requests.RequestException) as e:
        msg = redact(e)
        log.error(f"Login LMS gagal: {msg}")
        store.write([], report_name, (f"# Laporan LMS UNIKOM {day}\n\nGAGAL login ke LMS: {msg}\n"
                                      "Cek NIM/password di GitHub Secrets atau coba lagi nanti.\n").encode(),
                    "text/markdown")
        return 1

    notes: list[str] = []
    if moved:
        notes.append(f"{len(moved)} file dari folder modul-lama/tanggal dipindah ke folder per mata kuliah.")
    try:
        courses = lms.courses()
        if only:
            courses = [c for c in courses if c["id"] in only]
        log.info(f"{len(courses)} mata kuliah.")

        all_mods: list[Module] = []
        for c in courses:
            try:
                all_mods += lms.modules(c)
            except Exception as e:  # noqa: BLE001
                notes.append(f"Isi {c['name']} gagal dibaca: {redact(e)}")
            time.sleep(0.5)

        if backfill:
            return run_backfill(lms, store, all_mods, state, max_bytes, now, notes)

        new_mods = [m for m in all_mods if str(m.cmid) not in state["modules"]]
        if lms.mode == "web" and (not first_run or dl_first):
            for m in new_mods:
                if m.modname in ("resource", "folder"):
                    try:
                        lms.resolve_files_web(m)
                    except Exception as e:  # noqa: BLE001
                        notes.append(f"File di {m.name} gagal dicari: {redact(e)}")
        # di mode token, file yang di-update di modul lama juga dianggap baru
        changed_mods = list(new_mods)
        if lms.mode == "token":
            for m in all_mods:
                if m in new_mods:
                    continue
                upd = [f for f in m.files if state["files"].get(f"{m.cmid}:{f.filename}") not in (None, f.timemodified)]
                if upd:
                    changed_mods.append(Module(m.course_id, m.course_name, m.cmid, m.modname,
                                               m.name + " (file diperbarui)", m.section, m.url, upd))

        uploaded, skipped = {}, []
        if not first_run or dl_first:
            upload_files(lms, store, changed_mods, lambda m: [safe_name(m.course_name)], state, max_bytes,
                         uploaded, skipped)

        assigns = lms.assignments(courses)
        new_assign_ids = {a.cmid for a in assigns if str(a.cmid) not in state["assignments"]}

        report = build_report(now, lms.mode, first_run, changed_mods, uploaded, skipped,
                              assigns, new_assign_ids, notes)
        store.write([], report_name, report.encode("utf-8"), "text/markdown")

        for m in all_mods:
            state["modules"][str(m.cmid)] = {"course": m.course_name, "name": m.name, "type": m.modname,
                                             "seen": state["modules"].get(str(m.cmid), {}).get("seen", day)}
            for f in m.files:
                state["files"][f"{m.cmid}:{f.filename}"] = f.timemodified
        for a in assigns:
            state["assignments"][str(a.cmid)] = asdict(a)
        state["last_run"] = now.isoformat()
        state["last_report"] = report_name
        store.write([], STATE_NAME, json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8"),
                    "application/json")
        log.info(f"Selesai: {len(changed_mods)} materi baru, {len(new_assign_ids)} tugas baru, laporan {report_name}.")
        return 0
    finally:
        lms.logout()


if __name__ == "__main__":
    sys.exit(main())
