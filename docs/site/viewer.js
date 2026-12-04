'use strict';

(async () => {
  const renderer = window.markdownit({ html: false });
  const response = await fetch('./README.md', { credentials: 'omit', redirect: 'error' });
  if (!response.ok) return;
  document.getElementById('readme').innerHTML = renderer.render(await response.text());
})().catch(() => {
  // При ошибке остаётся статическая ссылка на исходный текст.
});
