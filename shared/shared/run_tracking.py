"""Constantes de claves Redis y scripts Lua atómicos compartidos entre Producer, Worker y Jobs."""

import json
from typing import Any, Dict

# Claves globales en Redis
FAST_COMPACTION_QUEUE_KEY = "compaction:fast:queue"
ACTIVE_FAST_RUNS_ZSET_KEY = "runs:fast:deadlines"

# TTL por defecto de claves operativas en Redis (48h; PostgreSQL es la fuente persistente)
DEFAULT_RUN_REDIS_TTL_SECONDS = 48 * 3600
MAX_STORED_FAILED_TASK_DETAILS = 200


def run_state_key(run_id: str) -> str:
    """Devuelve la clave del Hash de estado en Redis para un run_id."""
    return f"run:{run_id}:state"


def run_done_set_key(run_id: str) -> str:
    """Devuelve la clave del Set de deduplicación de task_ids finalizados."""
    return f"run:{run_id}:done_tasks"


def run_error_counts_key(run_id: str) -> str:
    """Devuelve la clave del Hash de conteo de errores por categoría."""
    return f"run:{run_id}:error_counts"


def run_failed_tasks_key(run_id: str) -> str:
    """Devuelve la clave de la Lista JSON con detalles de tareas fallidas."""
    return f"run:{run_id}:failed_tasks"


def build_fast_compaction_payload(run_id: str, job_id: str, partial: bool = False) -> str:
    """Serializa el mensaje de disparo para el Fast Compactor en Redis."""
    return json.dumps(
        {"run_id": run_id, "job_id": job_id, "partial": partial},
        separators=(",", ":"),
    )


def parse_fast_compaction_payload(raw_payload: str | bytes) -> Dict[str, Any]:
    """Deserializa el mensaje de la cola compaction:fast:queue."""
    if isinstance(raw_payload, bytes):
        raw_payload = raw_payload.decode("utf-8")
    data = json.loads(raw_payload)
    return {
        "run_id": str(data["run_id"]),
        "job_id": str(data["job_id"]),
        "partial": bool(data.get("partial", False)),
    }


# Script Lua atómico para contabilizar 1..N tareas finalizadas (succeeded o failed) con deduplicación.
# Garantiza exclusión mutua ante concurrencia multi-worker y entrega At-Least-Once de SQS.
#
# KEYS[1] = run:{run_id}:state
# KEYS[2] = run:{run_id}:done_tasks
# KEYS[3] = compaction:fast:queue
# KEYS[4] = runs:fast:deadlines
# ARGV[1] = outcome ("succeeded" o "failed")
# ARGV[2] = now_iso (timestamp UTC ISO-8601)
# ARGV[3] = compaction_payload_json (usado solo si mode == "fast_batch" y transiciona)
# ARGV[4] = ttl_seconds
# ARGV[5..N] = task_ids a contabilizar
#
# Retorna: {transitioned (0|1), status, succeeded, failed, total_tasks, newly_counted}
LUA_RECORD_TASKS_SCRIPT = """
local state_key = KEYS[1]
local done_key = KEYS[2]
local compact_queue_key = KEYS[3]
local deadlines_key = KEYS[4]

local outcome = ARGV[1]
local now_iso = ARGV[2]
local compact_payload = ARGV[3]
local ttl_seconds = tonumber(ARGV[4]) or 172800

if redis.call("EXISTS", state_key) == 0 then
    return {0, "UNKNOWN", 0, 0, 0, 0}
end

local newly_counted = 0
for i = 5, #ARGV do
    local added = redis.call("SADD", done_key, ARGV[i])
    if added == 1 then
        newly_counted = newly_counted + 1
    end
end

if newly_counted > 0 then
    redis.call("EXPIRE", done_key, ttl_seconds)
    redis.call("HINCRBY", state_key, outcome, newly_counted)
end

local status = redis.call("HGET", state_key, "status") or "RUNNING"
local started_at = redis.call("HGET", state_key, "started_at")
if (not started_at or started_at == "") and newly_counted > 0 then
    redis.call("HSET", state_key, "started_at", now_iso)
end
if status == "QUEUED" and newly_counted > 0 then
    status = "RUNNING"
    redis.call("HSET", state_key, "status", "RUNNING")
end

local succeeded = tonumber(redis.call("HGET", state_key, "succeeded") or "0")
local failed = tonumber(redis.call("HGET", state_key, "failed") or "0")
local total_tasks = tonumber(redis.call("HGET", state_key, "total_tasks") or "0")
local mode = redis.call("HGET", state_key, "execution_mode") or "batch"
local run_id = redis.call("HGET", state_key, "run_id") or ""

local transitioned = 0
if total_tasks > 0 and (succeeded + failed) >= total_tasks and (status == "QUEUED" or status == "RUNNING") then
    transitioned = 1
    redis.call("HSET", state_key, "scraping_completed_at", now_iso)
    if mode == "fast_batch" then
        status = "COMPACTING"
        redis.call("HSET", state_key, "status", status)
        if run_id ~= "" then
            redis.call("ZREM", deadlines_key, run_id)
        end
        redis.call("RPUSH", compact_queue_key, compact_payload)
    else
        status = "COMPLETED"
        redis.call("HSET", state_key, "status", status)
    end
end

redis.call("EXPIRE", state_key, ttl_seconds)
return {transitioned, status, succeeded, failed, total_tasks, newly_counted}
"""

# Script Lua atómico para expirar un run fast_batch al alcanzar su deadline_at.
# Evita doble disparo si la última tarea termina en el mismo milisegundo que el watchdog.
#
# KEYS[1] = run:{run_id}:state
# KEYS[2] = compaction:fast:queue
# KEYS[3] = runs:fast:deadlines
# ARGV[1] = run_id
# ARGV[2] = now_iso
# ARGV[3] = compaction_payload_json (partial=true)
#
# Retorna: {transitioned (0|1), status, succeeded, failed, total_tasks}
LUA_EXPIRE_RUN_SCRIPT = """
local state_key = KEYS[1]
local compact_queue_key = KEYS[2]
local deadlines_key = KEYS[3]

local run_id = ARGV[1]
local now_iso = ARGV[2]
local compact_payload = ARGV[3]

redis.call("ZREM", deadlines_key, run_id)

if redis.call("EXISTS", state_key) == 0 then
    return {0, "UNKNOWN", 0, 0, 0}
end

local status = redis.call("HGET", state_key, "status") or "RUNNING"
local succeeded = tonumber(redis.call("HGET", state_key, "succeeded") or "0")
local failed = tonumber(redis.call("HGET", state_key, "failed") or "0")
local total_tasks = tonumber(redis.call("HGET", state_key, "total_tasks") or "0")

if status == "QUEUED" or status == "RUNNING" then
    status = "COMPACTING_PARTIAL"
    redis.call("HSET", state_key, "status", status, "scraping_completed_at", now_iso)
    redis.call("RPUSH", compact_queue_key, compact_payload)
    return {1, status, succeeded, failed, total_tasks}
end

return {0, status, succeeded, failed, total_tasks}
"""
