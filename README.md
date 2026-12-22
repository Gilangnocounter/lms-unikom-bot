# Cek LMS UNIKOM otomatis

Tiap hari jam 18.37 WIB (dipicu cron-job.org, dengan jadwal GitHub 18.37, 19.07 dan 19.27 sebagai cadangan), GitHub Actions login ke https://lms.unikom.ac.id pakai akun lo, nyari materi dan tugas baru, terus nyimpen hasilnya ke folder Google Drive **LMS UNIKOM - Laporan Otomatis**:

- `laporan-YYYY-MM-DD.md`: materi baru per matkul, tugas yang belum dikumpulkan (tenggat WIB + sisa hari), tabel semua tugas.
- `<Matkul>/<file>`: semua file materi (PDF/PPT/DOC dll, maks 25 MB per file), dikumpulin per mata kuliah.
- `state.json`: catatan run sebelumnya, dipakai buat nentuin apa yang "baru". Jangan dihapus.

Kalau nggak ada yang baru, laporan tetap ditulis ("Tidak ada materi baru"), jadi kelihatan script-nya jalan. Kalau login gagal, laporannya bilang GAGAL login.

**Run pertama** cuma nyatet semua materi yang ada sebagai baseline (tanpa upload file), biar besoknya yang dilaporin bener-bener yang baru. Mau semua file lama ikut keupload? Set variable `DOWNLOAD_ON_FIRST_RUN=true` sebelum run pertama.

Cara login: script nyoba Moodle web service dulu (`/login/token.php`, sama kayak aplikasi Moodle Mobile). Kalau kampus matiin itu, otomatis pindah ke login halaman web biasa.

> Cek dulu aturan kampus soal akses LMS otomatis. Script ini cuma buka akun lo sendiri, sekali sehari, dengan jeda antar request.

---

## Setup (sekali aja, ±20 menit)

### 1. Ganti password LMS
Password yang sempat lo kirim di chat sebaiknya diganti dulu di LMS, baru password baru yang dipakai di langkah 4.

### 2. Bikin repo privat
1. GitHub → **New repository**, nama bebas (misal `lms-unikom-bot`), pilih **Private**.
2. Upload semua file di folder ini, termasuk `.github/workflows/lms.yml` dan `.gitignore`.

### 3. Bikin akses Google Drive (OAuth)
1. Buka https://console.cloud.google.com → bikin project baru (misal `lms-bot`).
2. **APIs & Services → Library** → cari **Google Drive API** → Enable.
3. **APIs & Services → OAuth consent screen** (atau **Google Auth Platform**):
   - User type **External**, isi nama app + email lo.
   - Tambah email Google lo di **Test users**.
   - Setelah itu klik **Publish app / In production**. Ini penting: kalau tetap di mode *Testing*, refresh token kadaluarsa tiap 7 hari dan upload bakal gagal. App nggak perlu diverifikasi karena cuma lo yang pakai (nanti muncul peringatan "Google hasn't verified this app", klik **Advanced → Go to ...**).
4. **Credentials → Create credentials → OAuth client ID** → tipe **Desktop app** → Download JSON, simpan sebagai `client_secret.json` (jangan di-commit).
5. Di laptop:
   ```
   pip install google-auth-oauthlib
   python get_refresh_token.py client_secret.json
   ```
   Login pakai akun Google yang punya folder **LMS UNIKOM - Laporan Otomatis**, izinkan akses Drive. Terminal nyetak client id dan refresh token.

Script pakai scope Drive penuh karena folder tujuannya dibuat di luar app ini (scope `drive.file` nggak bisa nulis ke situ).

### 4. Isi GitHub Secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Isi |
|---|---|
| `LMS_NIM` | NIM lo |
| `LMS_PASSWORD` | password LMS (yang baru) |
| `GDRIVE_CLIENT_ID` | dari langkah 3.5 |
| `GDRIVE_CLIENT_SECRET` | field `client_secret` di `client_secret.json` |
| `GDRIVE_REFRESH_TOKEN` | dari langkah 3.5 |
| `GDRIVE_FOLDER_ID` | `1iL6CFOwGcfv9KiXsJy2ZwmnFYtKrD1rg` |

Opsional di tab **Variables**: `COURSE_IDS` (misal `16449,16503` buat batasi matkul), `MAX_FILE_MB`, `LMS_MODE` (`token`/`web`), `DOWNLOAD_ON_FIRST_RUN`.

### 5. Tes jalan
Repo → **Actions → Cek LMS UNIKOM → Run workflow**. Kalau hijau, cek folder Drive: harusnya ada `laporan-<tanggal>.md` dan `state.json`. Setelah itu jalan sendiri tiap 18.37 WIB.

Catatan: jadwal bawaan GitHub Actions bisa telat berjam-jam (pernah sampai 8 jam), jadi 3 slot jadwal di `lms.yml` cuma cadangan. Pemicu utamanya dari luar, lihat bagian 6. Run jadwal yang datang belakangan otomatis skip kalau sudah ada run jadwal yang sukses sejak 12.00 WIB terakhir. Repo yang 60 hari nggak ada commit, jadwalnya dimatiin GitHub; tinggal klik Enable lagi di tab Actions.

### 6. Pemicu tepat waktu

Sekarang pemicunya scheduled task Claude "Pemicu bot LMS 18.37", yang manggil `workflow_dispatch` dengan `terjadwal=true` tiap hari jam 18.37 WIB. Langkah cron-job.org di bawah cuma cadangan kalau suatu saat mau pindah pemicu.

1. **Token GitHub:** Settings → Developer settings → Fine-grained tokens → Generate new token. Repository access: *Only select repositories* → `lms-unikom-bot`. Permissions → Repository → **Actions: Read and write**. Expiration: paling lama yang ada (catat tanggalnya, nanti perlu diperpanjang).
2. **Job di cron-job.org:** bikin akun, terus Create cronjob:
   - URL: `https://api.github.com/repos/Gilangnocounter/lms-unikom-bot/actions/workflows/lms.yml/dispatches`
   - Execution schedule: tiap hari jam 18:37
   - Tab Advanced: Time zone **Asia/Jakarta**, Request method **POST**, headers `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
   - Request body: `{"ref":"main","inputs":{"terjadwal":"true"}}`
3. Klik **Test run**. Kalau berhasil, respons-nya `204` dan di tab Actions muncul run **Cek LMS UNIKOM (jadwal)**.

Jangan taruh token itu di repo atau di file mana pun, cuma di cron-job.org.

---

## Tarik modul lama (manual, kapan pun lo mau)
Jadwal harian cuma narik materi yang baru. Buat narik materi yang udah ada sebelumnya:

1. Repo → **Actions → Cek LMS UNIKOM → Run workflow**.
2. Centang **Tarik semua modul lama**. Kalau mau satu-dua matkul aja, isi id-nya (misal `16449`).
3. Klik **Run workflow**.

Semua file dari modul File/Folder yang belum pernah diupload masuk ke folder `<Matkul>/` yang sama di Drive, plus daftar isinya di `modul-lama-YYYY-MM-DD.md`. File yang udah pernah diupload dilewati, jadi aman dijalanin berkali-kali. Run ini nggak ngubah laporan harian maupun deteksi materi baru.

File dari susunan lama (`modul-lama/<Matkul>/` atau `<tanggal>/<Matkul>/`) dipindah otomatis ke `<Matkul>/` pas run berikutnya, lalu folder lama yang udah kosong dibuang ke Trash.

---

## Kalau error
- **Login LMS gagal: Invalid login** → cek `LMS_NIM`/`LMS_PASSWORD`.
- **Timeout / connection error ke lms.unikom.ac.id** → bisa jadi LMS nolak IP luar negeri (runner GitHub ada di AS). Opsi: jalanin di laptop (`LOCAL_OUTPUT` atau env Drive yang sama) atau self-hosted runner.
- **invalid_grant dari Google** → refresh token kadaluarsa/dicabut. Pastikan app sudah *In production*, lalu ulangi langkah 3.5.
- Log Actions nggak pernah nampilin password/token; GitHub juga otomatis nyensor nilai Secrets.

## Tes di laptop tanpa Drive
```
pip install -r requirements.txt
LMS_NIM=... LMS_PASSWORD=... LOCAL_OUTPUT=./out python lms_check.py
```
Hasilnya masuk folder `out/` (sudah di-ignore git).
