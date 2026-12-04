# DESIGN.md — Strict Tactile Engineer's Notebook & Blueprint (`tt_bot` v3.0)

Дизайн-спецификация сайта-блокнота (`docs/index.html` и `docs/showcase/index.html`). Жёсткий, чёткий инженерный блокнот без «AI-slop».

## 1. Визуальная система (`data-theme`)
- **📄 Блокнот (`paper`, по умолчанию)**: жёсткие `2px` контуры `#111827`, hard-offset тени `3px 3px 0`, лист в линейку `#fffdf7`, красное поле `#df7d8a`, нумерация строк и закладки-индексы справа.
- **📐 Чертёж (`blueprint`)**: чертёжная сетка `#0b1930` с циановыми акцентами `#38bdf8` и синхронизацией `localStorage` между `/` и `/showcase/`.

## 2. Строгий UI/UX стандарт
- **Клавиатурная навигация**: `⌘K` / `Ctrl+K` Command Palette, `R` — прогон проверок, `T` — переключение темы, `1–5` — инспекция узлов, `?` — справка, `Esc` — закрытие модалок.
- **Zero-CLS и `tabular-nums`**: счётчики SLA, P50, P95, задержек и графиков без сдвигов макета.
- **SEO & Accessibility**: чистая статика без React-бандлера, `<title> <= 70` символов на каждой странице, `docs/og-card.png` (1200×630), `sitemap.xml`, `robots.txt` и `docs/.nojekyll`.
