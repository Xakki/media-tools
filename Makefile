PYTHON ?= python3

.DEFAULT_GOAL := help

override MEDIA_TARGETS := autorotate autorotate-apply repair repair-apply dedupe dedupe-plan dedupe-apply dedupe-revert dedupe-revert-apply \
	rename rename-apply rename-rollback rename-rollback-apply \
	short-video short-video-apply short-video-revert short-video-revert-apply \
	sidecar sidecar-apply sidecar-revert sidecar-revert-apply \
	video-info video-render video-render-apply video-stabilize video-stabilize-apply

# Присваивания Make из командной строки обычно раскрываются перед экспортом.
# Настройки приложения должны попасть в Python буквально, как из обычного окружения.
override MEDIA_KEYS := ENV_FILE LIBRARY AUTOROTATE_OUTPUT AUTOROTATE_OPTS REPAIR_OUTPUT REPAIR_OPTS DEDUPE_PLAN DEDUPE_MODE RENAME_JOURNAL VIDEO_INPUT VIDEO_OUTPUT \
	DEDUPE_OPTS DEDUPE_REVERT_OPTS RENAME_OPTS RENAME_ROLLBACK_OPTS \
	SHORT_VIDEO_OPTS SHORT_VIDEO_REVERT_OPTS SIDECAR_OPTS SIDECAR_REVERT_OPTS \
	VIDEO_RENDER_OPTS VIDEO_STABILIZE_OPTS
$(foreach key,$(MEDIA_KEYS),$(if $(filter command line,$(origin $(key))),$(eval override $(key) := $$(value $(key)))$(eval export $(key))))

.PHONY: help install-natives test $(MEDIA_TARGETS)
help:
	@printf '%s\n' \
	  'Настройка: cp .env.example .env; заполните пути или используйте ENV_FILE=/путь/к/профилю.env.' \
	  'make install-natives — опциональные нативные зависимости; make test — синтетические тесты; make test-media — нативный стенд.' \
	  'Операции (без -apply только просмотр/план):' \
	  '  autorotate / autorotate-apply' \
	  '  repair / repair-apply' \
	  '  dedupe / dedupe-plan / dedupe-apply / dedupe-revert / dedupe-revert-apply' \
	  '  rename / rename-apply / rename-rollback / rename-rollback-apply' \
	  '  short-video / short-video-apply / short-video-revert / short-video-revert-apply' \
	  '  sidecar / sidecar-apply / sidecar-revert / sidecar-revert-apply' \
	  '  video-info / video-render / video-render-apply / video-stabilize / video-stabilize-apply' \
	  'Пути, настройки и примеры: README.md.'

install-natives:
	sh tools/setup-native.sh

test:
	PATH="$(CURDIR)/.tools/bin:$$PATH" PYTHONPATH="$(CURDIR)/src" $(PYTHON) -m unittest discover -s tests -v

$(MEDIA_TARGETS):
	@$(PYTHON) tools/make_media.py $@

.PHONY: test-media
test-media:
	PATH="$(CURDIR)/.tools/bin:$$PATH" PYTHONPATH="$(CURDIR)/src" $(PYTHON) test/test_native.py

.PHONY: docs-stage docs-diff docs-publish
export CANDIDATE
# docs-stage создаёт кандидата и печатает путь и SHA-256.
# docs-diff CANDIDATE=/точный/путь сравнивает без записи.
# docs-publish CANDIDATE=/точный/путь публикует только после проверки.
# Правила и список публичных файлов: docs/publishing.md.
docs-stage docs-diff docs-publish:
	$(PYTHON) tools/docs_publish.py $@
