"""Exposição /metrics no formato texto do Prometheus (versão 0.0.4), sem dependências externas.

Unidades base do Prometheus: CPU em cores, memória em bytes, proporções de 0 a 1, tempo em segundos.
As métricas refletem o último snapshot da análise (mesmo cache da API): o scrape não dispara
consultas extras ao Prometheus enquanto o cache é válido.

Cardinalidade: as séries por workload/container crescem com o número de workloads analisados
(no máximo 4 itens por container). Namespaces excluídos da análise não aparecem.
"""
from datetime import datetime

from .analysis import MIB, STATUS_LABELS, WORKLOAD_STATUS_LABELS
from .nodes import NODE_HIGH_PCT, NODE_LOW_PCT
from .prometheus import PrometheusError

PREFIX = "resource_advisor"
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
NODE_STATUSES = ("ok", "atencao", "sobrecarregado")
DAY = 86400


def _escape(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt(value):
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    return repr(round(float(value), 6))  # evita ruído de ponto flutuante (0.0034000000000000002)


class Registry:
    """Acumula as famílias de métricas na ordem de declaração e gera o texto de exposição."""

    def __init__(self):
        self._families = {}

    def gauge(self, name, help_text):
        family = self._families.setdefault(f"{PREFIX}_{name}", {"help": help_text, "samples": []})
        return lambda value, **labels: family["samples"].append((labels, value))

    def render(self):
        lines = []
        for name, family in self._families.items():
            lines.append(f"# HELP {name} {family['help']}")
            lines.append(f"# TYPE {name} gauge")
            for labels, value in family["samples"]:
                if value is None:
                    continue
                label_text = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
                lines.append(f"{name}{{{label_text}}} {_fmt(value)}" if label_text else f"{name} {_fmt(value)}")
        return "\n".join(lines) + "\n"


def _base_units(value, unit):
    """m → cores, Mi → bytes."""
    if value is None:
        return None
    return value / 1000 if unit == "m" else value * MIB


def _iso_to_ts(text):
    return datetime.fromisoformat(text).timestamp()


def _workload_metrics(reg, snap, settings, meta):
    win = snap["window"]
    reg.gauge("analysis_last_success_timestamp_seconds",
              "Momento da última análise concluída com sucesso.")(_iso_to_ts(meta["lastSuccessfulAt"]))
    reg.gauge("analysis_stale", "1 quando a última coleta falhou e as métricas vêm do snapshot anterior.")(
        bool(meta["stale"]))
    reg.gauge("analysis_window_seconds", "Janela de análise configurada.")(win["days"] * DAY)
    reg.gauge("analysis_available_window_seconds",
              "Período de métricas que o Prometheus tem de fato (menor que a janela = janela parcial).")(
        win.get("availableDays", win["days"]) * DAY)
    reg.gauge("analysis_partial_window", "1 quando o Prometheus tem menos dias que a janela configurada.")(
        bool(win.get("partial")))
    q = snap["quality"]
    reg.gauge("prometheus_retention_seconds", "Retenção informada pelo Prometheus analisado.")(q["retentionSeconds"])
    reg.gauge("throttling_threshold_ratio",
              "Limiar de throttling de CPU a partir do qual o container é considerado com throttling alto.")(
        settings.throttling_threshold / 100)

    workloads = snap["workloads"]
    total = reg.gauge("workloads", "Workloads analisados por status (adequado, desvio, pendente).")
    for status in WORKLOAD_STATUS_LABELS:
        total(sum(1 for w in workloads if w["status"] == status), status=status)

    items_total = reg.gauge("recommendations",
                            "Itens de recomendação por recurso, tipo (request/limit) e status.")
    counts = {}
    for w in workloads:
        for i in w["items"]:
            key = (i["resource"], i["kind"], i["status"])
            counts[key] = counts.get(key, 0) + 1
    for res in ("cpu", "memory"):
        for kind in ("request", "limit"):
            for status in STATUS_LABELS:
                items_total(counts.get((res, kind, status), 0), resource=res, type=kind, status=status)

    reg.gauge("containers_high_throttling",
              "Containers com throttling de CPU acima do limiar.")(q["throttledContainers"])
    reg.gauge("containers_oom_killed", "Containers com OOMKilled na janela.")(q["oomContainers"])
    reg.gauge("workloads_partial_window",
              "Workloads calculados com menos dias que a janela configurada.")(q.get("partialWindowWorkloads", 0))
    reg.gauge("workloads_low_sample",
              "Workloads com recomendação calculada sobre amostra pequena (histórico ou cobertura abaixo do mínimo).")(
        q.get("lowSampleWorkloads", 0))
    reg.gauge("items_insufficient_data", "Itens sem dados suficientes para recomendar.")(q["insufficientData"])
    reg.gauge("items_without_config", "Itens sem request ou limit configurado.")(q["withoutConfig"])

    # por namespace: contagens e capacidade que pode ser liberada ou que falta nos requests
    ns_wl = reg.gauge("namespace_workloads", "Workloads por namespace e status.")
    ns_reclaim = reg.gauge("namespace_requests_reclaimable",
                           "Requests que podem ser reduzidos no namespace (cores para cpu, bytes para memory), "
                           "considerando as réplicas ativas.")
    ns_add = reg.gauge("namespace_requests_missing",
                       "Requests que faltam no namespace (cores para cpu, bytes para memory), "
                       "considerando as réplicas ativas.")
    namespaces = {}
    for w in workloads:
        entry = namespaces.setdefault(w["namespace"], {
            "counts": {s: 0 for s in WORKLOAD_STATUS_LABELS},
            "cap": {"cpu": [0.0, 0.0], "memory": [0.0, 0.0]},
        })
        entry["counts"][w["status"]] += 1
        for res in ("cpu", "memory"):
            entry["cap"][res][0] += w["capacity"][res]["reclaim"]
            entry["cap"][res][1] += w["capacity"][res]["add"]
    for ns in sorted(namespaces):
        entry = namespaces[ns]
        for status, n in entry["counts"].items():
            ns_wl(n, namespace=ns, status=status)
        for res, unit in (("cpu", "m"), ("memory", "Mi")):
            ns_reclaim(_base_units(entry["cap"][res][0], unit), namespace=ns, resource=res)
            ns_add(_base_units(entry["cap"][res][1], unit), namespace=ns, resource=res)

    # por workload
    wl_status = reg.gauge("workload_status", "Status atual do workload (1 na série do status vigente).")
    wl_replicas = reg.gauge("workload_replicas", "Réplicas ativas do workload.")
    wl_days = reg.gauge("workload_window_used_seconds", "Período de métricas usado no cálculo do workload.")
    for w in workloads:
        ids = {"namespace": w["namespace"], "kind": w["kind"], "workload": w["name"]}
        for status in WORKLOAD_STATUS_LABELS:
            wl_status(status == w["status"], **ids, status=status)
        wl_replicas(w["replicas"], **ids)
        wl_days(None if w.get("daysUsed") is None else w["daysUsed"] * DAY, **ids)

    # por container e item
    c_thr = reg.gauge("container_cpu_throttling_ratio",
                      "Throttling de CPU do container (P95 da fração de períodos limitados, réplica mais afetada).")
    c_oom = reg.gauge("container_oom_events", "Intervalos com OOMKilled na janela.")
    c_restarts = reg.gauge("container_restarts", "Reinícios do container na janela.")
    c_cov = reg.gauge("container_coverage_ratio", "Cobertura da coleta do container (0 a 1).")
    i_status = reg.gauge("recommendation_status",
                         "Status do item de recomendação (1 na série do status vigente).")
    i_current = reg.gauge("resource_current", "Valor configurado hoje (cores para cpu, bytes para memory).")
    i_sugg = reg.gauge("resource_suggested", "Valor sugerido (cores para cpu, bytes para memory).")
    i_ref = reg.gauge("resource_usage_reference",
                      "Consumo de referência usado na sugestão (percentil ou pico; cores ou bytes).")
    i_adj = reg.gauge("resource_adjustment",
                      "Sugerido menos atual, por réplica (positivo = aumentar; cores ou bytes).")
    for w in workloads:
        for c in w["containers"]:
            ids = {"namespace": w["namespace"], "kind": w["kind"], "workload": w["name"], "container": c["name"]}
            c_thr(c["throttlingPct"] / 100, **ids)
            c_oom(c["oomEvents"], **ids)
            c_restarts(c["restarts"], **ids)
            c_cov(c["coverage"], **ids)
            for i in c["items"]:
                item_ids = {**ids, "resource": i["resource"], "type": i["kind"]}
                i_status(1, **item_ids, status=i["status"])
                i_current(_base_units(i["current"], i["unit"]), **item_ids)
                i_sugg(_base_units(i["suggested"], i["unit"]), **item_ids)
                i_ref(_base_units(i["reference"], i["unit"]), **item_ids)
                i_adj(_base_units(i["adjustment"], i["unit"]), **item_ids)


def _node_metrics(reg, view, meta):
    s = view["summary"]
    nodes = view["nodes"]
    workers = [n for n in nodes if n["role"] == "worker"]
    reg.gauge("nodes_stale", "1 quando a última consulta de nodes falhou e os dados vêm do resultado anterior.")(
        bool(meta["stale"]))
    by_status = reg.gauge("nodes", "Workers por status (ok, atencao, sobrecarregado).")
    for status in NODE_STATUSES:
        by_status(sum(1 for n in workers if n["status"] == status), status=status)
    reg.gauge("nodes_overprovisioned",
              f"Workers superdimensionados (ociosos): requests de CPU e de memória abaixo de {NODE_LOW_PCT:g}% "
              "do alocável.")(sum(1 for n in workers if n.get("overprovisioned")))
    reg.gauge("nodes_ready", "Workers prontos (Ready).")(s["ready"])
    reg.gauge("nodes_workers", "Total de workers.")(s["workers"])
    reg.gauge("nodes_control_plane", "Total de nodes de control-plane.")(s["controlPlane"])
    reg.gauge("nodes_requests_spread_ratio",
              "Diferença entre o maior e o menor percentual de requests de CPU entre os workers (0 a 1).")(
        None if s["spreadPct"] is None else s["spreadPct"] / 100)
    reg.gauge("node_requests_high_threshold_ratio",
              "Limiar de requests altos no node (fração do alocável).")(NODE_HIGH_PCT / 100)
    reg.gauge("node_requests_low_threshold_ratio",
              "Limiar abaixo do qual o worker é considerado superdimensionado (fração do alocável).")(NODE_LOW_PCT / 100)

    cl_req = reg.gauge("cluster_requests_ratio", "Requests somados dos workers sobre o alocável (0 a 1).")
    cl_lim = reg.gauge("cluster_limits_ratio", "Limits somados dos workers sobre o alocável (0 a 1).")
    for res in ("cpu", "memory"):
        t = s[res]
        cl_req(None if t["requestsPct"] is None else t["requestsPct"] / 100, resource=res)
        cl_lim(None if t["limitsPct"] is None else t["limitsPct"] / 100, resource=res)

    n_status = reg.gauge("node_status", "Status do node (1 na série do status vigente).")
    n_over = reg.gauge("node_overprovisioned", "1 quando o worker está superdimensionado (ocioso).")
    n_ready = reg.gauge("node_ready", "1 quando o node está Ready.")
    n_unsched = reg.gauge("node_unschedulable", "1 quando o node está em cordon.")
    n_pods = reg.gauge("node_pods", "Pods agendados no node (sem namespaces excluídos).")
    n_nolimit = reg.gauge("node_containers_without_limit", "Containers sem limit de CPU ou memória no node.")
    n_alloc = reg.gauge("node_allocatable", "Alocável do node (cores para cpu, bytes para memory).")
    n_req = reg.gauge("node_requests", "Requests somados no node (cores para cpu, bytes para memory).")
    n_lim = reg.gauge("node_limits", "Limits somados no node (cores para cpu, bytes para memory).")
    n_req_r = reg.gauge("node_requests_ratio", "Requests sobre o alocável do node (0 a 1).")
    n_lim_r = reg.gauge("node_limits_ratio", "Limits sobre o alocável do node (0 a 1; acima de 1 = overcommit).")
    for n in nodes:
        ids = {"node": n["name"], "role": n["role"]}
        for status in NODE_STATUSES:
            n_status(status == n["status"], **ids, status=status)
        n_over(bool(n.get("overprovisioned")), **ids)
        if n["ready"] is not None:
            n_ready(bool(n["ready"]), **ids)
        n_unsched(bool(n["unschedulable"]), **ids)
        n_pods(n["pods"], **ids)
        n_nolimit(n["containersWithoutLimit"], **ids)
        for res, unit in (("cpu", "m"), ("memory", "Mi")):
            r = n[res]
            n_alloc(_base_units(r["allocatable"], unit), **ids, resource=res)
            n_req(_base_units(r["requests"], unit), **ids, resource=res)
            n_lim(_base_units(r["limits"], unit), **ids, resource=res)
            n_req_r(None if r["requestsPct"] is None else r["requestsPct"] / 100, **ids, resource=res)
            n_lim_r(None if r["limitsPct"] is None else r["limitsPct"] / 100, **ids, resource=res)


def render(service):
    """Gera o texto de /metrics. Falha do Prometheus sem snapshot anterior vira *_up 0, não erro HTTP."""
    reg = Registry()
    analysis_up = reg.gauge("analysis_up", "1 quando há resultado de análise disponível (atual ou anterior).")
    nodes_up = reg.gauge("nodes_up", "1 quando há resultado de nodes disponível (atual ou anterior).")
    try:
        snap, _, meta = service.snapshot()
        analysis_up(1)
        _workload_metrics(reg, snap, service.settings, meta)
    except PrometheusError:
        analysis_up(0)
    try:
        meta, view = service.nodes()
        nodes_up(1)
        _node_metrics(reg, view, meta)
    except PrometheusError:
        nodes_up(0)
    return reg.render()
