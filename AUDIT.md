# AUDIT.md

## Hallazgos principales (top 10)
1. `automation/management/commands/run_worker.py` concentra reglas de negocio, selección de cuentas, backoff y cierre de campañas; mezcla orquestación con lógica de dominio.
2. Selección de reemplazo con `order_by("?")` en DB; costo alto y puede degradar con volumen.
3. Inconsistencia de estados de IGAccount: algunos flujos usan `ACTIVE` y otros `active`, riesgo de excluir cuentas válidas.
4. Manejo de sesión inválida disperso (adapter, worker, command de check_sessions); falta punto único con criterios consistentes.
5. Logging heterogéneo: el worker y los adapters no usan un formato uniforme ni resumen por campaña con error_code.
6. Campaign closure depende solo de conteo de tasks y puede marcar DONE sin métricas claras; no hay breakdown por cuenta o error.
7. `google.generativeai` usado en varios módulos; warning deprecation y riesgo de cambios de API.
8. Falta de tests unitarios para reglas críticas (bot_count, session_expired, reemplazos).
9. `select_for_update` sin `skip_locked` puede causar bloqueo entre workers concurrentes.
10. Observabilidad limitada a logs simples; no hay métricas internas ni trazas por campaña/cuenta.

## Hotspots identificados
- Worker: `automation/management/commands/run_worker.py`.
- Adapter IG: `automation/adapters/interaction_adapter.py`.
- Bot IG client: `automation/engine/bot_fast_interaction.py`.
- Creación de campaigns/tasks: `automation/admin.py`, `automation/api_views.py`.
- Estado de cuentas/sesiones: `automation/management/commands/check_sessions.py`.
- IA: `automation/ai_comments.py`, `automation/tasks.py`, `automation/engine/bot_comment.py`, `automation/engine/bot_outreach.py`.

## Riesgos
- **Bajo (safe):** logging consistente, summary de campaña, extraction a service, guardas de errores de cliente.
- **Medio:** cambios en selección de cuentas/reemplazos (puede cambiar distribución de carga).
- **Medio/alto:** migración completa de `google.generativeai` a `google.genai` si hay dependencia de firmas distintas.
- **Alto:** cambios de modelo/migraciones o de estados persistentes (no recomendados sin validación previa).

## Plan de refactor en fases

### Fase 1 (safe)
- Extraer lógica del worker a `automation/services/worker_service.py`.
- Logging consistente por task + summary de campaña.
- Manejo uniforme de session expiradas (LOGIN/SESSION/CHECKPOINT).
- Tests unitarios básicos para reglas críticas.

### Fase 2 (improvements)
- Normalizar estados de IGAccount (`ACTIVE` vs `active`).
- Ajustar estrategia de selección de cuentas (LRU o por carga).
- Consolidar capa de IA con wrapper `google.genai` y fallback.
- Add linting/typing y configuración de entorno por stage.
