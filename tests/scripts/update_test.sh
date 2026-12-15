#!/usr/bin/env bash
# Тесты обновления по git без Docker: bash tests/scripts/update_test.sh
# Временный bare-репозиторий «origin» и его клоны (ветка, релизный тег, мелкий клон) — в каталоге mktemp (TMPDIR), удаляется в конце.
# Проверяется: check-updates.sh (нет обновлений / есть — для ветки и для релизных тегов), автопочинка (зависший index.lock,
# локальная правка сохраняется патчем и обновление продолжается, мелкий клон догружается), update.sh --dry-run не меняет HEAD.
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
PASS=0; FAIL=0
t() { local d="$1"; shift; if "$@" >"$T/last.log" 2>&1; then PASS=$((PASS + 1)); else FAIL=$((FAIL + 1)); echo "FAIL: $d"; sed 's/^/    /' "$T/last.log"; fi; }
g() { git -C "$@"; }

# origin: копия скриптов проекта + .env.example + VERSION; v1.0.0
W="$T/work"; O="$T/origin.git"; mkdir -p "$W" "$T/data"
cp -r "$SRC/scripts" "$SRC/.env.example" "$W/"; echo 1.0.0 > "$W/VERSION"
g "$W" init -q -b main && g "$W" add -A && g "$W" commit -qm "release 1.0.0" && g "$W" tag v1.0.0
git clone -q --bare "$W" "$O" && g "$W" remote add origin "$O" && g "$W" fetch -q origin
git clone -q "$O" "$T/branch"; git clone -q --branch v1.0.0 "$O" "$T/release" 2>/dev/null; git clone -q --depth 1 "file://$O" "$T/shallow"
sed "s|^COMPOSE_PROJECT_NAME=.*|COMPOSE_PROJECT_NAME=llmptest|; s|^ASR_ENABLED=.*|ASR_ENABLED=0|; s|^DATA_ROOT=.*|DATA_ROOT=$T/data|" "$SRC/.env.example" > "$T/env"; export ENV_FILE="$T/env"
check() { bash "$1/scripts/check-updates.sh"; }
rc_is() { local want="$1"; shift; "$@"; [ $? -eq "$want" ]; }

t "ветка: обновлений нет → код 0" rc_is 0 check "$T/branch"
t "релиз: обновлений нет → код 0" rc_is 0 check "$T/release"

# новая версия: v1.1.0 с новым ключом .env, затем коммит только в ветке
echo 1.1.0 > "$W/VERSION"; printf 'NEW_TEST_KEY=1\n' >> "$W/.env.example"
g "$W" commit -qam "release 1.1.0" && g "$W" tag v1.1.0
echo x > "$W/extra.txt"; g "$W" add extra.txt && g "$W" commit -qm "branch only commit"
g "$W" push -q origin main --tags

avail() { check "$1" > "$T/out.txt"; [ $? -eq 10 ] || return 1; shift; local p; for p in "$@"; do case "$p" in !*) ! grep -q "${p#!}" "$T/out.txt" || return 1 ;; *) grep -q "$p" "$T/out.txt" || return 1 ;; esac; done; }
t "ветка: доступно обновление → код 10, виден новый коммит и новый ключ .env" avail "$T/branch" "branch only commit" NEW_TEST_KEY
t "релиз: доступно обновление до v1.1.0 (не до коммита ветки)" avail "$T/release" v1.1.0 NEW_TEST_KEY "!branch only commit" "!BACKUP_KEEP"

touch "$T/branch/.git/index.lock"; touch -d '-5 min' "$T/branch/.git/index.lock"
t "автопочинка: зависший .git/index.lock снят" bash -c "bash '$T/branch/scripts/check-updates.sh' >/dev/null; [ ! -e '$T/branch/.git/index.lock' ]"

t "автопочинка: мелкий клон догружен, обновление видно" bash -c "bash '$T/shallow/scripts/check-updates.sh'; [ \$? -eq 10 ] && [ \"\$(git -C '$T/shallow' rev-parse --is-shallow-repository)\" = false ]"

# помощник обслуживания: код 10 проверки («есть обновление») — успех, а не причина завершиться (set -e + конвейер);
# вывод идёт построчно в live-output.txt, после действия помощник жив
helper_survives_exit_10() {
  local H="$T/helper" X="$T/data/updater" pid i
  mkdir -p "$H" "$X/inbox"; cp -r "$SRC/scripts" "$H/"
  printf '#!/bin/sh\necho "Доступно: 9.9.9"\nexit 10\n' > "$H/scripts/check-updates.sh"
  printf '#!/bin/sh\nexit 1\n' > "$H/scripts/ctl.sh"
  printf 'action=check\nid=0123456789abcdef\n' > "$X/inbox/request.txt"
  bash "$H/scripts/updater.sh" run > "$T/helper.log" 2>&1 & pid=$!
  for i in $(seq 1 40); do grep -q '"state":"done"' "$X/status.json" 2>/dev/null && break; sleep 0.25; done
  local ok=1
  grep -q '"state":"done"' "$X/status.json" && grep -q "Доступно: 9.9.9" "$X/live-output.txt" && kill -0 "$pid" 2>/dev/null && ok=0
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
  return $ok
}
t "помощник: код 10 проверки не завершает его, итог «готово», вывод в live-output.txt" helper_survives_exit_10

# автообновление: помощник целиком, настоящие check-updates.sh и git; update.sh — заглушка (записывает аргументы, переходит на цель)
A="$T/auto"; AX="$A/data/updater"
auto_setup() { # ВЕТКА|ТЕГ КЛЮЧ_ENV — свежая установка v1.0.0; в origin уже v1.1.0 и коммит ветки поверх него
  rm -rf "$A"; mkdir -p "$AX/inbox"; git clone -q "$O" "$A/c" && g "$A/c" checkout -q -B main v1.0.0 || return 1
  cp "$SRC"/scripts/updater.sh "$A/c/scripts/"
  printf '#!/bin/sh\necho "$@" >> %s/calls\n[ ! -e %s/broken ] || exit 1\ngit -C %s/c merge -q --ff-only "$3"\n' "$A" "$A" "$A" > "$A/c/scripts/update.sh"
  printf '#!/bin/sh\nexit 1\n' > "$A/c/scripts/ctl.sh"
  g "$A/c" update-index --assume-unchanged scripts/update.sh scripts/ctl.sh scripts/updater.sh
  grep -v '^AUTO_UPDATE_TIME=' "$T/env" | sed "s|^DATA_ROOT=.*|DATA_ROOT=$A/data|" > "$A/env"; [ -z "${1:-}" ] || echo "AUTO_UPDATE_TIME=$1" >> "$A/env"
  echo '{"ts":1,"message":""}' > "$AX/auto-update.json"
}
auto_run() { # ОЖИДАЕМОЕ_СООБЩЕНИЕ — запустить помощника, дождаться итога, остановить
  local pid i rc=1
  ENV_FILE="$A/env" bash "$A/c/scripts/updater.sh" run > "$A/log" 2>&1 & pid=$!
  for i in $(seq 1 "${AUTO_WAIT:-60}"); do grep -q "$1" "$AX/auto-update.json" && { rc=0; break; }; sleep 0.25; done
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
  [ $rc -eq 0 ] || { cat "$A/log" "$AX/auto-update.json" "$AX/live-output.txt"; return 1; }
}
ago() { date -d "-$1 min" +%H:%M; }
auto_installs_release() { auto_setup "$(ago 5)" && auto_run "установлена v1.1.0" && [ "$(cat "$A/calls")" = "--yes --ref v1.1.0" ] && [ "$(cat "$A/c/VERSION")" = 1.1.0 ] && auto_run "установлена v1.1.0" && [ "$(wc -l < "$A/calls")" = 1 ]; }
auto_silent() { auto_setup "$1" && ! AUTO_WAIT=16 auto_run "v1.1.0\|новых версий\|прервана" && [ ! -e "$A/calls" ]; }
auto_skips_local_edit() { auto_setup "$(ago 5)" && echo edit >> "$A/c/VERSION" && auto_run "изменены файлы проекта" && [ ! -e "$A/calls" ]; }
auto_skips_bad() { auto_setup "$(ago 5)" && printf "$1\n" "$(git -C "$A/c" rev-parse --short=12 'v1.1.0^{commit}')" > "$AX/history.jsonl" && auto_run "уже был откат" && [ ! -e "$A/calls" ]; }
auto_reports_failure() { auto_setup "$(ago 5)" && touch "$A/broken" && auto_run "v1.1.0 не установилась"; }
auto_nothing_new() { auto_setup "$(ago 5)" && g "$A/c" merge -q --ff-only v1.1.0 && auto_run "новых версий нет" && [ ! -e "$A/calls" ]; }
auto_default_and_schedule() { # без ключа — 01:00; запрос из админки меняет .env, и ближайший уже прошедший срок не срабатывает; плохое время — отказ
  auto_setup "" || return 1; date +%s | sed 's/.*/{"ts":&,"message":""}/' > "$AX/auto-update.json"
  ! AUTO_WAIT=8 auto_run никогда && grep -q '"auto_update":"01:00"' "$AX/helper.json" || return 1
  printf 'action=schedule\ntime=%s\nid=0123456789abcdef\n' "$(ago 5)" > "$AX/inbox/request.txt"
  ! AUTO_WAIT=24 auto_run "v1.1.0" && grep -qx "AUTO_UPDATE_TIME=$(sed -n 's/.*"auto_update":"\([^"]*\)".*/\1/p' "$AX/helper.json")" "$A/env" && [ ! -e "$A/calls" ] || return 1
  printf 'action=schedule\ntime=1:00;id\nid=0123456789abcdef\n' > "$AX/inbox/request.txt"
  ! AUTO_WAIT=8 auto_run никогда && grep -q 'неверный формат' "$AX/status.json" && ! grep -q ';id' "$A/env"
}
t "автообновление: в срок ставится релиз (не коммит ветки) и один раз за ночь" auto_installs_release
t "автообновление: выключено (off) — ничего не делает" auto_silent off
t "автообновление: срок прошёл больше часа назад — ждёт следующей ночи" auto_silent "$(ago 90)"
t "автообновление: локальные правки на сервере — пропуск с причиной" auto_skips_local_edit
t "автообновление: версия не прошла проверку — повторно не ставится" auto_skips_bad '{"at":"x","action":"update","result":"failed","from":"aaaaaaaaaaaa","to":"%s","detail":"verify"}'
t "автообновление: администратор откатился — версия не возвращается" auto_skips_bad '{"at":"x","action":"rollback","result":"ok","to":"aaaaaaaaaaaa","from":"%s"}'
t "автообновление: сбой установки виден" auto_reports_failure
t "автообновление: новых релизов нет" auto_nothing_new
t "автообновление: по умолчанию 01:00, расписание из админки, неверное время отклонено" auto_default_and_schedule

echo "local edit" >> "$T/branch/VERSION"
save_and_continue() {
  # shellcheck source=/dev/null
  source "$T/branch/scripts/lib/common.sh"; source "$T/branch/scripts/lib/autorepair.sh"; DATA_ROOT="$T/data"
  local d; d="$(upd_save_local_changes)" || return 1
  [ -s "$d/changes.patch" ] && grep -q "local edit" "$d/changes.patch" && [ -s "$d/files.tar.gz" ] || return 1
  [ -z "$(git -C "$T/branch" status --porcelain --untracked-files=no)" ] && git -C "$T/branch" stash list | grep -q llmp-update || return 1
  git -C "$T/branch" merge -q --ff-only origin/main
}
t "автопочинка: локальная правка сохранена (патч, архив, stash), затем перемотка вперёд проходит" save_and_continue

echo "local edit" >> "$T/release/VERSION"; before="$(g "$T/release" rev-parse HEAD)"
t "update.sh --dry-run: печатает план, код 0, HEAD и правки не тронуты" bash -c "set -o pipefail; bash '$T/release/scripts/update.sh' --dry-run | tee '$T/dry.txt' && grep -q 'dry-run' '$T/dry.txt' && grep -q 'v1.1.0' '$T/dry.txt' \
  && [ \"\$(git -C '$T/release' rev-parse HEAD)\" = '$before' ] && grep -q 'local edit' '$T/release/VERSION' && [ ! -e '$T/data/updater/update.state' ]"

# Полный прогон update.sh --yes без Docker: docker — заглушка в PATH, ctl.sh и backup.sh в «origin» — заглушки. Новая версия сдвигает
# update.sh на диске (300 строк в начале): старый процесс не должен прочитать новый файл посреди работы. Канал — релизные теги.
F="$T/full"; mkdir -p "$F/bin" "$F/data"
printf '#!/bin/sh\n[ "$1" = info ] && echo /\nexit 0\n' > "$F/bin/docker"; chmod +x "$F/bin/docker"
cp -r "$W" "$F/w"; g "$F/w" remote remove origin; g "$F/w" checkout -q v1.1.0 -B rel
printf '#!/bin/sh\necho ok\n' > "$F/w/scripts/ctl.sh"; printf '#!/bin/sh\necho %s/fake.bak.gpg\n' "$F" > "$F/w/scripts/backup.sh"
g "$F/w" commit -qam "stubs" && g "$F/w" tag v1.2.0 && git clone -q --bare "$F/w" "$F/o.git" && git clone -q --branch v1.2.0 "$F/o.git" "$F/c" 2>/dev/null
{ printf '#!/usr/bin/env bash\n'; for _ in $(seq 300); do echo "# сдвиг"; done; tail -n +2 "$F/w/scripts/update.sh"; } > "$F/u" && mv "$F/u" "$F/w/scripts/update.sh"
echo 1.3.0 > "$F/w/VERSION"; printf 'FULL_KEY=7\n' >> "$F/w/.env.example"; g "$F/w" commit -qam "release 1.3.0" && g "$F/w" tag v1.3.0 && g "$F/w" push -q "$F/o.git" v1.3.0
sed "s|^COMPOSE_PROJECT_NAME=.*|COMPOSE_PROJECT_NAME=llmptest|; s|^ASR_ENABLED=.*|ASR_ENABLED=0|; s|^DATA_ROOT=.*|DATA_ROOT=$F/data|" "$SRC/.env.example" > "$F/env"
echo "local edit" >> "$F/c/VERSION"
full_run() {
  PATH="$F/bin:$PATH" ENV_FILE="$F/env" bash "$F/c/scripts/update.sh" --yes || return 1
  [ "$(git -C "$F/c" rev-parse HEAD)" = "$(git -C "$F/c" rev-parse 'v1.3.0^{commit}')" ] && [ "$(cat "$F/c/VERSION")" = 1.3.0 ] || return 1
  grep -qx FULL_KEY=7 "$F/env" && grep -q '"result":"ok"' "$F/data/updater/history.jsonl" && [ ! -e "$F/data/updater/update.state" ] || return 1
  grep -q "local edit" "$F"/data/backups/local-changes-*/changes.patch
}
t "update.sh --yes: релиз v1.2.0 → v1.3.0 (checkout --detach), правка сохранена, новый ключ .env дописан, файл скрипта заменён на ходу" full_run

echo "update_test: пройдено $PASS, ошибок $FAIL"
[ "$FAIL" -eq 0 ]
