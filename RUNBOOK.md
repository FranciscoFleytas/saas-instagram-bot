# RUNBOOK.md

## Worker de InteractionTasks

### Arranque
- `./venv/bin/python manage.py run_worker`

### Qué revisar cuando falla
- Buscar logs por task:
  - `[TASK] START` y luego `[TASK] OK|FAIL|RETRY`.
  - Campos clave: `task_id`, `campaign_id`, `action`, `target`, `account`, `attempts`.
- Revisar logs por cuenta:
  - `[ACCOUNT] SESSION_EXPIRED` indica session inválida (se limpia `session_id`).
  - `[ACCOUNT] CHECKPOINT` indica desafío/limitación.
- Revisar resumen de campaña:
  - `[CAMPAIGN] SUMMARY` con totals y breakdown por cuenta y `error_code`.

### Cuentas rotas (session inválida)
- Si una cuenta queda `SESSION_EXPIRED`, actualizar `session_id` en DB.
- Rehabilitar cuenta poniendo `status=ACTIVE` y setear `session_id` válido.

### Reintentos y backoff
- Estados:
  - `RETRY` indica reintento con backoff (5m, 30m, 2h).
- Si hay muchos `RETRY`, revisar error_code en tareas y el pool de cuentas.

### Cierre de campañas
- La campaña queda `DONE` solo si `SUCCESS >= bot_count`.
- Si `SUCCESS < bot_count` y no hay tareas pendientes, el estado pasa a `FAILED`.

### Reprocesar manualmente
- Para reintentar, setear task a `PENDING` y limpiar `next_retry_at`.
- Para rotación manual, crear nueva `InteractionTask` con otra cuenta.

### Indicadores de salud
- Alto ratio de `LOGIN` o `SESSION_ERROR` => sesiones vencidas.
- Alto ratio de `CHECKPOINT` => cuentas bloqueadas por IG; aislar o revisar proxies.
