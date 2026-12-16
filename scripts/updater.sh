#!/usr/bin/env bash
# updater.sh — помощник обслуживания на хосте для действий из веб-админки.
#
#   sudo scripts/updater.sh install     установить службу systemd llmprov-updater-<проект>
#   sudo scripts/updater.sh uninstall
#   scripts/updater.sh run              цикл службы (вызывает systemd)
#
# Служба работает от имени владельца репозитория (группа docker), не root. Контейнер app пишет $DATA_ROOT/updater/inbox/request.txt,
# остальной $DATA_ROOT/updater у него только на чтение; Docker-сокета у контейнера нет. Помощник:
#  - принимает только обычный файл (не symlink) до 1024 байт, строки key=value, неизвестный ключ — отказ;
#  - action из белого списка: check | update | backup | backup_verify | verify | diag | schedule; значения сверяются с шаблонами;
#  - атомарно забирает запрос (rename), выполняет те же CLI-скрипты в стерильном окружении (env -i), пишет status.json и history.jsonl;
#  - schedule меняет время автообновления (AUTO_UPDATE_TIME в .env); в это время помощник сам ставит новый релиз (auto_update ниже);
#  - раз в минуту пишет host-status.json (состояние контейнеров, ресурсы) для раздела «Обслуживание»;
#  - при старте помечает прерванную операцию как failed/interrupted. Произвольных команд нет.
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
# shellcheck source=lib/autorepair.sh
source "$(dirname "$0")/lib/autorepair.sh"
sanitize_project_env; load_env "$ENV_FILE"; validate_project_name
X="$DATA_ROOT/updater"; UNIT="llmprov-updater-${COMPOSE_PROJECT_NAME}"
STOP_EARLY=0; trap 'STOP_EARLY=1' INT TERM

# Сообщение — вывод чужих команд: без управляющих символов и «\», обрезка не посреди русской буквы — иначе status.json не читается.
json_status() { printf '{"state":"%s","action":"%s","at":"%s","message":"%s"}\n' "$1" "$2" "$(date -u +%FT%TZ)" "$(printf '%s' "$3" | LC_ALL=C tr '"\\\000-\037' "'/ " | head -c 300 | iconv -c -f UTF-8 -t UTF-8 2>/dev/null)" > "$X/status.json.tmp" && mv -f "$X/status.json.tmp" "$X/status.json"; chmod 644 "$X/status.json"; }

parse_request() { # → ACTION, FILE_ARG, TIME_ARG; отказ при любом отклонении
  local f="$1" line k v
  [ -f "$f" ] && [ ! -L "$f" ] || return 1
  [ "$(stat -c %s "$f")" -le 1024 ] || return 1
  ACTION=""; FILE_ARG=""; TIME_ARG=""; REF_ARG=""
  while IFS= read -r line || [ -n "$line" ]; do
    [ -z "$line" ] && continue
    [[ "$line" =~ ^([a-z_]+)=(.*)$ ]] || return 1
    k="${BASH_REMATCH[1]}"; v="${BASH_REMATCH[2]}"
    case "$k" in
      action) [[ "$v" =~ ^(check|update|backup|backup_verify|verify|diag|schedule)$ ]] || return 1; ACTION="$v" ;;
      file) [[ "$v" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.bak\.gpg$ ]] || return 1; FILE_ARG="$v" ;;
      time) [[ "$v" =~ ^(off|([01][0-9]|2[0-3]):[0-5][0-9])$ ]] || return 1; TIME_ARG="$v" ;;
      id) [[ "$v" =~ ^[a-f0-9]{8,64}$ ]] || return 1 ;;
      *) return 1 ;;
    esac
  done < "$f"
  [ -n "$ACTION" ]
}

run_action() {
  local sc="$REPO_ROOT/scripts" out rc=0
  local -a cmd
  case "$ACTION" in
    check) cmd=("$sc/check-updates.sh") ;;
    update) cmd=("$sc/update.sh" --yes ${REF_ARG:+--ref "$REF_ARG"}) ;;
    backup) cmd=("$sc/backup.sh") ;;
    backup_verify) [ -n "$FILE_ARG" ] || { json_status failed "$ACTION" "не указан файл"; return; }; cmd=("$sc/backup.sh" --restore-test "${BACKUP_DIR:-$DATA_ROOT/backups}/$FILE_ARG") ;;
    verify) cmd=("$sc/ctl.sh" verify) ;;
    diag) cmd=("$sc/ctl.sh" diag) ;;
    schedule)
      if [ -n "$TIME_ARG" ] && set_value AUTO_UPDATE_TIME "$TIME_ARG"; then auto_note ""; heartbeat; json_status done "$ACTION" "автообновление: $TIME_ARG"
      else json_status failed "$ACTION" "время автообновления не сохранено в $ENV_FILE (права?)"; fi
      return ;;
  esac
  json_status running "$ACTION" "выполняется"
  # ход работы — построчно в live-output.txt (раздел «Обновление» показывает его, пока идёт действие); секреты скрыты
  : > "$X/live-output.txt"; chmod 644 "$X/live-output.txt"
  # HOME — домашний каталог пользователя службы (root → /root); не каталог обмена: он доступен на запись всем
  # без set -e вокруг конвейера: код 10 («есть обновление») и сбои действий не должны завершать самого помощника
  set +e
  env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME="$(getent passwd "$(id -u)" | cut -d: -f6)" ENV_FILE="$ENV_FILE" ${COMPOSE_EXTRA_FILE:+COMPOSE_EXTRA_FILE="$COMPOSE_EXTRA_FILE"} "${cmd[@]}" 2>&1 \
    | mask_stream >> "$X/live-output.txt"
  rc=${PIPESTATUS[0]}
  set -e
  [ "$ACTION" = check ] && [ "$rc" -eq 10 ] && rc=0   # check-updates.sh: 10 — «доступно обновление», это успешная проверка
  cp -f "$X/live-output.txt" "$X/last-output.txt"; chmod 644 "$X/last-output.txt"
  out="$(cat "$X/live-output.txt")"
  json_status "$([ $rc -eq 0 ] && echo done || echo failed)" "$ACTION" "$(printf '%s' "$out" | tail -3 | tr '\n' ' ')"
  printf '{"at":"%s","action":"%s","result":"%s"}\n' "$(date -u +%FT%TZ)" "$ACTION" "$([ $rc -eq 0 ] && echo ok || echo failed)" >> "$X/history.jsonl"
}

# --- автообновление: AUTO_UPDATE_TIME=ЧЧ:ММ по времени сервера; off или любое другое значение — выключено; ключа нет — 01:00
auto_time() { # из .env каждый раз: правка файла вручную действует без перезапуска службы
  local v; v="$(grep -E '^AUTO_UPDATE_TIME=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '[:space:]"'"'")" || true
  grep -qE '^AUTO_UPDATE_TIME=' "$ENV_FILE" || v=01:00
  if [[ "$v" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then echo "$v"; else echo off; fi
}

heartbeat() { printf '{"at":"%s","pid":%d,"auto_update":"%s","tz":"UTC%s"}\n' "$(date -u +%FT%TZ)" $$ "$(auto_time)" "$(date +%:z)" > "$X/helper.json"; }

# Итог последнего запуска для страницы; ts — с какого момента ждать следующего срока (переживает перезапуск помощника).
auto_note() { printf '{"ts":%d,"message":"%s"}\n' "$(date +%s)" "$1" > "$X/auto-update.json.tmp" && mv -f "$X/auto-update.json.tmp" "$X/auto-update.json"; chmod 644 "$X/auto-update.json"; }

auto_due() { # срок наступил не больше часа назад и ещё не отработан: сервер, включённый днём, днём не обновляется
  local t now at last
  t="$(auto_time)"; [ "$t" != off ] || return 1
  now="$(date +%s)"; at="$(date -d "today $t" +%s 2>/dev/null)" || return 1
  [ "$at" -le "$now" ] || at="$(date -d "yesterday $t" +%s 2>/dev/null)" || return 1
  last="$(grep -oE '"ts":[0-9]+' "$X/auto-update.json" 2>/dev/null | cut -d: -f2)" || true
  [ -n "$last" ] || { auto_note ""; return 1; }   # первый запуск — ждём следующего срока
  [ "$at" -gt "$last" ] && [ $((now - at)) -lt 3600 ]
}

auto_update() { # без человека — только выпущенный релиз (тег vX.Y.Z), в том числе на установке с ветки main
  local tag bad
  ACTION=check; FILE_ARG=""; TIME_ARG=""; REF_ARG=""
  auto_note "проверка прервана"
  run_action
  grep -q '"state":"done"' "$X/status.json" || { auto_note "не удалось проверить обновления — нет связи с GitHub?"; return; }
  upd_git_env; tag="$(upd_release_tag)" || true
  if [ -z "$tag" ] || git -C "$REPO_ROOT" merge-base --is-ancestor "$tag" HEAD; then auto_note "новых версий нет"; return; fi
  if ! git -C "$REPO_ROOT" merge-base --is-ancestor HEAD "$tag" || [ -n "$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no)" ]; then
    auto_note "$tag не установлена: на сервере изменены файлы проекта — обновите вручную, правки сохранятся"; return; fi
  # версия, не прошедшая проверку, или та, с которой администратор откатился, каждую ночь заново не ставится
  for bad in $(sed -nE 's/.*"action":"update","result":"failed","from":"[^"]*","to":"([0-9a-f]+)","detail":"verify".*/\1/p; s/.*"action":"rollback".*"from":"([0-9a-f]+)".*/\1/p' "$X/history.jsonl" 2>/dev/null); do
    if git -C "$REPO_ROOT" merge-base --is-ancestor "$tag" "$bad" 2>/dev/null; then auto_note "$tag пропущена: с неё уже был откат — установить можно вручную"; return; fi
  done
  ACTION=update; REF_ARG="$tag"
  auto_note "установка $tag прервана"
  run_action
  if grep -q '"state":"done"' "$X/status.json"; then auto_note "установлена $tag"; else auto_note "$tag не установилась — причина в журнале ниже"; fi
}

case "${1:-}" in
  install)
    [ "$(id -u)" -eq 0 ] || die "Нужен root"
    cat > "/etc/systemd/system/$UNIT.service" <<UNIT
[Unit]
Description=LLM provider maintenance helper ($COMPOSE_PROJECT_NAME)
After=docker.service
Requires=docker.service

[Service]
# от имени владельца репозитория (группа docker): git и файлы кода остаются его, root не нужен
User=$(stat -c %U "$REPO_ROOT")
Environment=ENV_FILE=$ENV_FILE
ExecStart=$REPO_ROOT/scripts/updater.sh run
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload && systemctl enable "$UNIT" && systemctl restart "$UNIT" && ok "Служба $UNIT установлена" ;;
  uninstall) systemctl disable --now "$UNIT" 2>/dev/null || true; rm -f "/etc/systemd/system/$UNIT.service"; systemctl daemon-reload; ok "Служба $UNIT удалена" ;;
  run)
    [ -d "$X/inbox" ] && [ ! -L "$X/inbox" ] || die "Нет каталога $X/inbox — выполните scripts/ctl.sh repair"
    [ "$(stat -c %u "$X")" = "$(id -u)" ] || die "Каталог $X должен принадлежать пользователю помощника ($(id -un)) — scripts/ctl.sh repair"
    if grep -q '"state":"running"' "$X/status.json" 2>/dev/null; then json_status failed interrupted "операция прервана перезапуском помощника — проверьте scripts/ctl.sh verify; прерванное обновление: scripts/update.sh --recover"; fi
    # веса речи отсутствуют (например, источник раньше не работал) — дозагрузка в фоне и перезапуск ASR; при обновлении помощник стартует новым кодом
    if [ "${ASR_ENABLED:-1}" = 1 ] && [ ! -f "$DATA_ROOT/models/gigaam/${ASR_MODEL_NAME:-v3_e2e_rnnt}.ckpt" ]; then
      ( "$REPO_ROOT/scripts/models.sh" --restart > "$X/models-output.txt" 2>&1 ; chmod 644 "$X/models-output.txt" ) &
    fi
    last=0; code="$(cat "$REPO_ROOT"/scripts/{updater.sh,lib/*.sh} | cksum)"
    while [ "$STOP_EARLY" = 0 ]; do
      heartbeat
      if [ $(( $(date +%s) - last )) -ge 60 ]; then "$REPO_ROOT/scripts/ctl.sh" status --json > "$X/host-status.json.tmp" 2>/dev/null && mv -f "$X/host-status.json.tmp" "$X/host-status.json" && chmod 644 "$X/host-status.json"; last=$(date +%s); fi
      if [ -e "$X/inbox/request.txt" ]; then
        rm -f "$X/request.processing"; mv -f "$X/inbox/request.txt" "$X/request.processing" 2>/dev/null || { json_status failed rejected "помощник не может забрать запрос из $X/inbox (права): sudo scripts/ctl.sh repair"; sleep 20; continue; }
        if parse_request "$X/request.processing"; then run_action; else json_status failed rejected "запрос отклонён: неверный формат"; fi
        rm -f "$X/request.processing"
        # после обновления — перезапуск самого помощника уже из нового кода (иначе он работал бы старой версией до перезагрузки)
        [ "$ACTION" = update ] && exec "$REPO_ROOT/scripts/updater.sh" run
      elif auto_due; then
        auto_update
      fi
      # код помощника сменился (автообновление, update.sh или rollback.sh из терминала) — продолжить уже новым
      [ "$(cat "$REPO_ROOT"/scripts/{updater.sh,lib/*.sh} | cksum)" = "$code" ] || exec "$REPO_ROOT/scripts/updater.sh" run
      sleep 3
    done ;;
  *) sed -n '2,15p' "$0"; exit 2 ;;
esac
