"""Cliente ligero asíncrono para consultar la API interna de Kubernetes (solo lectura)."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from shared.logging import Logger

logger = Logger("K8sMonitorClient")

K8S_SERVICE_ACCOUNT_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
K8S_SERVICE_ACCOUNT_CA_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
K8S_API_BASE_URL = "https://kubernetes.default.svc"


def parse_cpu_millicores(raw: Optional[str]) -> float:
    """Convierte cantidades de CPU de Kubernetes (ej. '250m', '1500000n', '1') a millicores."""
    if not raw:
        return 0.0
    val = str(raw).strip()
    try:
        if val.endswith("n"):
            return round(float(val[:-1]) / 1_000_000.0, 2)
        if val.endswith("u"):
            return round(float(val[:-1]) / 1_000.0, 2)
        if val.endswith("m"):
            return round(float(val[:-1]), 2)
        return round(float(val) * 1000.0, 2)
    except ValueError:
        return 0.0


def parse_memory_mib(raw: Optional[str]) -> float:
    """Convierte cantidades de memoria de Kubernetes (ej. '256Mi', '1Gi', '102400Ki') a MiB."""
    if not raw:
        return 0.0
    val = str(raw).strip()
    units = [
        ("Ki", 1.0 / 1024.0),
        ("Mi", 1.0),
        ("Gi", 1024.0),
        ("Ti", 1024.0 * 1024.0),
        ("K", 1000.0 / (1024.0 * 1024.0)),
        ("M", 1_000_000.0 / (1024.0 * 1024.0)),
        ("G", 1_000_000_000.0 / (1024.0 * 1024.0)),
        ("T", 1_000_000_000_000.0 / (1024.0 * 1024.0)),
    ]
    try:
        for suffix, multiplier in units:
            if val.endswith(suffix):
                return round(float(val[: -len(suffix)]) * multiplier, 2)
        return round(float(val) / (1024.0 * 1024.0), 2)
    except ValueError:
        return 0.0


def _compute_age_seconds(iso_ts: Optional[str]) -> Optional[int]:
    if not iso_ts:
        return None
    try:
        created = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        delta = (datetime.now(timezone.utc) - created).total_seconds()
        return max(int(delta), 0)
    except Exception:
        return None


def _index_pod_metrics(pod_metrics_raw: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    """Indexa CPU (millicores) y memoria (MiB) por nombre de pod."""
    metrics_map: Dict[str, Dict[str, float]] = {}
    for item in (pod_metrics_raw or {}).get("items", []):
        pod_name = item.get("metadata", {}).get("name", "")
        containers = item.get("containers", [])
        cpu_m = sum(parse_cpu_millicores(c.get("usage", {}).get("cpu")) for c in containers)
        mem_mi = sum(parse_memory_mib(c.get("usage", {}).get("memory")) for c in containers)
        metrics_map[pod_name] = {
            "cpu_millicores": round(cpu_m, 2),
            "memory_mib": round(mem_mi, 2),
        }
    return metrics_map


def _build_deployments(deps_raw: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normaliza la lista de Deployments del namespace."""
    deployments: List[Dict[str, Any]] = []
    for item in (deps_raw or {}).get("items", []):
        meta = item.get("metadata", {})
        spec = item.get("spec", {})
        st = item.get("status", {})
        deployments.append(
            {
                "name": meta.get("name", ""),
                "desired": int(spec.get("replicas") or 0),
                "ready": int(st.get("readyReplicas") or 0),
                "available": int(st.get("availableReplicas") or 0),
                "updated": int(st.get("updatedReplicas") or 0),
            }
        )
    deployments.sort(key=lambda d: d["name"])
    return deployments


def _build_pods(
    pods_raw: Optional[Dict[str, Any]],
    pod_metrics_map: Dict[str, Dict[str, float]],
) -> List[Dict[str, Any]]:
    """Normaliza la lista de Pods junto con límites y consumo real."""
    pods: List[Dict[str, Any]] = []
    for item in (pods_raw or {}).get("items", []):
        meta = item.get("metadata", {})
        spec = item.get("spec", {})
        st = item.get("status", {})
        name = meta.get("name", "")
        labels = meta.get("labels", {}) or {}
        app_label = labels.get("app") or labels.get("job-name") or "other"

        container_statuses = st.get("containerStatuses", []) or []
        restarts = sum(int(cs.get("restartCount") or 0) for cs in container_statuses)
        ready = bool(container_statuses) and all(bool(cs.get("ready")) for cs in container_statuses)

        containers = spec.get("containers", [])
        cpu_limit_m = sum(
            parse_cpu_millicores(c.get("resources", {}).get("limits", {}).get("cpu"))
            for c in containers
        )
        mem_limit_mi = sum(
            parse_memory_mib(c.get("resources", {}).get("limits", {}).get("memory"))
            for c in containers
        )
        usage = pod_metrics_map.get(name, {})

        pods.append(
            {
                "name": name,
                "app": app_label,
                "phase": st.get("phase", "Unknown"),
                "ready": ready,
                "restarts": restarts,
                "age_seconds": _compute_age_seconds(meta.get("creationTimestamp")),
                "cpu_millicores": usage.get("cpu_millicores"),
                "cpu_limit_millicores": round(cpu_limit_m, 2) if cpu_limit_m > 0 else None,
                "memory_mib": usage.get("memory_mib"),
                "memory_limit_mib": round(mem_limit_mi, 2) if mem_limit_mi > 0 else None,
                "node": spec.get("nodeName", ""),
            }
        )
    pods.sort(key=lambda p: (p["app"], p["name"]))
    return pods


def _index_node_metrics(node_metrics_raw: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    """Indexa CPU (millicores) y memoria (MiB) por nombre de nodo."""
    metrics_map: Dict[str, Dict[str, float]] = {}
    for item in (node_metrics_raw or {}).get("items", []):
        node_name = item.get("metadata", {}).get("name", "")
        usage = item.get("usage", {})
        metrics_map[node_name] = {
            "cpu_millicores": parse_cpu_millicores(usage.get("cpu")),
            "memory_mib": parse_memory_mib(usage.get("memory")),
        }
    return metrics_map


def _safe_percent(used: Optional[float], capacity: float) -> Optional[float]:
    if used is None or capacity <= 0:
        return None
    return round((used / capacity) * 100.0, 1)


def _build_nodes(
    nodes_raw: Optional[Dict[str, Any]],
    node_metrics_raw: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Normaliza la lista de nodos del clúster y sus porcentajes de uso."""
    node_metrics_map = _index_node_metrics(node_metrics_raw)
    nodes: List[Dict[str, Any]] = []
    for item in (nodes_raw or {}).get("items", []):
        node_name = item.get("metadata", {}).get("name", "")
        st = item.get("status", {})
        cap = st.get("allocatable") or st.get("capacity") or {}
        cap_cpu = parse_cpu_millicores(cap.get("cpu"))
        cap_mem = parse_memory_mib(cap.get("memory"))
        usage = node_metrics_map.get(node_name, {})
        used_cpu = usage.get("cpu_millicores")
        used_mem = usage.get("memory_mib")

        conditions = st.get("conditions", []) or []
        is_ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)

        nodes.append(
            {
                "name": node_name,
                "ready": is_ready,
                "cpu_millicores": used_cpu,
                "cpu_capacity_millicores": cap_cpu or None,
                "cpu_percent": _safe_percent(used_cpu, cap_cpu),
                "memory_mib": used_mem,
                "memory_capacity_mib": cap_mem or None,
                "memory_percent": _safe_percent(used_mem, cap_mem),
            }
        )
    return nodes


class K8sMonitorClient:
    """Consulta Pods, Deployments y Metrics API en K3s/K8s usando el ServiceAccount del pod."""

    def __init__(
        self,
        namespace: str = "web-scraping-distributed",
        api_base_url: str = K8S_API_BASE_URL,
        token_path: Path = K8S_SERVICE_ACCOUNT_TOKEN_PATH,
        ca_path: Path = K8S_SERVICE_ACCOUNT_CA_PATH,
        timeout_seconds: float = 4.0,
    ):
        self.namespace = namespace
        self.api_base_url = api_base_url.rstrip("/")
        self.token_path = token_path
        self.ca_path = ca_path
        self.timeout_seconds = timeout_seconds

    def _read_token(self) -> Optional[str]:
        if not self.token_path.exists():
            return None
        try:
            token = self.token_path.read_text(encoding="utf-8").strip()
            return token or None
        except Exception:
            return None

    async def _get_json(self, client: httpx.AsyncClient, path: str) -> Optional[Dict[str, Any]]:
        try:
            resp = await client.get(f"{self.api_base_url}{path}")
            if resp.status_code == 200:
                return resp.json()
            logger.debug(f"K8s API {path} devolvió status {resp.status_code}")
            return None
        except Exception as exc:
            logger.debug(f"Error consultando K8s API {path}: {exc}")
            return None

    def _unavailable_snapshot(self, reason: str) -> Dict[str, Any]:
        return {
            "available": False,
            "reason": reason,
            "namespace": self.namespace,
            "deployments": [],
            "pods": [],
            "nodes": [],
        }

    async def get_cluster_snapshot(self) -> Dict[str, Any]:
        """Devuelve un snapshot completo de Deployments, Pods y uso de CPU/RAM."""
        token = self._read_token()
        if not token:
            return self._unavailable_snapshot(
                "Fuera de clúster Kubernetes (sin token de ServiceAccount)"
            )

        verify: Any = str(self.ca_path) if self.ca_path.exists() else False
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

        async with httpx.AsyncClient(
            headers=headers,
            verify=verify,
            timeout=self.timeout_seconds,
        ) as client:
            pods_raw = await self._get_json(client, f"/api/v1/namespaces/{self.namespace}/pods")
            deps_raw = await self._get_json(client, f"/apis/apps/v1/namespaces/{self.namespace}/deployments")
            pod_metrics_raw = await self._get_json(
                client, f"/apis/metrics.k8s.io/v1beta1/namespaces/{self.namespace}/pods"
            )
            nodes_raw = await self._get_json(client, "/api/v1/nodes")
            node_metrics_raw = await self._get_json(client, "/apis/metrics.k8s.io/v1beta1/nodes")

        if pods_raw is None and deps_raw is None:
            return self._unavailable_snapshot(
                "No se pudo consultar la API de Kubernetes (revisar RBAC/red)"
            )

        pod_metrics_map = _index_pod_metrics(pod_metrics_raw)
        return {
            "available": True,
            "namespace": self.namespace,
            "metrics_server_available": pod_metrics_raw is not None,
            "deployments": _build_deployments(deps_raw),
            "pods": _build_pods(pods_raw, pod_metrics_map),
            "nodes": _build_nodes(nodes_raw, node_metrics_raw),
        }
