# Dev → GitHub → production

## 1. Целевая схема

Проект использует два окружения и две постоянные Git-ветки:

- `dev.geoguessr.spb.ru` — DEV-сервер для разработки и проверки изменений;
- `geoguessr.spb.ru` — PROD-сервер;
- `dev` — текущее состояние разработки;
- `main` — версия, допущенная к production.

Поток изменений:

```text
feature/*, fix/*, infra/*
          │
          ▼
     local dev
          │
   проверка на DEV
          │
          ▼
     origin/dev
          │
     PR dev → main
          │
       GitHub CI
          │
          ▼
     origin/main
          │
          │ PROD сам периодически проверяет main
          ▼
        PROD
```

GitHub Actions отвечает только за CI. Deployment выполняется с PROD по pull-модели:
PROD сам читает публичный `origin/main` по HTTPS и устанавливает новую версию.

Доступа с DEV-сервера или GitHub Actions к PROD нет и для этой схемы он не требуется.

---

## 2. Окружения

### DEV

Адрес:

```text
https://dev.geoguessr.spb.ru
```

DEV закрыт HTTP Basic Auth. Для установки на домашний экран без авторизации
разрешены только GET и HEAD манифеста DEV и иконок приложения. Точный список
путей задан в [конфигурации Apache для DEV](apache/geoguessr-dev.conf).
После её обновления проверьте, что без пароля `/static/manifest-dev.json`,
`/favicon.ico`, `/apple-touch-icon.png` и иконки из манифеста возвращают 200,
а `/`, `/admin`, `/api/districts/map` и `/static/js/main.js` возвращают 401.

Пользователь:

```text
dev
```

Пароль хранится в локальном `.env` (`DEV_HTTP_PASSWORD`). При smoke-check
передавайте его клиенту HTTP программно; не печатайте в терминал, логи или
отчёт агента.

На DEV разрешены:

- редактирование кода;
- Git-коммиты и push;
- работа с временными ветками;
- установка dev-зависимостей;
- миграции DEV-базы;
- перезапуск `geoguessr.service`;
- запуск тестов;
- ручная и автоматизированная проверка `dev.geoguessr.spb.ru`.

### PROD

PROD всегда должен работать из `main`.

На PROD не ведётся разработка и не должно быть локальных изменений tracked-файлов.

Автоматический deployment обновляет только приложение:

1. читает `origin/main`;
2. делает бэкап SQLite;
3. обновляет Python-зависимости;
4. обновляет рабочую копию;
5. применяет Alembic-миграции;
6. перезапускает `geoguessr.service`;
7. выполняет healthcheck через `/healthz`.

Apache, systemd unit-файлы, deploy-скрипт, `.env`, firewall, SSH, пакеты ОС и другие настройки
PROD автоматически из Git не применяются. Такие изменения администратор выполняет вручную.

---

## 3. Что не хранится и не синхронизируется через Git

Между DEV и PROD не синхронизируются:

- `.env`;
- SQLite-база;
- `venv`;
- секреты;
- другие локальные файлы, исключённые через `.gitignore`.

Каждое окружение имеет собственную конфигурацию и собственную БД.

---

## 4. Git-модель

Постоянные ветки:

```text
dev   — разработка и DEV
main  — production
```

`main` является единственным источником версии для PROD.

Для отдельных задач при необходимости используются временные ветки:

```text
feature/*
fix/*
infra/*
```

Обычно они создаются от `dev` и после завершения вливаются обратно в `dev`.

Для небольших изменений при работе одного разработчика допустимо коммитить непосредственно в `dev`.

### Merge dev → main

Релиз выполняется Pull Request'ом:

```text
dev → main
```

Для этого PR предпочтителен обычный **merge commit**, а не squash/rebase merge.

После merge `origin/main` становится потомком `dev`, поэтому DEV можно синхронизировать простым fast-forward:

```bash
git switch dev
git fetch origin
git merge --ff-only origin/main
git push origin dev
```

После этого `dev` снова содержит production-состояние и готов к следующему циклу разработки.

---

## 5. Завершённый переход на dev/main

Первоначальный переход из `infra/dev-and-deploy` завершён merge-коммитом
`0d142ae` (PR #1). Повторно создавать `dev` от `main` и вливать ту временную
ветку не нужно. Для новых задач применяется раздел 6; для настройки нового
production-сервера — раздел 17.

---

## 6. Обычная работа после перехода

Перед любой новой задачей сначала синхронизировать обе remote-ссылки и
разрешить только fast-forward. Рабочее дерево перед этим должно быть чистым:

```bash
cd /root/geoguessr-spb
git switch dev
git status --short
git fetch origin
git pull --ff-only origin dev
git merge --ff-only origin/main
```

Последняя команда будет no-op, если `main` уже содержится в `dev`. Если после
предыдущего PR в `main` появился merge-коммит, локальный `dev` fast-forward'ится
до него до начала новой работы. Если fast-forward невозможен, не начинать
редактирование и не делать rebase/force-push автоматически: сначала исследовать
расхождение веток.

Для небольшой задачи после preflight:

```bash
# разработка
venv/bin/pytest -q

# только если задача включает развёртывание на DEV:
AUTO_MIGRATE=false venv/bin/flask --app app.py db upgrade
systemctl restart geoguessr.service

git status
git diff
git add <нужные-файлы>
git commit -m "Описание изменения"
git push
```

После ручной проверки `https://dev.geoguessr.spb.ru` создать PR `dev → main`.

Для крупной или экспериментальной задачи:

```bash
git switch dev
git fetch origin
git pull --ff-only origin dev
git merge --ff-only origin/main
git switch -c feature/короткое-название

# разработка и commits

git switch dev
git merge --no-ff feature/короткое-название
```

После merge в `dev` выполнить обычные DEV-проверки и push `dev`.

---

## 7. CI

`.github/workflows/ci.yml` отвечает только за проверки кода.

Целевая схема запуска:

```yaml
on:
  push:
    branches:
      - dev
  pull_request:
    branches:
      - main
```

Основная обязательная проверка:

```text
tests
```

Она должна запускать существующий набор unit/E2E-тестов проекта.

Для workflow достаточно минимальных permissions, например:

```yaml
permissions:
  contents: read
```

В CI не должно быть production deployment logic или production credentials.

---

## 8. Защита `main`

Для `main` необходимо настроить GitHub ruleset/branch protection:

- изменения только через Pull Request;
- обязательный status check `tests`;
- merge запрещён при падающем CI;
- force-push запрещён;
- удаление ветки запрещено.

Желательно требовать актуальную ветку относительно `main` перед merge.

PROD считает любой commit, попавший в защищённый `main`, разрешённым к deployment.

---

## 9. Pull-based deployment на PROD

Deployment запускается локальным `systemd timer` на PROD:

```text
geoguessr-deploy.timer
        │
        ▼
geoguessr-deploy.service
        │
        ▼
/usr/local/sbin/geoguessr-deploy
        │
        ▼
origin/main
```

Timer впервые запускает проверку через минуту после boot, затем — примерно
через две минуты после завершения предыдущей проверки (с небольшим jitter).

Репозиторий публичный, поэтому PROD может читать его по HTTPS без GitHub credentials.

Целевой `origin` на PROD:

```text
https://github.com/kidavspb/geoguessr-spb.git
```

---

## 10. Алгоритм deploy-скрипта

Deploy должен быть консервативным: при неожиданном состоянии остановиться и записать ошибку,
а не пытаться автоматически исправлять неизвестное состояние.

Алгоритм:

```text
1. Взять lock через flock.
2. Проверить наличие repository, ветку main и ожидаемый публичный HTTPS origin.
3. Проверить отсутствие локальных изменений tracked-файлов.
4. Выполнить git fetch --prune origin main.
5. Получить SHA origin/main.
6. Прочитать SHA последнего успешного deployment и текущий HEAD.
7. Если origin/main совпадает с marker, потребовать также HEAD == marker и завершиться без изменений.
8. Проверить непрерывную fast-forward-цепочку marker → HEAD → origin/main.
9. Сделать бэкап SQLite (один на пару HEAD → origin/main; повторы попытки копий не плодят).
10. Установить requirements.txt из нового commit (до обновления checkout).
11. Обновить main через fast-forward.
12. Выполнить flask db upgrade.
13. Перезапустить geoguessr.service.
14. Выполнить healthcheck /healthz с несколькими попытками.
15. Только после успешного healthcheck записать новый deployed SHA.
```

Если шаг 11 или 12 завершился ошибкой, checkout возвращается к HEAD, который
исполняет работающий процесс (раздел 14).

### Lock

Одновременно должен выполняться только один deployment.

Например:

```text
/run/lock/geoguessr-deploy.lock
```

### Чистое рабочее дерево

Перед deployment tracked-файлы должны быть неизменёнными.

При грязном working tree deploy прекращается.

Deploy-скрипт не должен автоматически выполнять `git reset --hard` для исправления неизвестного состояния.
Единственное исключение — возврат к HEAD, проверенному в начале того же запуска, если шаг
между fast-forward и restart завершился ошибкой (раздел 14).

Нормальное обновление:

```bash
git fetch --prune origin main
git merge --ff-only origin/main
```

Если fast-forward невозможен, deploy завершается ошибкой и требует ручного вмешательства.

---

## 11. Marker последнего успешного deployment

Нельзя определять успешность только по текущему Git `HEAD`.

Например, Git мог уже обновиться, после чего `pip install`, migration, restart или healthcheck завершились ошибкой.
В этом случае `HEAD == origin/main`, но новая версия фактически не была успешно deployed.

Поэтому отдельно хранится SHA последнего успешного deployment:

```text
/var/lib/geoguessr-deploy/deployed-sha
```

Новая версия определяется сравнением:

```text
origin/main SHA != deployed-sha
```

Marker обновляется **только после успешного healthcheck**.

Если deployment завершился ошибкой, marker остаётся прежним и следующий запуск timer повторяет попытку.
При этом уже обновившийся `HEAD` допустим только между marker и свежим
`origin/main`: это позволяет безопасно повторить не завершившиеся шаги и не
маскирует ручной checkout, откат или переписанную историю.

---

## 12. Dependencies, migrations и restart

Dependencies ставятся из `requirements.txt` нового commit **до** fast-forward
(через `git show <origin_sha>:requirements.txt`): долгий `pip install` не растягивает
окно, в котором старый процесс отдаёт новые шаблоны и статику с диска.

На PROD не устанавливается `requirements-dev.txt`.

Миграции:

```bash
venv/bin/flask db upgrade
```

Скрипт запускает миграцию с `AUTO_MIGRATE=false` независимо от `.env`; на PROD
в `.env` тоже стоит `AUTO_MIGRATE=false`.

После успешных подготовительных шагов:

```bash
systemctl restart geoguessr.service
```

---

## 13. Healthcheck

После restart выполнить несколько попыток локального запроса:

```bash
curl --fail --silent --show-error http://127.0.0.1:8000/healthz
```

`/healthz` отвечает 200, только если БД доступна и ревизия `alembic_version`
совпадает с head миграций кода процесса; иначе 503. Главная страница `/`
без `?challenge=` и без игры в cookie не обращается к БД и не проверяет ревизию схемы.

Нужно учитывать короткое время запуска Gunicorn: между попытками должна быть небольшая задержка.

Только после успешного ответа deployment считается завершённым и обновляет `deployed-sha`.

---

## 14. Ошибка deployment и rollback

Автоматический rollback после restart не выполнять.

Причина — database migrations: после `flask db upgrade` старый код не обязательно совместим с новой схемой БД.

При ошибке:

- `deployed-sha` не обновляется;
- ошибка записывается в journal, а `OnFailure=` запускает `geoguessr-deploy-failed.service`
  (сообщение в Telegram, если настроен `/etc/geoguessr-deploy/notify.env`, не чаще раза в час);
- если ошибка случилась между fast-forward и restart (обычно — упавшая миграция),
  checkout возвращается к HEAD, который исполняет работающий процесс. Процесс новый
  код не загружал, поэтому совместимость с БД не меняется, а шаблоны и статика на
  диске снова соответствуют работающему Python;
- после restart откат кода не выполняется, откат БД не выполняется никогда.

Бэкапы: `/var/backups/geoguessr/<время>-<HEAD>-<origin>.db` (права 0600, хранятся
последние 30). Путь к рабочей БД скрипт берёт из `DATABASE_URL` в `.env`
(по умолчанию — `instance/geoguessr_spb.db`). Восстановление — вручную, при
остановленных timer и приложении:

```bash
systemctl stop geoguessr-deploy.timer geoguessr.service
cd /root/geoguessr-spb/instance
cp /var/backups/geoguessr/<файл>.db geoguessr_spb.db
rm -f geoguessr_spb.db-wal geoguessr_spb.db-shm
systemctl start geoguessr.service
```

Если код в checkout новее схемы восстановленной БД, перед запуском приложения
выполнить `AUTO_MIGRATE=false venv/bin/flask --app app.py db upgrade`.

Восстановление выполняет администратор вручную.

Предпочтительный способ исправления — исправить или revert'нуть проблемное изменение в Git,
прогнать его через `dev → PR → main`, после чего PROD установит исправленную версию обычным способом.

Если требуется ручное вмешательство на PROD, перед ним можно остановить timer:

```bash
systemctl stop geoguessr-deploy.timer
```

`flask db downgrade` автоматически не выполнять.

---

## 15. Логи deployment

Deployment пишет короткий понятный лог в journald.

Просмотр:

```bash
journalctl -u geoguessr-deploy.service
```

Последние записи:

```bash
journalctl -u geoguessr-deploy.service -n 100
```

Timer:

```bash
systemctl status geoguessr-deploy.timer
systemctl list-timers geoguessr-deploy.timer
```

В логе должны быть как минимум:

- текущий `deployed-sha`;
- найденный `origin/main` SHA;
- начало deployment;
- этап ошибки;
- успешное завершение.

Секреты и содержимое `.env` в лог не выводить.

---

## 16. Deployment-файлы в repository

В Git хранится эталонная конфигурация:

```text
deploy/
├── DEPLOYMENT.md
├── apache/
│   ├── geoguessr.conf
│   └── geoguessr-dev.conf
└── systemd/
    ├── geoguessr-deploy.sh
    ├── geoguessr-deploy.service
    ├── geoguessr-deploy.timer
    ├── geoguessr-deploy-failed.service
    └── geoguessr-deploy-notify.sh
```

Файлы `deploy/systemd/*` являются source-of-truth/templates.

Изменение этих файлов в Git **не должно автоматически менять systemd или deploy-скрипт на PROD**.

Новая версия такой инфраструктурной конфигурации сначала проходит обычный Git-flow,
после чего администратор вручную применяет её на PROD.

---

## 17. Одноразовая подготовка PROD

> Этот раздел выполняется человеком непосредственно на PROD.
> Агент на DEV только готовит корректные файлы и команды.

### 17.1. Проверить repository

На PROD:

```bash
cd /root/geoguessr-spb
git status
git branch --show-current
git remote -v
```

Ожидаемая ветка:

```text
main
```

Tracked working tree должен быть чистым.

Неожиданные изменения сначала нужно исследовать; автоматически затирать их нельзя.

### 17.2. Переключить remote на публичный HTTPS

```bash
git remote set-url origin https://github.com/kidavspb/geoguessr-spb.git
git fetch origin main
git remote -v
```

После проверки HTTPS старый GitHub deploy key можно удалить, если он больше нигде не используется.

### 17.3. Один раз вручную обновить приложение до нового main

После merge PR шаблоны deployment ещё отсутствуют в старой рабочей копии
PROD. Поэтому первый fast-forward выполняется вручную и теми же безопасными
шагами, которые затем будет выполнять timer:

```bash
cd /root/geoguessr-spb
git merge-base --is-ancestor HEAD origin/main
git merge --ff-only origin/main
venv/bin/pip install --disable-pip-version-check -r requirements.txt
venv/bin/flask --app app.py db upgrade
systemctl restart geoguessr.service
```

Дождаться готовности приложения и проверить:

```bash
for attempt in {1..20}; do
  curl --fail --silent --show-error --max-time 5 \
    --output /dev/null http://127.0.0.1:8000/ && break
  sleep 1
done
curl --fail --silent --show-error --max-time 5 \
  --output /dev/null http://127.0.0.1:8000/
```

Если `git merge-base`, установка зависимостей, migration, restart или
healthcheck завершились ошибкой, не продолжать установку timer до выяснения
причины.

### 17.4. Установить deploy-скрипт

Скопировать проверенный template из уже обновлённой рабочей копии:

```bash
cd /root/geoguessr-spb
install -m 0755 deploy/systemd/geoguessr-deploy.sh \
  /usr/local/sbin/geoguessr-deploy
install -m 0755 deploy/systemd/geoguessr-deploy-notify.sh \
  /usr/local/sbin/geoguessr-deploy-notify
```

### 17.5. Создать state directory и marker

После подтверждения, что обновлённая версия PROD исправно работает:

```bash
install -d -m 0755 /var/lib/geoguessr-deploy
cd /root/geoguessr-spb
git rev-parse HEAD > /var/lib/geoguessr-deploy/deployed-sha
chmod 0644 /var/lib/geoguessr-deploy/deployed-sha
```

### 17.6. Установить systemd units

Установить repository templates без изменений:

```bash
cd /root/geoguessr-spb
install -m 0644 deploy/systemd/geoguessr-deploy.service \
  /etc/systemd/system/geoguessr-deploy.service
install -m 0644 deploy/systemd/geoguessr-deploy.timer \
  /etc/systemd/system/geoguessr-deploy.timer
install -m 0644 deploy/systemd/geoguessr-deploy-failed.service \
  /etc/systemd/system/geoguessr-deploy-failed.service
```

Затем:

```bash
systemctl daemon-reload
systemctl start geoguessr-deploy.service
systemctl status geoguessr-deploy.service
journalctl -u geoguessr-deploy.service -n 100
```

Первый запуск должен вывести текущий `deployed-sha`, тот же SHA для
`origin/main` и сообщение `no new version`.

### 17.7. Включить timer

Только после успешного ручного запуска:

```bash
systemctl enable --now geoguessr-deploy.timer
systemctl list-timers geoguessr-deploy.timer
```

### 17.8. Обновить установленные deploy-файлы

Когда изменение `deploy/systemd/*` дошло до `main` и PROD уже стоит на нём
(`deployed-sha` равен `origin/main`), установить новые копии:

```bash
cd /root/geoguessr-spb
bash -n deploy/systemd/geoguessr-deploy.sh
install -m 0755 deploy/systemd/geoguessr-deploy.sh /usr/local/sbin/geoguessr-deploy
install -m 0755 deploy/systemd/geoguessr-deploy-notify.sh /usr/local/sbin/geoguessr-deploy-notify
install -m 0644 deploy/systemd/geoguessr-deploy.service /etc/systemd/system/geoguessr-deploy.service
install -m 0644 deploy/systemd/geoguessr-deploy-failed.service /etc/systemd/system/geoguessr-deploy-failed.service
systemctl daemon-reload
systemctl start geoguessr-deploy.service
journalctl -u geoguessr-deploy.service -n 20 --no-pager
curl -s http://127.0.0.1:8000/healthz
```

Ожидается `no new version` и `"status":"ok"`.

Оповещения в Telegram (необязательно): создать бота у @BotFather и записать

```bash
install -d -m 0700 /etc/geoguessr-deploy
cat > /etc/geoguessr-deploy/notify.env <<'EOF'
TELEGRAM_BOT_TOKEN=<токен бота>
TELEGRAM_CHAT_ID=<id чата>
EOF
chmod 0600 /etc/geoguessr-deploy/notify.env
```

Проверка без ожидания реального сбоя: `systemctl start geoguessr-deploy-failed.service`.
Без этого файла сбой только пишется в journal.

---

## 18. Границы текущих задач

Обычная разработка, push `dev`, создание PR и merge в `main` — отдельные
этапы. Готовность кода сама по себе не поручает агенту публикацию или релиз.
Следуйте задаче пользователя и `AGENTS.md`; перед релизом нужны локальные
тесты, ручная проверка DEV и зелёный CI.

Изменение эталонов инфраструктуры в Git не применяет их на сервере.
Одноразовые действия на PROD из раздела 17 выполняет администратор.
