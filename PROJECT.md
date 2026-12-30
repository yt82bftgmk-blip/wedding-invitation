Перед началом прочитай файл PROJECT.md в корне проекта:
/Users/viktorkhristenko/.gemini/antigravity/scratch/wedding-invitation/PROJECT.md

Краткая сводка:
- Локальная папка проекта: /Users/viktorkhristenko/.gemini/antigravity/scratch/wedding-invitation
- GitHub: https://github.com/yt82bftgmk-blip/wedding-invitation (ветка main)
- Основной хостинг (Debian 13 LXC, brat-bot, через Tailscale Funnel, 24/7):
  - Живой сайт: https://nazar-sofia.tail0653f8.ts.net/
  - Секретная админ-панель: вынесена на отдельный путь (`WEDDING_ADMIN_PATH` в systemd) и дополнительно защищена HTTP Basic Auth (`/root/.wedding_admin_basic_auth`). Стандартные `/admin` и `/admin.html` скрыты и отдают `404` (и в `nginx`, и в `server.py`).
  - SSH-доступ: `ssh root@100.101.180.69` (по ключу `~/.ssh/id_ed25519`; на Mac должен быть включён Tailscale).
  - Папка приложения на сервере: `/opt/wedding-invitation`
  - Секреты и БД на сервере вынесены в `/opt/wedding-data/` (права 700/600): `config.json` (`WEDDING_CONFIG_PATH`) и `wedding.db` (`WEDDING_DB_PATH`).
  - Архитектура: `Tailscale Funnel -> nginx (127.0.0.1:8081, real_ip, rate limit, OWASP-заголовки, fail2ban) -> wedding.service / server.py (127.0.0.1:8080, ThreadingHTTPServer, Restart=always)`.
  - Ежедневный бэкап БД: `/etc/cron.daily/wedding-db-backup` -> `/var/backups/wedding/wedding_YYYY-MM-DD.db` (14 дней, права 600). Откаты: `/var/backups/wedding-pre-hardening/`, `/var/backups/wedding-pre-admin-move/` и `/Volumes/USB/Откат приложения/`.
- Основные файлы:
  - `public/index.html`, `public/style.css` (`?v=14`), `public/app.js` (`?v=35`), `public/robots.txt` — двуязычный гостевой сайт (RU / HE RTL), закрыт от индексации (`noindex, nofollow` + `Disallow: /`), Open Graph мета-теги и SVG-favicon (`N&S`), запоминание выбранного языка в `localStorage` (`wedding_lang`), приветственное окно `#welcome-modal` (кнопка «Читать нашу историю» закрывает окно и оставляет гостя в самом верху страницы, чтобы он видел дату и время свадьбы), случайный плеер из 4 треков (`track_1`, `track_2`, `track_4`, `track_5`, `preload="none"`, компактный вид на мобильных), адаптация под увеличенный шрифт на телефонах и защита от вылета при зуме на iOS, плавные эффекты появления при скролле, раздел «Наша история» (4 главы с `#story-img-0..3`), «Фотоальбом любви» с `#photo-story-modal`, блок «Место проведения» с Waze, Google Maps и кнопками «Добавить в календарь» (Google Calendar + `.ics`), блок Bit и отдельная полноэкранная страница RSVP (`#rsvp-page-overlay`) с honeypot `#website_url`, встроенным баннером ошибок `#rsvp-validation-error`, блоками «Семья» (Дети до 12 и Муж/Жена и родные) и «Дополнительные гости», без бейджа «Итого: 1».
  - `public/admin.html` — закрытая админ-панель с редактированием текстов (RU/HE) и автопереводом RU -> HE, фото, Bit, доп. пунктов анкеты, таблицей гостей, синхронизацией с Google Таблицей, Telegram-ботом и бэкапом.
  - `public/uploads/` — загруженные и обработанные фото сайта (в т.ч. `smile_tenderness.jpg`).
  - `server.py` — Python 3.13 сервер, SQLite (`wedding.db`), API (валидация полей, лимиты тела 64KB/15MB, rate limit по `X-Forwarded-For`, `check_admin()` на всех админ-ручках), Telegram-бот и sync с Google Таблицей.
  - `sync_live.py` — точная 1:1 выгрузка живых данных с https://nazar-sofia.tail0653f8.ts.net/api/backup в локальный репозиторий.

Правила работы:
1. Сохраняй поддержку двух языков (русский и иврит RTL).
2. Не добавляй ссылку на админку в публичный футер гостевого сайта.
3. Не меняй намеренные решения: кнопка «Читать нашу историю» в Welcome-модалке оставляет гостя вверху страницы; бейджа «Итого: N» в RSVP нет; защита от вылета при зуме на iOS в `style.css` сохраняется.
4. ПЕРЕД любым деплоем/пушем обязательно запускай `python3 sync_live.py`, чтобы подтянуть живые правки (`config.json` / `wedding.db` / `public/uploads`) с https://nazar-sofia.tail0653f8.ts.net.
5. После изменений в коде обновляй `?v=...` в `public/index.html`, заливай файлы на сервер (`scp ... root@100.101.180.69:/opt/wedding-invitation/... && ssh root@100.101.180.69 "systemctl restart wedding.service"`) и пушь в GitHub.

МОЯ СЛЕД ЗАДАЧА: 
