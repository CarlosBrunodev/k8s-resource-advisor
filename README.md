# Resource Advisor para Kubernetes

Aplicação de consulta que compara o consumo real de CPU e memória com os `requests` e `limits` configurados,
usando o Prometheus, e recomenda ajustes por namespace → workload → container → réplica.
Por padrão é somente leitura: nenhum recurso do cluster é alterado. Os ajustes passam pelo fluxo de deploy ou GitOps da equipe.
Com `ALLOW_CLUSTER_CHANGES=true`, a tela oferece dois botões de aplicação (veja [Aplicar no cluster](#aplicar-no-cluster)).

## Estrutura

```
backend/   API em Python (biblioteca padrão, sem dependências externas)
  app/analysis.py    cálculo de percentis, sugestões, classificação, filtros e CSV
  app/prometheus.py  cliente HTTP do Prometheus e consultas PromQL
  app/service.py     cache com TTL, single-flight e resposta degradada
  app/formula.py     fórmula editável: validação, aplicação ao cálculo e gravação em arquivo
  app/server.py      rotas /api/* e probes
  tests/             29 testes (análise, filtros, CSV, API, fórmula e falhas), com Prometheus simulado
frontend/  interface estática (HTML/CSS/JS sem build) servida por nginx, com proxy de /api
  assets/            imagem da marca usada no canto superior esquerdo
k8s/       manifests (Deployments, Services, ConfigMap, exemplo de Secret) em kustomize
```

## Documentação

- [docs/METODOLOGIA.md](docs/METODOLOGIA.md): metodologia de cálculo, justificativas e limitações, com diagramas de arquitetura e de fluxo.
- [docs/arquitetura.svg](docs/arquitetura.svg): diagrama de arquitetura.
- [docs/validacao-promql.md](docs/validacao-promql.md): consultas PromQL para conferir uma sugestão no Prometheus.

## Métricas consultadas

| Finalidade | Métrica |
|---|---|
| Consumo de CPU | `container_cpu_usage_seconds_total` (kubelet/cAdvisor, via `rate` de 5 min) |
| Consumo de memória | `container_memory_working_set_bytes` (máximo por passo) |
| Throttling | `container_cpu_cfs_throttled_periods_total` / `container_cpu_cfs_periods_total` |
| `requests` / `limits` | `kube_pod_container_resource_requests` / `_limits` (kube-state-metrics) |
| Pod → controlador | `kube_pod_owner`, `kube_replicaset_owner` (série por intervalo, então pods recriados continuam no histórico) |
| OOMKilled | `kube_pod_container_status_last_terminated_reason{reason="OOMKilled"}` |
| Reinícios | `kube_pod_container_status_restarts_total` (incremento na janela) |
| Retenção | `/api/v1/status/runtimeinfo` (`storageRetention`) |

## Regras de cálculo

| Item | Regra padrão |
|---|---|
| Consumo de referência | P95 do consumo de cada réplica; o workload usa o **maior** valor entre as réplicas |
| `request` sugerido | referência × (1 + 20%), com piso de 100m (CPU) e 32Mi (memória) |
| `limit` sugerido | CPU: P99 × (1 + 20%), com piso de 250m. Memória: máximo × (1 + 20%). Nunca abaixo do request sugerido |
| Classificação | compara o atual com o sugerido e aceita ±10% de tolerância |
| Override de CPU | throttling ≥ 5% no limit. Se o pico de uso chega a 80% do limit atual, o status é **subdimensionado** e o limit sugerido é o maior valor entre P99 × (1 + 20%) e limit atual × (1 + 20%), subindo em passos até o pico ficar abaixo de 80%. Se o pico fica abaixo de 80%, o throttling vem de rajadas curtas: o status segue a comparação normal, a sugestão mantém o limit atual e o alerta de throttling aparece como observação |
| Override de memória | OOMKilled na janela no limit → **subdimensionado** |
| Amostra pequena | cobertura < 80% ou histórico < 24 h → a sugestão é calculada com os dados disponíveis e marcada com o aviso "Amostra pequena: os valores podem variar" |
| Dados insuficientes | nenhuma amostra de consumo do recurso → sem sugestão |
| Sem configuração | request ou limit ausente no container |
| Status do workload | **Com desvio** (vermelho) se houver ao menos um desvio; **Adequado** (verde) se todos os itens forem adequados; **Pendente** nos demais casos |

Exemplo do enunciado: request de 100m e consumo de referência de 200m com margem de 20% resultam em **240m sugeridos**,
**+140m** de ajuste, e a justificativa informa janela, estatística e margem. Coberto por `backend/tests/test_analysis.py`.

## Configuração (variáveis de ambiente do back-end)

| Variável | Padrão | Descrição |
|---|---|---|
| `PROMETHEUS_URL` | — (obrigatória) | Endereço do Service do Prometheus, ex.: `http://prometheus-operated.monitoring.svc:9090` |
| `PROMETHEUS_BEARER_TOKEN` / `PROMETHEUS_USERNAME` / `PROMETHEUS_PASSWORD` | vazio | Credenciais opcionais, carregadas de um Secret |
| `ANALYSIS_WINDOW_DAYS` | `7` | Janela móvel: `7` ou `14` (aceita de 1 a 30) |
| `PROMETHEUS_STEP_SECONDS` | automático | Passo das consultas; automático mantém ~700 pontos por série |
| `REFERENCE_PERCENTILE` | `95` | Percentil do consumo de referência |
| `CPU_LIMIT_PERCENTILE` / `MEMORY_LIMIT_PERCENTILE` | `99` / `100` | Pico usado para os limits |
| `REQUEST_MARGIN_PERCENT` / `LIMIT_MARGIN_PERCENT` | `20` / `20` | Margens |
| `TOLERANCE_PERCENT` | `10` | Faixa de "adequado" em torno do sugerido |
| `THROTTLING_THRESHOLD_PERCENT` | `5` | Throttling que marca o limit de CPU como subdimensionado |
| `MIN_COVERAGE_PERCENT` / `MIN_HISTORY_HOURS` | `80` / `24` | Requisitos mínimos de dados |
| `CACHE_TTL_SECONDS` | `300` | Reutilização do resultado da análise |
| `ADMIN_USER` | `passuser` | Usuário da edição da fórmula e das aplicações no cluster |
| `ADMIN_SECRET` | `resource-advisor-admin` | Secret (dentro do cluster) onde a senha gerada fica guardada |
| `ADMIN_FILE` | vazio | Fora do cluster: arquivo JSON onde a senha gerada fica guardada |
| `FORMULA_FILE` | vazio | Arquivo JSON onde a fórmula editada é gravada. Sem ele, a edição vale só até o reinício |
| `ALLOW_CLUSTER_CHANGES` | `false` | `true` habilita os botões que escrevem no cluster (exige a senha de administrador e as permissões de `k8s/rbac.yaml`) |
| `PROMETHEUS_TIMEOUT_SECONDS` / `PROMETHEUS_MAX_CONCURRENCY` | `20` / `4` | Limites de tempo e de concorrência das consultas |
| `EXCLUDED_NAMESPACES` | `kube-system,kube-public,kube-node-lease` | Namespaces ignorados |
| `CPU_FLOOR_MILLICORES` / `MEMORY_FLOOR_MI` | `100` / `32` | Pisos das sugestões de request de CPU e de request de memória |
| `CPU_LIMIT_FLOOR_MILLICORES` | `250` | Piso do limit de CPU sugerido. Mínimo fixo: a variável só pode elevá-lo |
| Mínimos de CPU | request `100m`, limit `250m` | Impostos no código: valores menores na configuração são ignorados |

## Endpoints

| Método | Rota | Uso |
|---|---|---|
| GET | `/api/health/live` | liveness |
| GET | `/api/health/ready` | readiness: 200 se o Prometheus responde ou há resultado anterior; 503 caso contrário |
| GET | `/api/overview` | cartões por namespace, janela, qualidade dos dados |
| GET | `/api/namespaces` | lista de namespaces com resumo |
| GET | `/api/nodes` | workers e control plane: alocável, requests e limits por node (% do alocável), livre para agendar, desbalanceamento entre workers |
| GET | `/api/nodes/{name}` | containers agendados no node, com request e limit de CPU e memória |
| GET | `/api/namespaces/{ns}?q=&status=&resource=&sort=` | workloads filtrados, totais de capacidade |
| GET | `/api/namespaces/{ns}/workloads/{kind}/{name}` | detalhe: containers, itens, réplicas, histórico de configuração, séries para os gráficos, YAML |
| GET | `/api/namespaces/{ns}/export.csv?q=&status=&resource=&sort=` | CSV com os filtros aplicados (separador `;` e BOM, para o Excel em pt-BR) |
| POST | `/api/analysis/refresh` | força um novo cálculo |
| POST | `/api/namespaces/{ns}/workloads/{kind}/{name}/apply` | aplica a sugestão de um container (`{"container", "target": "workload" \| "pods"}`); exige usuário e senha (HTTP Basic) e `ALLOW_CLUSTER_CHANGES=true` |
| GET | `/api/formula` | parâmetros da fórmula vigente e os textos de método |
| PUT | `/api/formula` | altera a fórmula (exige usuário e senha, HTTP Basic); valida, grava e recalcula |
| GET | `/metrics` | métricas no formato do Prometheus (veja [Métricas expostas](#métricas-expostas-metrics)); só no Service do back-end |

Status de filtro aceitos: `desvio`, `adequado`, `pendente`, `subdimensionado`, `superdimensionado`,
`sem_configuracao`, `dados_insuficientes`. `sort`: `ajuste`, `pressao`, `nome`.

Falha do Prometheus: se houver um resultado anterior, a API responde com `meta.stale = true`, o motivo em `meta.error` e a
hora da última coleta bem-sucedida. A interface mostra um aviso. Nova tentativa a cada 30 s.

## Métricas expostas (/metrics)

O back-end publica o resultado da análise em `GET /metrics` (porta 8080 do Service `resource-advisor-backend`).
O endpoint não fica exposto pelo front-end. As métricas usam o mesmo cache da API, então o scrape não gera consultas
extras ao Prometheus analisado. Unidades: CPU em cores, memória em bytes, proporções de 0 a 1 e tempo em segundos.
Todas começam com `resource_advisor_`.

| Grupo | Métricas principais |
|---|---|
| Saúde da coleta | `analysis_up`, `analysis_stale`, `analysis_last_success_timestamp_seconds`, `analysis_window_seconds`, `analysis_available_window_seconds`, `analysis_partial_window`, `nodes_up`, `nodes_stale` |
| Totais | `workloads{status}`, `recommendations{resource,type,status}`, `containers_high_throttling`, `containers_oom_killed`, `workloads_partial_window`, `workloads_low_sample`, `items_insufficient_data`, `items_without_config` |
| Por namespace | `namespace_workloads{namespace,status}`, `namespace_requests_reclaimable{namespace,resource}`, `namespace_requests_missing{namespace,resource}` |
| Por workload | `workload_status{namespace,kind,workload,status}` (1 no status vigente), `workload_replicas`, `workload_window_used_seconds` |
| Por container e item | `recommendation_status{…,container,resource,type,status}`, `resource_current`, `resource_suggested`, `resource_usage_reference`, `resource_adjustment`, `container_cpu_throttling_ratio`, `container_oom_events`, `container_restarts`, `container_coverage_ratio` |
| Nodes | `nodes{status}` (ok, atencao, sobrecarregado), `nodes_overprovisioned`, `node_status{node,role,status}`, `node_overprovisioned`, `node_requests_ratio{node,role,resource}`, `node_limits_ratio`, `node_allocatable`, `node_requests`, `node_limits`, `node_ready`, `node_unschedulable`, `node_pods`, `cluster_requests_ratio{resource}` |
| Limiares | `throttling_threshold_ratio`, `node_requests_high_threshold_ratio` (0,85), `node_requests_low_threshold_ratio` (0,30) |

Node **superdimensionado (ocioso)**: worker pronto, sem cordon, com requests de CPU e de memória abaixo de 30% do alocável.

Exemplos de PromQL:

```promql
# workloads com algum item sub ou superdimensionado
resource_advisor_workload_status{status="desvio"} == 1
# containers com throttling acima do limiar
resource_advisor_container_cpu_throttling_ratio >= scalar(resource_advisor_throttling_threshold_ratio)
# nodes ociosos
resource_advisor_node_overprovisioned == 1
```

O dashboard do Grafana está em [monitoring/grafana/dashboards/resource-advisor.json](monitoring/grafana/dashboards/resource-advisor.json)
(importável em qualquer Grafana, com seletor de datasource e de namespace). Para detalhar um namespace, use
[resource-advisor-namespace.json](monitoring/grafana/dashboards/resource-advisor-namespace.json): filtros de namespace, workload e
container, todos os itens (atual, referência, sugerido e ajuste), sinais por container e a evolução de atual × sugerido no
tempo, útil para ver o efeito de uma sugestão aplicada. Para o Prometheus do cluster coletar as métricas,
use o [k8s/servicemonitor.yaml](k8s/servicemonitor.yaml) (Prometheus Operator / Rancher Monitoring), já incluído no `kustomization.yaml`.
Ele usa `honorLabels: true`: as métricas trazem as labels `namespace` e `container` dos workloads analisados, e sem essa opção
o Prometheus as substitui pelas do próprio back-end (renomeando as originais para `exported_namespace`/`exported_container`).
Com outro Prometheus, configure `honor_labels: true` no job de scrape.

## Fórmula editável (página Fórmula)

A aba **Fórmula** permite alterar os parâmetros usados em todos os cálculos: janela de análise, percentil do consumo
de referência (request), percentil do pico de CPU e de memória (limit), margens do request e do limit, e a tolerância
de "adequado". Ao salvar, o back-end valida os valores, grava o arquivo `FORMULA_FILE`, descarta o resultado anterior
e recalcula. Os textos de "Método" e "Justificativa" passam a usar a fórmula nova.

- A alteração exige usuário e senha de administrador (HTTP Basic). A leitura é pública, como o restante da API.
- **Senha gerada no primeiro boot.** O back-end cria a senha (usuário `passuser`) e a guarda no Secret
  `resource-advisor-admin`. Nos boots seguintes, o Secret existente é reutilizado. Para ler a senha:
  `kubectl -n resource-advisor get secret resource-advisor-admin -o jsonpath='{.data.password}' | base64 -d`.
  Para trocar, apague o Secret e reinicie o back-end. A senha nunca vai para o log.
- A senha viaja em HTTP Basic. Exponha a interface só por HTTPS (ingress com TLS) ou port-forward local.
- Não há edição de expressão livre: só os parâmetros acima. Um avaliador de expressões seria um próximo passo.
- No Kubernetes, crie o Secret `resource-advisor-admin` (veja `k8s/backend-secret.example.yaml`). O volume
  `resource-advisor-formula` (`k8s/formula-pvc.yaml`) guarda `formula.json` e sobrevive a reinícios.

## Aplicar no cluster

Com `ALLOW_CLUSTER_CHANGES=true`, o bloco "Trecho YAML para revisão" de cada container tem dois botões, separados de propósito:

- **Aplicar no Deployment (ou StatefulSet/DaemonSet):** faz patch no template com os `requests` e `limits` sugeridos.
  É persistente e reinicia as réplicas (rolling update). É a opção que vale para o próximo deploy.
- **Aplicar resize nos pods:** faz `kubectl patch --subresource=resize` em cada réplica ativa do container.
  Não altera o template, então some quando o pod é recriado. Exige in-place pod resize no cluster.

O plano sai sempre da análise atual, não do navegador: a requisição só informa o container e o alvo. Antes de confirmar,
o diálogo mostra o valor atual e o novo, e pede usuário e senha de administrador. Reduzir o limit de memória abaixo do uso
atual pode causar OOMKill: confira o histórico antes de aplicar.

Depois de aplicar, a tela não espera o `CACHE_TTL_SECONDS`: por 3 minutos o back-end reconsulta só o namespace do
workload a cada 15 s, e a tela se atualiza sozinha assim que os valores atuais batem com os aplicados. O atraso que sobra é
o do kube-state-metrics publicar o novo request/limit (o intervalo de scrape dele, em geral 30 a 60 s) e, no patch do
workload, o tempo do rolling update. Durante o rollout, o valor "Atual" vem do pod mais novo.

Throttling de CPU e OOMKilled continuam pesando enquanto estiverem dentro da janela de análise: um limit recém-aumentado
pode seguir "Subdimensionado" por esses sinais até os eventos antigos saírem da janela.

Com a flag em `false` (padrão), os botões não aparecem e a API responde 403 para a escrita.

## Validação local

Para testar sem cluster, use `make up` e `make check` (veja [LOCAL.md](LOCAL.md)). Ele sobe um Prometheus falso com cenários conhecidos.

## Instalação

```bash
# imagens
docker build -t resource-advisor-backend:0.1.0 backend/
docker build -t resource-advisor-frontend:0.1.0 frontend/
# envie as imagens ao registry da equipe e ajuste as tags em k8s/kustomization.yaml

# namespace, Secret (somente se o Prometheus exigir autenticação) e aplicação
kubectl create namespace resource-advisor
kubectl -n resource-advisor create secret generic resource-advisor-prometheus --from-literal=bearer-token="$TOKEN"
# edite PROMETHEUS_URL em k8s/backend.yaml antes de aplicar
kubectl apply -k k8s/

# acesso local
kubectl -n resource-advisor port-forward svc/resource-advisor-frontend 8080:80
# abra http://localhost:8080
```

Testes do back-end (sem cluster):

```bash
cd backend && python3 -m unittest discover -s tests -t .
```

## Limitações conhecidas

- **Não validado contra um cluster ou Prometheus reais.** Os testes usam um Prometheus simulado, que responde às mesmas
  consultas. A validação T01 e T07 (comparar com consultas diretas em dois namespaces) ainda precisa ser feita no ambiente.
- **Interface testada só em Chromium headless.** As telas e o fluxo da fórmula foram executados, mas não em outros navegadores.
- **Escrita no cluster desligada por padrão.** Ligue só com `ALLOW_CLUSTER_CHANGES=true` e o RBAC de `k8s/rbac.yaml`.
  O ClusterRole cobre todos os namespaces; para restringir, use RoleBindings por namespace.
- **Autorização por namespace não implementada.** O enunciado a condiciona a restrições de acesso entre equipes; hoje a API
  expõe todos os namespaces que não estão em `EXCLUDED_NAMESPACES`.
- **Percentis sobre o passo da consulta.** As séries de CPU têm a resolução do passo (15 ou 30 min). Picos curtos de CPU podem
  ser suavizados. A memória usa máximo por passo, então os picos são preservados.
- **Cobertura.** É a fração dos passos da janela em que ao menos um pod do container tem amostra. Recriações de pods não
  reduzem a cobertura; lacunas e workloads recentes reduzem.
- **OOMKilled é evidência, não contagem.** A métrica `last_terminated_reason` indica o motivo mais recente, por passo. Não conta cada evento.
- **Resolução de controladores.** CronJob aparece como Job. ReplicaSet órfão cai para o nome do Deployment, removendo o sufixo de hash.
- **Cache em memória e análise síncrona.** Use uma única réplica do back-end. Requisições simultâneas esperam a mesma análise.
- **Totais respeitam os filtros.** Itens sem configuração não entram nos totais de capacidade.
- **Retenção.** Se `storageRetention` não puder ser lido, a interface mostra "não identificada" e não marca insuficiência.
