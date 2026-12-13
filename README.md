# Rustudio MCP Relay — Railway (single user)

Relay MCP pribadi untuk Rustudio Android, port dari `mcp-relay/` di repo
Rustudio-Android (GPL-3.0, lihat `LICENSE`). Disederhanakan untuk satu
pengguna: penyimpanan in-memory, tanpa Turso/Upstash, tanpa bridge ChatGPT.
Aplikasi mendaftar ulang setiap MCP dinyalakan, jadi tidak butuh database.

## Deploy ke Railway

1. Push folder ini ke repo GitHub kamu (public/private bebas).
2. Di [Railway](https://railway.com): **New Project → Deploy from GitHub repo**,
   pilih repo tersebut. Kalau folder ini ada di dalam repo yang lebih besar,
   set **Root Directory** service ke folder ini.
3. Pilih region **Southeast Asia (Singapore)** kalau ditanya.
4. Tunggu deploy selesai, lalu di service → **Settings → Networking →
   Generate Domain**. Kamu dapat URL seperti
   `https://rustudio-mcp-relay-production.up.railway.app`.
5. Cek `https://<domain-kamu>/api/health` — harus membalas `{"ok":true,...}`.

Tidak ada environment variable wajib. `PORT` diisi otomatis oleh Railway.

## Pakai di Rustudio

1. Rustudio Android → **MCP Settings → Relay URL**, isi domain Railway kamu:
   `https://<domain-kamu>` (tanpa `/api/...` di belakang).
2. Nyalakan MCP di Rustudio. Aplikasi akan mendaftar ke relay dan
   menampilkan URL permanen `https://<domain-kamu>/api/mcp/<key>`.
3. URL permanen itu yang dipakai client MCP (Muse, dll.). Key di URL
   adalah rahasia — jangan dibagikan.

## Catatan

- Free plan Railway cukup untuk satu pengguna; service tidur saat tidak ada
  traffic, bangun lagi saat aplikasi mendaftar / ada request masuk.
- Mapping key → tunnel tersimpan di memori dengan TTL 24 jam. Kalau relay
  restart, nyalakan ulang MCP di Rustudio supaya mendaftar lagi.
- Endpoint: `POST /api/register`, `DELETE /api/register`,
  `POST|GET|DELETE /api/mcp/<key>`, `GET /api/health`.
