# Публикация документации

1. Проверьте, что корневой `README.md` пригоден для открытой публикации. `make docs-stage` создаёт закрытый кандидат под `tmp/docs/` и печатает его абсолютный путь и SHA-256 каждого файла.
2. Передайте этот путь буквально: `make docs-diff CANDIDATE=/точный/путь`. Команда сравнивает только перечисленные ниже файлы, без записи. Отсутствие ссылки или каталога назначения считается ошибкой.
3. После проверки: `make docs-publish CANDIDATE=/точный/путь`. Цель требует локальную игнорируемую ссылку `./public`, которая ведёт точно в `/home/xakki/shared/html/media-tools`; каталог должен уже существовать. Изменённые прежние файлы сохраняются в закрытом каталоге под `tmp/docs/`. Публикация атомарна пофайлово, не целиком; HTML ставится последним. Не запускайте несколько публикаций одновременно. При частичном сбое повторите ту же команду с тем же кандидатом после устранения причины. Совпадающие файлы не переписываются.

Список доступных файлов для nginx: `index.html` (также `/`), `README.md`, `viewer.css`, `viewer.js`, `markdown-it.min.js`, `markdown-it.LICENSE.txt`. Любые другие URI, включая временные `.docs-*`, должны отклоняться; без листинга и без fallback на `index.html` для неизвестных URI. Изменение nginx не входит в Make-цели. Файлы полностью публичны; не добавляйте личные данные в README. Справка: `python3 tools/docs_publish.py --help`.

## Источник markdown-it

Версия **15.0.3**, официальный пакет npm `https://registry.npmjs.org/markdown-it/-/markdown-it-15.0.3.tgz`. Метаданные npm указывают репозиторий `https://github.com/markdown-it/markdown-it` и `gitHead` `a8c00d474ec9b304fad9b71c16d6fa8b4909279e`. SHA-512 архива проверен по `dist.integrity`: `sha512-+Az7Ojz3iRGu8KYMvJ6xVhvrxP3eE+vEtJX75Ow88XBpcQNV/0lGX5ZynIIBftREo4DC2jsveAMDaeltmm8QvQ==`.

| Путь в npm-архиве | Локальный файл | SHA-256 |
| --- | --- | --- |
| `package/dist/browser/markdown-it.umd.min.js` | `site/markdown-it.min.js` | `391f2aa638e75e6c7859d0a5c5650ef0956722a45998f17e05b83bc655778e1e` |
| `package/LICENSE` | `markdown-it.LICENSE.txt` | `792c48c5a849a15fdf9e37e8bcf9e6d1dd13b32b46c642a748a0a46a9919d473` |

Оба файла извлечены без изменений. Source map не публикуется. В браузере не нужен CDN.
