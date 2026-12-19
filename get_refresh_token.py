#!/usr/bin/env python3
"""
Jalankan SEKALI di laptop sendiri buat dapat GDRIVE_REFRESH_TOKEN.

  pip install google-auth-oauthlib
  python get_refresh_token.py client_secret.json

Browser kebuka, login pakai akun Google yang punya folder "LMS UNIKOM - Laporan Otomatis",
lalu izinkan. Refresh token dicetak di terminal: salin ke GitHub Secret GDRIVE_REFRESH_TOKEN.
Jangan commit client_secret.json atau token ke repo.
"""
import sys
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive"]

path = sys.argv[1] if len(sys.argv) > 1 else "client_secret.json"
flow = InstalledAppFlow.from_client_secrets_file(path, SCOPES)
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
print("\nGDRIVE_CLIENT_ID     =", creds.client_id)
print("GDRIVE_REFRESH_TOKEN =", creds.refresh_token)
print("(client secret ada di file client_secret.json, field client_secret)")
