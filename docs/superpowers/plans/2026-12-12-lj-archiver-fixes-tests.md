# План исправлений LiveJournal Archiver и локальных тестов

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Починить подтверждённые баги `lj_archiver.py` и покрыть код локальными (офлайн, без сети и без Chromium) тестами, не публикуя проект на GitHub.

**Architecture:** Монолит не распиливаем (YAGNI): точечно выделяем только чистые парсеры (`parse_month_page`, `has_comments`) и построение CLI (`build_parser`) ради тестируемости. Вся работа с браузером в тестах заменяется фейковым `Page`/`BrowserContext`; сеть, реальный LiveJournal и содержимое `archive*` тестами не затрагиваются. Каждая задача завершается локальным коммитом (репозиторий инициализируется локально в задаче 0, remote не настраивается).

**Tech Stack:** Python ≥ 3.10, pytest (добавить в `requirements-dev.txt`), playwright, beautifulsoup4, markdownify, requests, tqdm, ebooklib.

**Spec:** Отдельного документа нет; требования — результат анализа от 2026-12-12 (список дефектов в «Review Focus» и задачах ниже), строки указаны по текущему `lj_archiver.py` (955 строк).

## Global Constraints

- Тесты **только локальные**: без сети, без запуска Chromium/Playwright, без чтения `archive*` и `.env` (фикстуры — рукописный синтетический HTML, похожий на разметку LJ только в объёме используемых селекторов).
- Коммиты только локальные (`git init` в задаче 0); **push/remote/GitHub — вне плана**.
- Существующие данные в `archive*` не удалять и не перемещать; бэкапы `lj_archiver.py.*` и `.V1/` не удалять — только занести в `.gitignore`.
- Совместимость checkpoint'а: старые `checkpoint.json` должны загружаться (нехватка новых ключей → дефолты), либо ротация в `.bak` с логом — не падение.
- Флаги форматов по-прежнему через env (`LJ_ENABLE_*`), но с возможностью выключения с CLI.
- Требования из README (имена файлов `{date}_{time}.{title}.{ext}`, структура каталогов) не менять без правки README в задаче 10.

## Review Focus

- Дублирующиеся куски HTML в календарной странице получают чужое время поста из-за `parts.index(part)` (стр. 476) — тест с двумя одинаковыми ссылками.
- Прерванная запись `checkpoint.json` и устаревший диапазон/юзернейм в кэше постов (стр. 786–810) — тест атомарности и инвалидации.
- PDF/A помечается готовым при провале Ghostscript (стр. 715–716), WARC на деле не WARC (стр. 748), EPUB дублируется при повторных запусках (стр. 735) — тесты на каждый экспортер.
- Пустой/длинный/кириллический заголовок и `//`-ссылки картинок ломают имена файлов и EPUB (стр. 123–128, 159–166) — параметризованные тесты.
- Случайный сетевой вызов или чтение `.env`/`archive*` в тестах — все внешние вызовы заменены моками, сеть в тестах запрещена фикстурой.

---

### Task 0: Окружение, локальный git, тестовый каркас

**Files:**
- Modify: `.gitignore` (дополнить паттерны: `archive*/`, `lj_archiver.py.2*`, `lj_archiver.py.v*`, `.V1/`)
- Create: `requirements-dev.txt` (`pytest>=8`)
- Create: `tests/conftest.py`
- Create: `tests/test_smoke.py` (один тест: импорт модуля и `build_parser` пока нет — просто `sanitize_filename("a b") == "a_b"`)

**Interfaces:**
- Produces: рабочий `venv` (пересоздан под доступный интерпретатор), `tests/conftest.py` с autouse-фикстурой `lj_logger` (ставит `lj_archiver.logger` в логгер с `NullHandler`), `no_network` (monkeypatch `socket.create_connection` → `AssertionError`).

- [ ] Пересоздать venv: в системе нет python3.11, есть 3.13 → `rm -rf venv && python3 -m venv venv && venv/bin/pip install -r requirements.txt -r requirements-dev.txt` (Chromium для юнит-тестов не нужен — `playwright install` только для ручного smoke, отдельной командой).
- [ ] Дополнить `.gitignore`, `git init`, первый коммит (`chore: init repo, gitignore, test deps`). Remote не создавать.
- [ ] Написать `conftest.py` и `test_smoke.py`, запустить `venv/bin/python -m pytest -q` → PASS; `venv/bin/python lj_archiver.py --help` → работает (раньше падал на импорте playwright).

### Task 1: Утилиты — `sanitize_filename`, `normalize_url`

**Files:**
- Modify: `lj_archiver.py:123-133`
- Test: `tests/test_utils.py`

**Interfaces:**
- Produces: `sanitize_filename(s: str) -> str` — пустая строка/только пробелы → `"untitled"`; срезает ведущие/замыкающие точки и пробелы; обрезка ≤100 символов; существующая замена `[\\/*?<>|:]`→`_` и пробелов→`_` сохраняется.

- [ ] Тесты: `sanitize_filename("")=="untitled"`, `("  a/b:c  ")=="a_b_c"`, длинный заголовок обрезается, кириллица сохраняется, `normalize_url("http://x.livejournal.com/1.html?a=1")=="https://x.livejournal.com/1.html"`.
- [ ] Запуск → FAIL (пустая строка). Реализовать. Запуск → PASS. Commit `fix: sanitize empty/long titles`.

### Task 2: Сбор постов — чистый парсер календаря и таймаут навигации

**Files:**
- Modify: `lj_archiver.py:409-512` (выделить парсер, исправить `timeout`, `parts.index`)
- Test: `tests/test_collect_posts.py` (+ `FakePage` в том же файле или `tests/fakes.py`)

**Interfaces:**
- Produces: `parse_month_page(html: str, year: int, month: int) -> list[dict]` (ключи `url/date/time/title`, дедуп внутри страницы, сортировка не требуется — сортировка остаётся в `collect_posts`); `DEFAULT_PAGE_TIMEOUT = float(os.getenv("LJ_PAGE_TIMEOUT", "30"))`.
- Consumes: `normalize_url` (task 1).

- [ ] Тесты на синтетическом HTML `dd.viewsubjects` с `<dt>`-датой: два поста с одинаковым текстом ссылки, но разным временем → время не перепутано (регрессия стр. 476 через `enumerate`); ссылка без времени → `00:00`; `collect_posts` с `FakePage` → `page.goto` вызван с `timeout=30000` (регрессия стр. 430, было 1500 мс).
- [ ] Запуск → FAIL. Реализовать `parse_month_page`, использовать его в `collect_posts`, таймаут из `DEFAULT_PAGE_TIMEOUT`. Запуск → PASS. Commit `fix: month page parsing and navigation timeout`.

### Task 3: Checkpoint — атомарность, инвалидация, дедупликация

**Files:**
- Modify: `lj_archiver.py:298-332, 786-810`
- Test: `tests/test_checkpoint.py`

**Interfaces:**
- Produces: `_empty_checkpoint()` дополнен ключом `"meta": {}`; `checkpoint_matches(cp, username, start_year, end_year) -> bool` (сравнение с `cp["meta"]`, отсутствующая meta → `False` при заданных аргументах); `save_checkpoint()` пишет во временный файл в той же папке и `os.replace`; в `run()` после сбора постов `checkpoint["meta"] = {...}`; `add_unique(cp, key, url)` (хелпер, добавляет только если нет).
- Backward compat: старый checkpoint без `meta` загружается, `posts` игнорируются при несовпадении meta.

- [ ] Тесты: round-trip save/load в `tmp_path`; повреждённый JSON → пустой checkpoint (не падение); meta не совпадает по году → `checkpoint_matches is False`; `add_unique` дважды → один элемент; после `save_checkpoint` не остаётся `*.tmp`.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `fix: atomic checkpoint with range invalidation`.

### Task 4: CLI — `build_parser()`, выключаемые флаги

**Files:**
- Modify: `lj_archiver.py:862-955` (вынести `build_parser() -> argparse.ArgumentParser`, значения env читать внутри неё)
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `build_parser()`; все форматные/режимные опции — `argparse.BooleanOptionalAction` (`--pdf/--no-pdf`, `--md/--no-md`, `--epub/--no-epub`, `--warc/--no-warc`, `--pdfa/--no-pdfa`, `--read-only/--no-read-only`, `--headless/--no-headless`, `--verbose/--no-verbose`), дефолты из env как сейчас. `main()` использует `build_parser().parse_args()`.

- [ ] Тесты (monkeypatch env до вызова `build_parser()`): `LJ_ENABLE_PDF=1` + `--no-pdf` → `args.pdf is False`; без флагов при `LJ_ENABLE_MD=0` → `args.md is False`; `--no-headless` работает; отсутствие кред → `SystemExit` из-под `main` не тестируем, проверяем `args.username is None`.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `fix: toggleable CLI flags via BooleanOptionalAction`.

### Task 5: `archive_post` — семантика экспортеров (PDF/A, EPUB без MD, дубли)

**Files:**
- Modify: `lj_archiver.py:544-763`, `198-226` (возврат `convert_pdf_to_pdfa` уже `Optional[Path]`)
- Test: `tests/test_archive_post.py` (`FakeContext`/`FakePage`: `goto`, `content`, `wait_for_timeout`, `pdf(path)` пишет байты, `close`)

**Interfaces:**
- Produces/меняет поведение: `pdfa_done` пополняется **только** если `convert_pdf_to_pdfa` вернул не `None`; `.md` пишется только при `md=True`, данные для EPUB собираются при `epub=True` независимо от `md` (без дублей в `epub_data`); успешный пост удаляет свои записи из `failed`; `checked` — без дублей (`add_unique` из task 3).

- [ ] Тесты: (а) Ghostscript отсутствует (monkeypatch `convert_pdf_to_pdfa` → `None`) → `pdfa_done` пуст; (б) `epub=True, md=False` → нет `.md`, одна запись `epub_data`, повторный вызов → дубля нет; (в) `read_only=True` → ни одного файла не создано (но навигация была); (г) пост есть в `failed`, повторный успех → записи нет.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `fix: exporter bookkeeping in archive_post`.

### Task 6: Комментарии и логин — убрать дубль, раскрытие петлёй, тест логина

**Files:**
- Modify: `lj_archiver.py:335-407, 514-541` (удалить одно из двух определений `expand_comments`)
- Test: `tests/test_comments_login.py`

**Interfaces:**
- Produces: `has_comments(soup: BeautifulSoup) -> bool` (выделена из `archive_post`, стр. 637–649); `expand_comments(page)` — до 3 проходов «скролл + клики», выход когда за проход не раскрыто ни одного нового элемента; `retry_async` используется в навигации `archive_post` вместо ручного повтора (или удаляется, если не прижился — выбрать одно и зафиксировать тестом).

- [ ] Тесты: `has_comments` — маркеры комментариев есть/нет/no-comment; `expand_comments` на фейке, где кнопки появляются на 2-м проходе → вызваны оба раза, на 3-м пусто → стоп; `login` — фейк с переходом URL без `login` → `True`, с оставшимся `login` и найденной ссылкой профиля → `True`, иначе `False`.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `refactor: single expand_comments with multi-pass expansion`.

### Task 7: Картинки — не блокировать цикл, относительные URL

**Files:**
- Modify: `lj_archiver.py:147-196, 725`
- Test: `tests/test_images.py`

**Interfaces:**
- Produces: `async def embed_images_and_save(soup, md_post_dir, date_str) -> tuple[int, list[tuple[str,str]]]` — скачивание через `asyncio.to_thread(requests.get, ...)` и `await asyncio.sleep(...)` вместо `time.sleep`; `//host/img.jpg` нормализуется в `https://host/img.jpg`; `data:` и не-http/src пропущены; сигнатура возврата не меняется (вызывающий код в `archive_post` обновить на `await`).

- [ ] Тесты (monkeypatch `requests.get` с фейковым ответом): счётчик скачанных, переписанный `src` на `./images/...`, base64 в возврате; HTTP 500 → не скачан, остальные обработаны; `//cdn/...` → скачан по https.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `fix: async image downloading, protocol-relative URLs`.

### Task 8: EPUB — экранирование, язык, структура

**Files:**
- Modify: `lj_archiver.py:228-296`
- Test: `tests/test_epub.py`

**Interfaces:**
- Produces: `create_epub(posts_data, username, output_path)` — `title`/`date` экранируются `html.escape`; язык книги: `ru`, если в заголовках/HTML постов есть кириллица, иначе `en`; картинки получают уникальные `file_name` даже при одинаковых именах у разных постов (префикс индекса поста).

- [ ] Тесты: собрать EPUB из 2 постов в `tmp_path`, открыть как zip: есть `content.opf` и главы, заголовок `<script>` экранирован (`&lt;script&gt;`), язык `ru` при кириллице; одинаковые имена картинок у постов не коллидируют.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `fix: epub escaping, language, image collisions`.

### Task 9: WARC — настоящий формат вместо голого HTML

**Files:**
- Modify: `lj_archiver.py:745-752`, при необходимости `requirements.txt` (если выбрать `warcio`)
- Test: `tests/test_warc.py`

**Interfaces:**
- Produces: `write_warc(path: Path, url: str, html: str, date_iso: str) -> None` — минимальный валидный WARC 1.0 **без новых зависимостей**: рекорд `warcinfo` + рекорд `response`, корректный `Content-Length` в байтах (utf-8), `WARC-Target-URI`, `WARC-Date`. Решение о самописном врайтере vs `warcio` фиксируется на ревью плана (рекомендация — самописный, формат простой и стабильный).

- [ ] Тесты: файл начинается с `WARC/1.0`, есть оба рекорда, `Content-Length` совпадает с фактической длиной тела, тело содержит исходный HTML (включая кириллицу), URI совпадает.
- [ ] Запуск → FAIL. Реализовать. Запуск → PASS. Commit `fix: write real WARC records instead of raw html`.

### Task 10: Документация и финальная верификация

**Files:**
- Modify: `README.md`, `README.ru.md`, `CHANGELOG.md` (секция Unreleased), при необходимости `.env.example` (+`LJ_PAGE_TIMEOUT`)

**Interfaces:**
- N/A — документация/догоняющие правки по итогам задач 2–9.

- [ ] Привести README в соответствие с кодом: имя файла с временем, каталог `pdfa/`, флаги `--no-*`, `LJ_PAGE_TIMEOUT`, настоящий WARC; в CHANGELOG — записи по Fixes.
- [ ] Полный прогон: `venv/bin/python -m pytest -q` → все PASS; `venv/bin/python -m py_compile lj_archiver.py`; `venv/bin/python lj_archiver.py --help` → OK. Ручной smoke с настоящим LJ и Chromium — только по отдельному указанию (не часть тестов), в плане — галочка «пропущено/выполнено вручную».
- [ ] Commit `docs: sync README/CHANGELOG with fixes`.

## Вне плана (сознательно)

- Распил монолита на пакет/модули, GUI, 2FA LiveJournal, сжатие архива, дедупликация постов по содержимому (из «Planned» в CHANGELOG) — отдельными планами, если понадобятся.
- Интеграционные тесты с настоящим браузером/сетью — только ручной smoke.

## Проверка закрытия дефектов из анализа

| Дефект анализа | Задача |
|---|---|
| Таймаут 1500 мс при сборе календаря | 2 |
| `parts.index(part)` — чужое время | 2 |
| `pdfa_done` при провале конверсии | 5 |
| «WARC» = голый HTML | 9 |
| Флаги нельзя выключить из CLI | 4 |
| Checkpoint: неатомарно, без инвалидации, дубли | 3, 5 |
| Дубль `expand_comments`, мёртвый `retry_async` | 6 |
| Блокирующие `requests`/`time.sleep` в async | 7 |
| EPUB: без экранирования, `lang=en`, дубли | 5, 8 |
| `gitignore` без точки, нет git, битый venv | 0 |
| Нет тестов | 0–9 (каждая задача TDD) |
