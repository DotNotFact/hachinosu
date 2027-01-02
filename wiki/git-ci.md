# Интеграция

[Жизненный цикл ветки](../rules/branch-lifecycle.md) · [Контракт проверки](../rules/verification-contract.md). Проверяй точный коммит локально. Автоматический внешний запуск не включён.

## Сетевые отказы в диагностике оркестрации

Для [AIS #58 / H02](https://github.com/DotNotFact/ais/issues/58) запусти `python -I -B tests/orchestrate_network_smoke.py`. Тест создаёт временный Git-профиль и проверяет `origin-missing` при отсутствии настройки origin, код Git 2 при отсутствии `refs/heads/main` в пустом bare origin и `local-port-unavailable` для закрытого loopback-порта. Локальный URL bare origin даёт `origin-mismatch` в `doctor`, который ожидает URL GitHub.

Job `network-isolation` в [orchestrate.yml](../.github/workflows/orchestrate.yml) записывает SHA checkout и выполняет тот же сценарий в отдельном сетевом пространстве Ubuntu runner с одним интерфейсом `lo`. Запрос Git к URL GitHub использует тестовый IPv4-адрес. Проверка ждёт реальную ошибку соединения, код `network` от `doctor` и отсутствие синтетической метки из трассировки Git в выводе `doctor`. Используется временная конфигурация без учётных данных. Проверка охватывает ошибки маршрутизации, Git refs и loopback в CI. Для DNS, прокси, GPU и Windows без сети нужны отдельные прогоны.
