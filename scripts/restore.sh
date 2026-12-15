#!/usr/bin/env bash
# restore.sh — восстановление из зашифрованной копии (scripts/backup.sh).
#
#   scripts/restore.sh FILE [--with-env] [--yes]
#
# Порядок: проверка копии (--verify) → страховочная копия текущего состояния (приложение не работает или БД повреждена — файлы
# данных сохраняются как есть, зашифрованным архивом) → остановка app/scheduler/nginx своего проекта →
# замена БД и сертификатов → запуск → verify. Конфигурация (.env) по умолчанию остаётся текущей; если мастер-ключ в копии
# другой (сохранённые секреты иначе не расшифровать) — восстановление требует --with-env. Другие проекты не затрагиваются.
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
sanitize_project_env; load_env "$ENV_FILE"; validate_project_name

FILE="${1:?Укажите файл копии}"; shift || true
WITH_ENV=0; YES=0
for a in "$@"; do case "$a" in --with-env) WITH_ENV=1 ;; --yes) YES=1 ;; *) die "Неизвестный аргумент $a" ;; esac; done
KEY="${BACKUP_KEY_FILE:-$REPO_ROOT/.backup.key}"
DIR="${BACKUP_DIR:-$DATA_ROOT/backups}"

"$(dirname "$0")/backup.sh" --verify "$FILE" || die "Копия не прошла проверку — восстановление отменено"
tmp="$(mktemp -d "$DIR/.restore.XXXX")"; trap 'rm -rf "$tmp"' EXIT
gpg --batch --quiet --decrypt --passphrase-file "$KEY" "$FILE" | tar -xf - -C "$tmp"

cur_key="$(grep -E '^APP_MASTER_KEY=' "$ENV_FILE" | cut -d= -f2-)"
bak_key="$(grep -E '^APP_MASTER_KEY=' "$tmp/env" | cut -d= -f2-)"
if [ "$cur_key" != "$bak_key" ] && [ "$WITH_ENV" != 1 ]; then
  die "Мастер-ключ в копии отличается от текущего: без него ключи провайдеров и пароли не расшифровать. Повторите с --with-env (конфигурация будет восстановлена из копии; текущая сохранится рядом)."
fi
if [ "$YES" != 1 ] && [ -r /dev/tty ]; then
  read -r -p "Заменить данные экземпляра «$COMPOSE_PROJECT_NAME» содержимым копии? [y/N]: " ans </dev/tty; [ "${ans:-n}" = y ] || die "Отменено"
fi

info "Страховочная копия текущего состояния"
if safety="$("$(dirname "$0")/backup.sh" --keep 1000 | tail -1)" && [ -n "$safety" ]; then
  undo="scripts/restore.sh $safety --yes"
else
  warn "Обычная копия не создаётся (приложение не работает или БД повреждена) — сохраняются файлы данных как есть"
  safety=""
fi

# что бы ни случилось дальше, службы снова запускаются
started=0
trap 'rm -rf "$tmp"; [ "$started" = 1 ] || { warn "Восстановление прервано — службы запускаются с тем, что есть"; dc up -d >/dev/null 2>&1 || true; }' EXIT
dc stop nginx scheduler app >/dev/null
if [ -z "$safety" ]; then
  safety="$DIR/$COMPOSE_PROJECT_NAME-raw-$(date -u +%Y%m%d-%H%M%S).tar.gpg"
  ( umask 077
    docker run --rm -v "$DATA_ROOT/app:/src:ro" "${HELPER_IMAGE:-alpine:3.21}" tar -cf - -C /src . \
      | gpg --batch --quiet --symmetric --cipher-algo AES256 --passphrase-file "$KEY" -o "$safety" ) || { rm -f "$safety"; die "Не удалось сохранить текущие файлы — восстановление отменено"; }
  undo="расшифруйте $safety (gpg --decrypt --passphrase-file $KEY) в $DATA_ROOT/app"
fi
ok "Страховочная копия: $safety"

# Файлы подставляются одноразовым контейнером с правами пользователя приложения (uid 33).
docker run --rm -v "$tmp:/src:ro" -v "$DATA_ROOT/app:/dst" "${HELPER_IMAGE:-alpine:3.21}" sh -c '
  set -e; mkdir -p /dst/data /dst/certs
  cp /src/app.sqlite /dst/data/app.sqlite.restore
  rm -f /dst/data/app.sqlite-wal /dst/data/app.sqlite-shm
  mv /dst/data/app.sqlite.restore /dst/data/app.sqlite
  if [ -d /src/certs ]; then rm -rf /dst/certs/*; cp -a /src/certs/. /dst/certs/; fi
  chown -R 33:33 /dst' || die "Файлы из копии не записаны (место на диске?). Прежнее состояние: $undo"
if [ "$WITH_ENV" = 1 ]; then
  cp -p "$ENV_FILE" "$ENV_FILE.before-restore-$(date -u +%Y%m%d%H%M%S)"
  cat "$tmp/env" > "$ENV_FILE"; chmod 600 "$ENV_FILE"
  # размещение остаётся от этого сервера (данные уже лежат в его DATA_ROOT), секреты и настройки — из копии
  for k in COMPOSE_PROJECT_NAME DATA_ROOT APP_BIND APP_PORT APP_PUBLIC_URL INSTALL_PROFILE IMAGE_TAG; do set_value "$k" "${!k:-}"; done
  # переменные прежнего .env уже в окружении и перебили бы файл в Compose — перечитываем
  unset $(grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" | tr -d =); sanitize_project_env; load_env "$ENV_FILE"; validate_project_name
  info "Конфигурация восстановлена из копии (прежняя сохранена рядом; каталог данных, имя проекта и порт — этого сервера)"
fi
dc up -d >/dev/null; started=1
wait_healthy 300 || die "После восстановления службы не стали healthy. Вернуть прежнее состояние: $undo"
"$(dirname "$0")/ctl.sh" verify || die "Проверка после восстановления не пройдена. Прежнее состояние: $undo"
ok "Восстановление завершено из $(basename "$FILE")"
