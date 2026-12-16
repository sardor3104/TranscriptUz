# Zoom yozuvlarini matnga aylantiruvchi Telegram-bot (o‘zbek tili)

**Python 3.12 + aiogram 3 + Google Gemini** asosidagi, ishlab chiqarishda foydalanishga
tayyor bot. Audio va video fayllarni (jumladan, Zoom yozuvlarini) qabul qiladi, nutq
yozuvini ajratib oladi, Gemini orqali matnga aylantiradi va tayyor `.txt` faylni yuboradi.

- Jami barcha konteynerlar bo‘yicha bir vaqtda **5 tagacha transkripsiya** bajariladi
  (cheklov oddiy `asyncio.Semaphore` bilan emas, Redis’dagi atomar Lua-skript bilan amalga oshiriladi).
- Qolgan vazifalar navbatda kutadi va foydalanuvchi o‘z navbatini ko‘ra oladi.
- Natijani chiqarishning ikki rejimi bor: **Default** (so‘zlovchilar, vaqtsiz) va **WithTime**
  (`[HH:MM:SS] So‘zlovchi N:`); rejim PostgreSQL’da saqlanadi va vazifaga biriktiriladi.
- Uzun yozuvlar 16 kHz mono FLAC formatiga keltiriladi, sozlanadigan ustma-ust tushish oralig‘i bilan
  qismlarga bo‘linadi, ketma-ket matnga aylantiriladi va chegaralardagi matn yo‘qolmasdan yoki
  takrorlanmasdan birlashtiriladi.
- Fayllar to‘liq xotiraga yuklanmaydi: diskdagi vaqtinchalik fayllar va katta qismlar uchun Gemini
  Files API ishlatiladi; vazifa tugagach, hammasi o‘chiriladi.

---

## Mundarija

1. [Arxitektura](#arxitektura)
2. [Tezkor boshlash (Docker)](#tezkor-boshlash-docker)
3. [Mahalliy ishga tushirish (Windows / Linux)](#mahalliy-ishga-tushirish-windows--linux)
4. [Muhit o‘zgaruvchilari](#muhit-ozgaruvchilari)
5. [Bot buyruqlari](#bot-buyruqlari)
6. [Transkripsiya rejimlari](#transkripsiya-rejimlari)
7. [Navbat va parallel ishlash](#navbat-va-parallel-ishlash)
8. [Uzun yozuvlar](#uzun-yozuvlar)
9. [HTTP API va monitoring](#http-api-va-monitoring)
10. [Masshtablash va webhook rejimi](#masshtablash-va-webhook-rejimi)
11. [100 MB gacha fayllar](#100-mb-gacha-fayllar)
12. [Testlar](#testlar)
13. [Cheklovlar va muhim eslatmalar](#cheklovlar-va-muhim-eslatmalar)
14. [Muammolarni aniqlash](#muammolarni-aniqlash)

---

## Arxitektura

```
Telegram yangilanishi
      │
      ▼
aiogram dispatcher ──► ishlovchilar (buyruqlar / media)
      │                        │
      │                        ├─ kengaytma va hajmni tekshirish
      │                        ├─ file_unique_id bo‘yicha takrorlarni aniqlash + 24 soatlik kesh
      │                        └─ PostgreSQL’ga Task yozish (rejim biriktiriladi)
      ▼
RedisQueue (saralangan to‘plamlar: stt:queue / stt:active, atomar qabul qilish skripti)
      │  bir vaqtda ko‘pi bilan GLOBAL_TRANSCRIPTION_CONCURRENCY ta vazifa
      ▼
TaskWorker (WORKER_CONCURRENCY coroutine)
      ├─ faylni yuklab olish (RedisSemaphore: MAX_CONCURRENT_DOWNLOADS)
      ├─ FFprobe orqali tekshirish, audioni ajratish (RedisSemaphore: MAX_CONCURRENT_FFMPEG)
      ├─ ustma-ust tushish oralig‘i bilan qismlarga bo‘lish
      ├─ GeminiService (RedisSemaphore: GEMINI_MAX_CONCURRENCY, qayta urinish/kutish)
      ├─ segmentlarni birlashtirish, so‘zlovchilarni me’yorlashtirish, formatlash
      └─ TXT fayl va matnli 3 tagacha xabar yuborish
      ▼
FastAPI (holat/tayyorgarlik/boshqaruv) + StaleJobReaper (osilib qolgan vazifalarni tiklash)
```

Asosiy kataloglar:

| Yo‘l | Vazifasi |
|---|---|
| `app/bot/` | bot fabrikasi, middleware, ishlovchilar, klaviaturalar |
| `app/core/` | konfiguratsiya, jurnallash, istisnolar, konstantalar va matnlar |
| `app/services/` | media (FFmpeg), Gemini, transkripsiya, formatlash, xabarnoma yuboruvchi |
| `app/workers/` | vazifa ishlovchisi va osilib qolgan vazifalarni tiklovchi |
| `app/database/` | async SQLAlchemy: modellar, sessiyalar, repozitoriy |
| `app/queue/` | Redis navbati va taqsimlangan semaforlar |
| `app/utils/` | fayl menejeri, matn bilan ishlash |
| `app/main.py` | polling/webhook, workerlar va API’ni ishga tushirish, xavfsiz to‘xtatish |
| `tests/` | unit/integratsiya testlari (SQLite + fakeredis) |

---

## Tezkor boshlash (Docker)

Docker Engine 24+ va Docker Compose v2 talab qilinadi.

```bash
cp .env.example .env
# .env faylini tahrirlang: bot/Gemini tokenlari va my.telegram.org dan olingan TELEGRAM_API_ID/HASH
docker compose --profile local-api up -d --build
docker compose logs -f bot
```

To‘rtta servis ishga tushadi: `postgres:16`, `redis:7`, `telegram-bot-api` va botning o‘zi.
100 MB gacha fayllarni yuklab olish uchun lokal Bot API serveri kerak. Ma’lumotlar bazasi
sxemasi ishga tushishda yaratiladi (yirik o‘rnatishlar uchun Alembic’ni ulang).

Tekshirish:

```bash
curl http://localhost:8080/healthz
curl http://localhost:8080/readyz
curl -H "X-Admin-Token: $ADMIN_API_TOKEN" http://localhost:8080/admin/stats
```

To‘xtatish: `docker compose down` (ma’lumotlar `pg-data`, `redis-data` volume’larida qoladi).

---

## Mahalliy ishga tushirish (Windows / Linux)

### 1. Python va FFmpeg

- Python **3.12+**.
- FFmpeg va FFprobe `PATH` ichida bo‘lishi kerak (tekshirish: `ffmpeg -version`, `ffprobe -version`).

Windows (winget orqali):

```powershell
winget install Gyan.FFmpeg
# yangi terminal ochib, so‘ng:
ffmpeg -version
```

FFmpeg `PATH` ichida bo‘lmasa, `.env` faylida to‘liq yo‘llarni ko‘rsating:

```dotenv
FFMPEG_BINARY=C:\Users\User\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe
FFPROBE_BINARY=C:\Users\User\AppData\Local\Microsoft\WinGet\Links\ffprobe.exe
```

### 2. PostgreSQL va Redis

Eng oson yo‘li — Docker orqali faqat infratuzilmani ishga tushirish:

```bash
docker compose up -d postgres redis
```

Yoki mahalliy o‘rnatilgan servislarni ishlating va `DATABASE_URL` / `REDIS_URL` qiymatlarini
moslang. PostgreSQL’siz tezkor tekshirish uchun
`DATABASE_URL=sqlite+aiosqlite:///./data/local.db` qiymatini berish mumkin (production uchun emas).

### 3. Virtual muhit

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Linux/macOS:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
```

`.env` faylini to‘ldiring (kamida `BOT_TOKEN`, `GEMINI_API_KEY`, `GEMINI_MODEL`,
`ADMIN_API_TOKEN`).

### 4. Ishga tushirish

```powershell
.\.venv\Scripts\python.exe -m app.main
```

```bash
.venv/bin/python -m app.main
```

Sintaksis va importlarni tekshirish:

```powershell
.\.venv\Scripts\python.exe -c "import app.main; print('ok')"
```

---

## Muhit o‘zgaruvchilari

Izohlar bilan to‘liq ro‘yxat `.env.example` faylida. Asosiylari:

| O‘zgaruvchi | Standart qiymat | Tavsif |
|---|---|---|
| `BOT_TOKEN` | — | @BotFather’dan olingan token (majburiy) |
| `GEMINI_API_KEY` | — | Google AI Studio kaliti (majburiy) |
| `GEMINI_MODEL` | — | model nomi, faqat `.env` faylidan olinadi (majburiy) |
| `GEMINI_PROMPT` / `GEMINI_PROMPT_FILE` | ichki | to‘liq prompt matni yoki fayli |
| `GEMINI_MAX_CONCURRENCY` | `5` | Gemini’ga yuboriladigan parallel so‘rovlar soni |
| `GLOBAL_TRANSCRIPTION_CONCURRENCY` | `5` | bir vaqtdagi vazifalarning umumiy limiti |
| `WORKER_CONCURRENCY` | `5` | konteynerdagi ishlovchi coroutine’lar soni |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | Telegram’dan parallel yuklab olishlar soni |
| `MAX_CONCURRENT_FFMPEG` | `2` | parallel FFmpeg jarayonlari soni |
| `CHUNK_DURATION_SECONDS` | `600` | uzun yozuv bo‘lagining davomiyligi |
| `CHUNK_OVERLAP_SECONDS` | `1.0` | bo‘laklarning ustma-ust tushish oralig‘i (jumlalar uzilib qolmasligi uchun) |
| `MERGE_GAP_SECONDS` | `1.5` | bir so‘zlovchining yonma-yon replikalarini birlashtirish oralig‘i |
| `MAX_FILE_SIZE_MB` | `100` | fayl hajmining mahalliy limiti |
| `MAX_AUDIO_DURATION_SECONDS` | `21600` | maksimal davomiylik (6 soat) |
| `TELEGRAM_MAX_DOWNLOAD_MB` | `100` | lokal Bot API orqali yuklab olish limiti; `--local` rejimi kerak |
| `TELEGRAM_API_URL` | `http://telegram-bot-api:8081` | self-hosted Bot API manzili |
| `TELEGRAM_API_LOCAL` | `true` | Bot API `--local` rejimida ekanini bildiradi |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | — | `my.telegram.org` dan olinadi; lokal Bot API uchun kerak |
| `STORAGE_DIR` | `./data` | vaqtinchalik fayllar va transkripsiyalar joyi |
| `DATABASE_URL` | `postgresql+asyncpg://…` | PostgreSQL manzili (asyncpg) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis manzili (navbat va cheklovlar) |
| `ADMIN_API_TOKEN` | — | `/admin/*` uchun token; berilmasa boshqaruv API’si yopiq bo‘ladi |
| `WEBHOOK_BASE_URL` | bo‘sh | webhook rejimini yoqadi (HTTPS kerak) |
| `WEBHOOK_SECRET_TOKEN` | — | webhook rejimida kamida 16 ta belgidan iborat bo‘lishi shart |
| `LOG_LEVEL`, `LOG_JSON` | `INFO`, `true` | tuzilmali jurnallar (JSON) |

`BOT_TOKEN` va `GEMINI_API_KEY` — `SecretStr`: qiymatlar jurnallarga ham, sozlamalarning
`repr` ko‘rinishiga ham kiritilmaydi.

---

## Bot buyruqlari

| Buyruq | Amal |
|---|---|
| `/start` | salomlashish va standart rejim |
| `/help` | formatlar, cheklovlar va foydalanish yo‘riqnomasi |
| `/status` | joriy vazifa, navbatdagi o‘rin va rejim |
| `/cancel` | kutilayotgan yoki faol vazifani bekor qilish |
| `/mode` | rejim va inline klaviaturani ko‘rsatish |
| `/withtime` | vaqt belgilari bilan rejimni yoqish |
| `/default` | vaqt belgilarisiz rejimni yoqish |

Qo‘llab-quvvatlanadigan formatlar:

- audio: MP3, WAV, M4A, AAC, OGG, FLAC, OPUS (shuningdek OGA, WMA);
- video: MP4, MOV, MKV, WEBM, AVI (shuningdek M4V, MPEG, MPG, TS) — **faqat audioyo‘lak**
  qayta ishlanadi.

Faylni “audio”, “video”, “ovozli xabar” sifatida yoki kengaytmasi tanilgan hujjat qilib yuborish
mumkin. Bot javobi:

1. bosqichlarga qarab yangilanadigan bitta holat xabari (yuklab olish → audioni ajratish →
   jarayon ko‘rsatkichi bilan matnga aylantirish → formatlash);
2. `.txt` hujjati;
3. transkripsiya parchalarini o‘z ichiga olgan 3 tagacha matnli xabar (telefondan nusxalash qulay).

Xatolar, bekor qilish, limitdan oshish va kutish vaqti tugashi haqida o‘zbek tilida tushunarli
xabar yuboriladi.

---

## Transkripsiya rejimlari

**Default** — faqat so‘zlovchilar va matn:

```
Yig‘ilish transkripsiyasi

So‘zlovchi 1:
Assalomu alaykum, hurmatli hamkasblar.

So‘zlovchi 2:
Vaalaykum assalom. Bugun uchta masala bor.
```

**WithTime** — `[HH:MM:SS]` vaqt belgilari bilan:

```
Yig‘ilish transkripsiyasi (WithTime)

[00:00:05] So‘zlovchi 1:
Assalomu alaykum, hurmatli hamkasblar.
```

- Rejim `users` jadvalida saqlanadi va bot qayta ishga tushirilganda ham o‘zgarmaydi.
- Fayl yuborilgan paytda rejim **vazifaga biriktiriladi**: fayl navbatda turganida rejimni
  almashtirsangiz ham, natija o‘zgarmaydi.
- So‘zlovchi nomlari `So‘zlovchi N` shakliga keltiriladi (Gemini bergan turli nomlar bitta so‘zlovchiga birlashtiriladi).

---

## Navbat va parallel ishlash

- `RedisQueue` ikkita sorted set’dan foydalanadi: `stt:queue` (kutilmoqda) va
  `stt:active` (bajarilmoqda). Vazifani qabul qilish atomar Lua-skript orqali amalga oshadi:
  limit tekshiriladi va vazifa navbatdan active holatiga o‘tkaziladi. Shu sabab umumiy Redis’dan
  foydalanadigan bir nechta konteynerda ham 5 ta vazifa limiti saqlanadi.
- Vazifalar navbatga qo‘yilgan vaqt bo‘yicha FIFO tartibida bajariladi; bo‘sh joy paydo bo‘lganda
  navbatdagi birinchi vazifa olinadi.
- Yuklab olishlar, FFmpeg va Gemini so‘rovlari ham qo‘shimcha ravishda TTL’li taqsimlangan
  semaforlar (`app/queue/limits.py`) bilan cheklanadi; jarayon ishdan chiqsa, slotlar bo‘shaydi.
- Standart holatda har bir foydalanuvchida bittadan faol vazifa bo‘ladi (`MAX_ACTIVE_TASKS_PER_USER`).
- Bir xil faylni (`file_unique_id`) qayta yuborish takroriy vazifa yaratmaydi; tayyor transkripsiya
  24 soat keshlanadi (`TRANSCRIPTION_CACHE_TTL_SECONDS`).
- Kutilayotgan vazifa uchun `/cancel` uni navbatdan o‘chiradi; faol vazifa uchun esa bo‘laklar orasida
  va FFmpeg amallari paytida tekshiriladigan bekor qilish bayrog‘ini o‘rnatadi.
- `StaleJobReaper` worker ishdan chiqqan vazifalarni navbatga qaytaradi (Redis’dagi heartbeat
  `QUEUE_STALE_AFTER_SECONDS` qiymatidan eski bo‘lsa).

---

## Uzun yozuvlar

1. FFprobe yozuv davomiyligi va unda audioyo‘lak borligini aniqlaydi.
2. Audio **16 kHz mono FLAC** formatiga ajratiladi/keltiriladi (model uchun yagona kirish formati,
   hajmi ham kichikroq).
3. `plan_segments()` yozuvni `CHUNK_DURATION_SECONDS` bo‘yicha, `CHUNK_OVERLAP_SECONDS` oralig‘i bilan
   bo‘laklarga ajratadi; oxirgi bo‘lak minimal uzunlikdan qisqa bo‘lsa ham tashlab ketilmaydi.
4. Bo‘laklar **ketma-ket** qayta ishlanadi (so‘zlovchilar va tartib barqaror bo‘lishi uchun).
5. `merge_chunk_segments()`:
   - ustma-ust tushish oralig‘idagi to‘liq takroriy segmentlarni olib tashlaydi;
   - tutashgan joyda takrorlangan matn bosh qismini kesadi;
   - mahalliy vaqt belgilariga bo‘lakning vaqt siljishini qo‘shadi;
   - tanaffus `MERGE_GAP_SECONDS` dan qisqa bo‘lsa, bir so‘zlovchining yonma-yon replikalarini birlashtiradi.
6. WithTime rejimidagi vaqt belgilari asl yozuv vaqtiga mos keladi.

`GEMINI_INLINE_MAX_BYTES` dan katta bo‘laklar uchun Files API ishlatiladi (yuklash →
`ACTIVE` holatini kutish → so‘rov yuborish → faylni o‘chirish).

---

## HTTP API va monitoring

| Usul | Yo‘l | Kirish huquqi |
|---|---|---|
| `GET` | `/healthz` | avtorizatsiyasiz |
| `GET` | `/readyz` | avtorizatsiyasiz (ma’lumotlar bazasi, Redis, worker) |
| `GET` | `/admin/stats` | `X-Admin-Token` |
| `GET` | `/admin/tasks/{id}` | `X-Admin-Token` |
| `POST` | `/admin/tasks/{id}/cancel` | `X-Admin-Token` |
| `POST` | `/telegram/webhook` | faqat webhook rejimida, Telegram siri bilan |

`ADMIN_API_TOKEN` berilmagan bo‘lsa, boshqaruv API’si to‘liq o‘chiriladi. Tokenni taqqoslashda
`secrets.compare_digest`.

---

## Masshtablash va webhook rejimi

- **Long polling** (standart rejim) bitta token uchun faqat bitta jarayonga ruxsat beradi.
- Bir nechta konteyner ishlatish uchun webhook’ni yoqing:

```dotenv
WEBHOOK_BASE_URL=https://bot.example.com
WEBHOOK_PATH=/telegram/webhook
WEBHOOK_SECRET_TOKEN=<32+ ta tasodifiy belgi>
```

va konteynerlar oldiga TLS’li reverse proxy (nginx, Caddy, Traefik) o‘rnating.
Navbat va barcha limitlar taqsimlangan — nusxalar sonini gorizontal oshirish mumkin.

`docker-compose.yml` faylida ikkinchi konteynerni ishga tushiruvchi `ha` profili mavjud:

```bash
docker compose --profile ha up -d --build
```

Undan faqat webhook rejimi va yuklamani taqsimlagich bilan birga foydalaning.

---

## 100 MB gacha fayllar

Ommaviy Bot API botlarga faqat **20 MB gacha** bo‘lgan fayllarni beradi. Bu cheklovni faqat
**`--local` rejimida mustaqil ishga tushirilgan Bot API server** olib tashlaydi; `--local`siz
oddiy self-hosted serverda 20 MB limiti saqlanadi.

Loyiha 100 MB fayllarni yuklab olish uchun `TELEGRAM_API_URL` va
`TELEGRAM_API_LOCAL=true` sozlamalaridan foydalanadi. `TELEGRAM_MAX_DOWNLOAD_MB` va
`MAX_FILE_SIZE_MB` standart qiymati 100 MB. Mahalliy API serverining eng yuqori limiti 2000 MB,
ammo bu loyiha 100 MB qilib sozlangan.
Muhim: `--local` rejimida server **diskdagi faylning mutlaq yo‘lini** qaytaradi, shu sababli
server katalogi (`/var/lib/telegram-bot-api`) bot konteyneriga ayni shu yo‘l bo‘yicha ulanilishi kerak.

### Bajarish tartibi

1. <https://my.telegram.org> saytidan `api_id` va `api_hash` oling (bular bot tokeni emas).
2. `.env` faylida quyidagilarni belgilang:

   ```dotenv
   TELEGRAM_MAX_DOWNLOAD_MB=100
   MAX_FILE_SIZE_MB=100
   TELEGRAM_API_URL=http://telegram-bot-api:8081
   TELEGRAM_API_LOCAL=true
   TELEGRAM_API_ID=123456
   TELEGRAM_API_HASH=api_hashingiz
   ```

   `MAX_FILE_SIZE_MB` — yuklab olingandan keyingi alohida mahalliy cheklov; u kerakli fayl
   hajmidan kichik bo‘lmasligi kerak.
3. Server va botni ishga tushiring:

   ```bash
   docker compose --profile local-api up -d --build
   ```

   Windowsda bitta buyruq bilan (Docker Desktop'ni ishga tushiradi, 8080-portdagi
   eski jarayonni to'xtatadi va `/readyz` javobini kutadi):

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\start-live.ps1
   ```

   Docker Desktop va WSL2 talab qilinadi (o'rnatgandan so'ng qayta yuklash kerak).

   `telegram-bot-api` servisi `docker-compose.yml` faylida allaqachon tavsiflangan; umumiy
   `bot-api-data` volume’i serverga ham, bot konteynerlariga ham
   `/var/lib/telegram-bot-api` yo‘li bo‘yicha ulanadi.

4. Ommaviy API’dan mahalliy serverga birinchi marta o‘tayotganda, yangilanishlar yo‘qolib
   qolmasligi yoki takrorlanmasligi uchun bulutli API’da `logOut` chaqirish tavsiya etiladi.
   Avval botning joriy nusxasini to‘xtating, so‘ng:

   ```powershell
   $token = (Select-String -Path .env -Pattern '^BOT_TOKEN=').Line -replace '^BOT_TOKEN=',''
   curl.exe -s "https://api.telegram.org/bot$token/logOut"
   ```

   Shundan keyin bot faqat mahalliy server orqali ishlaydi. `TELEGRAM_API_URL` va
   `TELEGRAM_API_LOCAL` sozlamalarini olib tashlab, avvalgi rejimga qaytish mumkin.

5. `/readyz` holatini tekshiring, 20 MB dan katta va 100 MB gacha bo‘lgan fayl yuboring, so‘ng `/status` buyrug‘ini tekshiring.

### Docker’siz

`telegram-bot-api` rasmiy bajariluvchi faylini shu kompyuterda ishga tushiring:

```bash
telegram-bot-api --api-id=123456 --api-hash=... --local \
  --http-port=8081 --dir=/var/lib/telegram-bot-api
```

va `.env` faylida quyidagilarni belgilang:

```dotenv
TELEGRAM_API_URL=http://127.0.0.1:8081
TELEGRAM_API_LOCAL=true
TELEGRAM_MAX_DOWNLOAD_MB=100
MAX_FILE_SIZE_MB=100
```

`--dir` katalogi bot jarayoni uchun ochiq bo‘lishi kerak (bir kompyuterda ishlaganda u allaqachon
mavjud). Bot va server turli yo‘llardan foydalanadigan alohida konteynerlarda bo‘lsa, standart
`FilesPathWrapper` mos kelmaydi — katalogni ikkala konteynerda ham bir xil yo‘lga ulang.

### Rejim cheklovlari

- Mahalliy server qabul qiladigan maksimal hajm taxminan **2000 MB**;
  `TELEGRAM_MAX_DOWNLOAD_MB` shu qiymatdan oshmasligi kerak.
- `--local` rejimida fayllar server diskida saqlanadi va avtomatik o‘chirilmaydi;
  `bot-api-data` volume’i kattalashib boradi. Uni vaqti-vaqti bilan tozalang.
- Bot konteyneri `uid 10001` bilan ishlaydi, server esa fayllarni `uid 101` bilan yaratadi.
  Jurnallarda `Permission denied` chiqsa, `bot-api-data` ruxsatlarini tekshiring
  (bot fayllarni o‘qiy olishi kerak).
- `--local` rejimida webhook bulutli API’da emas, mahalliy serverda ro‘yxatdan o‘tkazilishi kerak;
  polling odatdagidek ishlaydi.

## Testlar

Testlarni ishga tushirish uchun Docker, PostgreSQL yoki haqiqiy Gemini kerak emas:
`sqlite+aiosqlite` va `fakeredis[lua]` ishlatiladi; FFmpeg haqiqiy bo‘lib, test fayllarini
yaratadi. Gemini va Telegram’ga tarmoq orqali yuboriladigan so‘rovlar mock qilinadi.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

Testlar quyidagilarni qamrab oladi:

- `/start`, `/help`, `/status`, `/cancel`, `/mode`, `/default`, `/withtime` buyruqlari;
- audio/video tekshiruvi, audioyo‘lak yo‘qligi, buzilgan fayllar va davomiylik limiti;
- videodan audio ajratish, uzun faylni bo‘laklash, chegaralarda ma’lumot yo‘qolmasligi;
- Gemini JSON’ini tahlil qilish (jumladan code fence va satr ko‘rinishidagi vaqt belgilari),
  qayta urinish/kutish, kvota xatolari va yaroqsiz JSON;
- segmentlarni birlashtirish, ustma-ust tushgan qismlarni takrorlardan tozalash, vaqt belgilarini
  siljitish va ikkala rejim;
- navbat: 5 ta limit va oltinchisining kutishi, FIFO, idempotentlik, bekor qilish, navbatga qaytarish,
  eskirgan slotlarni tiklash, ikki nusxa uchun umumiy limit;
- yuklama ssenariysi: bir vaqtda 6 foydalanuvchi, eng yuqori ko‘rsatkich ≤ 5, oltinchisi kutadi;
- vazifaning boshidan oxirigacha bajarilishi (audio va video) va vaqtinchalik fayllarni tozalash;
- API: holat/tayyorgarlik, boshqaruv API’si avtorizatsiyasi, vazifani bekor qilish, webhook siri.

Faqat yuklama testini ishga tushirish:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -k load
```

---

## Cheklovlar va muhim eslatmalar

- **20 MB** — Telegram Bot API ommaviy xizmatida bot yuklab olishi mumkin bo‘lgan fayl hajmi limiti.
  Katta yozuvlar uchun `--local` rejimidagi mahalliy Bot API server kerak; uni yoqish bo‘yicha
  ko‘rsatmalarni [“100 MB gacha fayllar”](#100-mb-gacha-fayllar) bo‘limidan ko‘ring.
- `MAX_FILE_SIZE_MB` (100) — qo‘shimcha mahalliy cheklov.
- **Gemini API kaliti**: kalitni <https://aistudio.google.com/apikey> saytidan olish kerak.
  `AQ.…` ko‘rinishidagi kalitlar boshqa turdagi token bo‘lishi va `generateContent` uchun
  yaroqsiz bo‘lishi mumkin; `401/403` xatosi yuz bersa, yangi kalit oling. Qiymat faqat `.env`
  faylida saqlanadi va jurnalga yozilmaydi.
- **Model**: nomi faqat `GEMINI_MODEL` orqali beriladi. Mavjud modellar ro‘yxati loyiha/kalitga
  bog‘liq. Ishlab chiqish vaqtida tekshirilganlari: `gemini-3.5-flash-lite`, `gemini-3.5-flash`.
  Eskirgan (`gemini-2.5-flash`, `gemini-3-flash-lite`) modellar `404 NOT_FOUND` qaytarishi mumkin.
  Amaldagi model nomini tekshirish:

  ```powershell
  .\.venv\Scripts\python.exe -c "from app.core.config import get_settings; print(get_settings().gemini_model)"
  ```

- Gemini qat’iy ma’noda diarizatsiya vositasi emas: so‘zlovchilarni model aniqlaydi va ular
  evristik usulda me’yorlashtiriladi. Nutqlar kuchli ustma-ust tushadigan yozuvlarda ajratish
  sifati pastroq bo‘ladi.
- Production muhitida `create_all` o‘rniga Alembic va TLS’li tashqi reverse proxy’dan foydalaning.
- `.env` faylini commit qilmang: unda haqiqiy tokenlar bor. @BotFather’da tokenni yangilash eski
  tokenni darhol bekor qiladi.

---

## Muammolarni aniqlash

| Alomat | Sababi / yechimi |
|---|---|
| `ffmpeg not found` | FFmpeg `PATH` ichida emas; `FFMPEG_BINARY`/`FFPROBE_BINARY` ni belgilang |
| Gemini’dan `401/403` | kalit noto‘g‘ri yoki modeldan foydalanish huquqi yo‘q |
| Gemini’dan `404 NOT_FOUND` | model hisob uchun mavjud emas; `GEMINI_MODEL` ni almashtiring |
| `429 RESOURCE_EXHAUSTED` | kvota tugagan; `GEMINI_MAX_CONCURRENCY` ni kamaytiring, qayta urinishni yoqing |
| Bot javob bermayapti | `docker compose logs bot`, `/readyz` va `BOT_TOKEN` yaroqliligini tekshiring |
| “Fayl juda katta” | fayl `TELEGRAM_MAX_DOWNLOAD_MB` (ommaviy API’da 20 MB) yoki `MAX_FILE_SIZE_MB` limitidan katta |
| Vazifa “osilib qoldi” | heartbeat/reaper holatini ko‘ring; worker ishdan chiqsa, vazifa navbatga qaytadi |
| `Conflict: terminated by other getUpdates` | ikkita polling nusxasi ishga tushgan: bittasini qoldiring yoki webhook’ni yoqing |

Jurnallar tuzilmali (`LOG_JSON=true`), vazifa va foydalanuvchi bo‘yicha bog‘langan;
maxfiy qiymatlar niqoblanadi.
