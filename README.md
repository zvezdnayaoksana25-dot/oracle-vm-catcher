# Diana — Oracle Always Free VPS

GitHub Actions пытается создать одну `VM.Standard.A1.Flex` (1 OCPU, 6 ГБ) во Франкфурте, в root, на `Canonical Ubuntu 24.04 Minimal ARM64`. Использует `opencode-vcn` и существующую региональную подсеть `public subnet-opencode-vcn`. Boot volume — стандартный Balanced, 50 ГБ; публичный IPv4 — ephemeral; fault domain выбирает Oracle. Workflow не создаёт сетей, резервирований, бэкапов или других дополнительных ресурсов и ничего не удаляет.

## Запуск

1. В Oracle Console проверьте, что tenancy не переведён на платный тариф и для этой конфигурации применим **Always Free**, а не только промокредит Free Trial. Само значение service limits — не подтверждение тарифа. При смене тарифа сначала выключите workflow.
2. В [GitHub Actions Secrets](../../settings/secrets/actions) нужны `OCI_TENANCY`, `OCI_USER`, `OCI_FINGERPRINT` из Oracle **My profile → API keys → View configuration file**, `OCI_API_KEY` — PEM ключа подписи Oracle API, `OCI_SUBNET_OCID` — OCID нужной подсети, `SSH_PUBLIC_KEY` — содержимое SSH `.pub`. Закрытый SSH-ключ не нужен. API-ключ наследует права OCI-пользователя; для постоянного использования предпочтителен отдельный пользователь с ограниченными правами. Не копируйте PEM в чат, Issue, гит или журналы.
3. В **Actions → Oracle Always Free VPS → Run workflow → check** запустите проверку без `LaunchInstance`. Она проверяет домашний регион, три AD, сеть, образ, текущие квоты и существующие ресурсы. Реальную свободную ёмкость этот запуск не проверяет.
4. Для хранения состояния нужен открытый служебный Issue, созданный администратором, ровно с таким исходным текстом:
   ```text
   Служебное состояние Oracle Always Free VPS. Не редактируйте вручную.
   <!-- {"phase":"idle"} -->
   ```
   В **Settings → Secrets and variables → Actions → Variables** укажите номер Issue в `OCI_STATE_ISSUE`. Подпишитесь на Issue кнопкой **Subscribe**, чтобы получать уведомления; бот дополнительно упоминает владельца репозитория.
5. Только после успешной проверки и подтверждения Always Free установите `OCI_MODE=launch-free-only`. После этого можно запустить `attempt` вручную; далее GitHub запускает его примерно каждые 30 минут, в `:11` и `:41` UTC. Компьютер можно выключить.

## Что произойдёт

- Проверяются остаток квот A1 и инвентаризация ресурсов во всех compartments в домашнем регионе. Применяются ограничения **2 OCPU / 12 ГБ / 200 ГБ** по [Oracle Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm). Один сервер за 31 день использует не более 744 OCPU·ч и 4 464 ГБ·ч из 1 500 и 9 000. Образ выбирается из платформенных Canonical, совместимых с A1, по [каталогу Oracle](https://docs.oracle.com/en-us/iaas/images/ubuntu-2404/) и OCI API; неподходящий образ не подставляется.
- При `Out of host capacity` workflow с коротким случайным интервалом проверяет остальные AD. При временной ошибке или 429 переносит попытку и учитывает `Retry-After`; задержка между повторными временными ошибками растёт. При неизвестном результате запроса следующий запуск сперва ищет VM, затем может повторить только **тот же запрос** с тем же `opc-retry-token` (не дольше 12 ч). Если в этом окне данные изменились или результат остался неизвестен, workflow останавливается.
- После того как Oracle принял создание VM, workflow только ждёт `RUNNING` и публичный IPv4. При успехе или окончательной ошибке он пишет результат в Issue и отключает себя. Если доставка результата или отключение временно не сработают, следующие запуски увидят конечное состояние и не будут повторять `LaunchInstance`.
- Получив уведомление, возьмите IPv4 в Oracle Console → **Frankfurt → Compute → Instances → Diana**. Подключение: `ssh -i <путь-к-закрытому-SSH-ключу> ubuntu@<IPv4>`. Правила SSH в подсети workflow не изменяет; если соединение не проходит, проверьте разрешение TCP 22 от своего IP. OCI может остановить простаивающий Always Free VPS; автоматизация его не пересоздаёт.

## Стоимость и расписание

Один стандартный GitHub runner `ubuntu-24.04`, без больших runners и без загружаемых артефактов. В **публичном** репозитории это [бесплатно](https://docs.github.com/en/actions/reference/runners/github-hosted-runners#standard-github-hosted-runners-for-public-repositories). При смене видимости на private задание пропускается до выделения runner.

За 31 день — до 1 488 плановых заданий, ориентир при длительности до 1 минуты — 1 488 runner-минут; при четырёх минутах на задание — порядка 5 952, без учёта ручных запусков. На GitHub Free для private [включено $12](https://docs.github.com/en/billing/reference/product-usage-included), что эквивалентно 2 000 минутам этого runner при [тарифе $0.006/мин](https://docs.github.com/en/billing/reference/actions-runner-pricing). Поэтому расписание для private не разрешено.

[GitHub может задерживать или пропускать запуски](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) и отключает cron после 60 дней неактивности публичного репозитория. Если VM всё ещё нет, проверьте вкладку Actions и при необходимости нажмите **Enable workflow**. Не включайте его обратно после успеха и не сбрасывайте служебный Issue при неизвестном результате — сначала найдите запрос или VM в Oracle Console. Для ручной паузы используйте **Disable workflow**; она не отменяет уже начатый запуск.

## Почему свой скрипт

[capwatch](https://github.com/mariyzx/capwatch) ориентирован на локальный процесс, использует другой образ и не проверяет уже занятые лимиты. [oracle-always-free-arm-launcher](https://github.com/kjw0716/oracle-always-free-arm-launcher) проверяет ресурсы и восстанавливается после сбоя, но хранит состояние на локальном диске и работает с одним выбранным AD. Здесь нужен короткий проход по всем AD, сохраняющий состояние между отдельными runners. OCI-запросы выполняет официальный [OCI Python SDK](https://docs.oracle.com/en-us/iaas/tools/python/latest/); ключи не передаются сервисам уведомлений.

Локальные тесты без доступа к облаку: `python -m pip install -r requirements.txt`, затем `python -m unittest -v`.
