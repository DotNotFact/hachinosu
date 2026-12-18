# Rounds

A scheduler starts one conductor per isolated workspace. A local switch can prevent new work. It does not start a scheduler or terminate already running processes.

Use `loop on` only with a budget. A conductor can wait on one to three request IDs returned by Orca agent send. Save a local job file with fields like the following and run `round` with its path.

```json
{"task":"task-1","requests":["request-1"],"seconds":180}
```

A worker completion triggers a separate check of the current checkout. Review its diff and results independently. Use a separate change to promote a candidate. Do not copy prompts or personal identifiers into trace fields. Stop after two rounds without new evidence.

## Компакция-чекпойнт

Перед сжатием сохраните цель и незаконченный шаг. Сокращайте на границе полных сообщений, сохраняя пары вызова и результата. До возобновления сверьте журнал с состоянием на диске.
