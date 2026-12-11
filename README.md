# Viga HTT — relatório, dashboard e histórico por turno

| Parte | Arquivo | O que faz |
|---|---|---|
| Relatório HTML | `main.py`, `app.py` (`/`) | Gera o relatório de produção de um período |
| Dashboard | `dashboard.py` (`/dashboard`) | Painel gerencial interativo (ciclos, etapas, arco, ociosidade) |
| Análise (núcleo) | `analise.py`, `girador.py`, `periodos.py`, `turnos.py` | Detecta ciclos/etapas e calcula a jornada produtiva |
| **Histórico no Postgres** | `persistir.py`, `persistencia.py`, `sql/schema.sql` | Job noturno que grava o resultado por turno (o Influx só guarda ~30 dias) |

O dashboard e o job chamam o mesmo `analise.py`, então os números gravados no banco são os mesmos da tela.

## Instalação

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env      # preencha INFLUX_* e PG_*
```

## Histórico por turno no Postgres

### 1. Subir o Postgres (Docker, em um compose **separado** da stack MING)
```bash
cd deploy/postgres
cp .env.example .env          # defina POSTGRES_PASSWORD
docker compose up -d && docker compose ps      # aguarde ficar "healthy"
```
O usuário e o banco (`viga_etl` / `viga`) são criados automaticamente na primeira subida. A porta fica
publicada **só em `127.0.0.1`** (o `persistir.py` roda no host, via cron): não libere a 5432 no Security Group.
Os dados ficam no volume `viga_pgdata` e sobrevivem a `docker compose down` e a reinícios da EC2
(`restart: unless-stopped`). Depois preencha `PG_*` no `.env` da raiz com os mesmos valores
(`PG_HOST=127.0.0.1`).

Dica: se um dia o Grafana da stack MING for ler este banco, não abra porta: crie uma rede
(`docker network create dados`) e ligue os dois compose a ela (veja os comentários no compose).

### 2. Criar as tabelas
```bash
./venv/bin/python persistir.py --init-db
```

### 3. Recuperar o que ainda existe no Influx (FAÇA PRIMEIRO: os dados somem todo dia)
```bash
./venv/bin/python persistir.py --desde 2026-10-14 --ate 2026-11-11      # ~30 dias para trás
```
Roda em blocos de 7 dias. Dias sem nenhuma leitura são pulados e **nunca apagam** o que já estava gravado.

### 4. Agendar (cron)
Veja `deploy/crontab.exemplo`: `30 2 * * *` (depois do fim do 2º turno) + backup diário via `docker exec ... pg_dump`.
O job reprocessa os **2 últimos dias produtivos encerrados** a cada noite; rodar de novo não duplica nada.

### Comandos úteis
```bash
python persistir.py --dry-run                       # calcula e mostra, sem gravar
python persistir.py --dia 2026-11-11                # um dia específico
python persistir.py --mock-dir mock --dia 2026-11-11 --dry-run   # testa com arquivos locais
```
Código de saída ≠ 0 em qualquer erro (o cron avisa por e-mail). Cada execução deixa uma linha em `execucao_etl`.

### O que é gravado

| Tabela | Conteúdo |
|---|---|
| `turno_dia` | Por (dia, turno): vigas concluídas, ciclos, horas disponíveis, tempo em ciclo, ocioso (tempo de turno sem ciclo), ocupação |
| `turno_arco` | Arco e corrente média por máquina no turno |
| `pausa` | Almoço/janta de cada dia (`padrao` ou `inferida` pelos dados de solda) |
| `ciclo` | Cada viga: início/fim, status, sequência do girador, duração bruta e produtiva, se foi descartada |
| `ciclo_etapa` | Início/fim de cada etapa (10–60), se é estimada, se teve retrabalho, horário do giro |
| `etapa_arco` / `ciclo_arco` | Tempo de arco e corrente por máquina, por etapa e por ciclo |
| `parada` | Tempo ocioso: todo o tempo de turno sem ciclo (início do turno → 1º ciclo, entre ciclos, último ciclo → fim do turno), sem almoço/janta |
| `girador_tombo` | Cada mudança de posição do girador, com `ruido = true` nas descartadas pelo filtro |
| `execucao_etl` | Auditoria do job (status, contagens, erro, versão do código) |

Convenções: instantes em `timestamptz` (use `AT TIME ZONE 'America/Sao_Paulo'`); `dia` = dia produtivo
(06:30 até 02:00 do dia seguinte); `*_prod_s` = só tempo produtivo (dentro do turno, sem almoço/janta e sem
ciclos descartados); `duracao_s` = tempo corrido.

### Consultas de exemplo
```sql
-- Vigas por turno e dia
SELECT dia, turno, vigas_concluidas, ocupacao_pct FROM turno_dia ORDER BY dia DESC, inicio;

-- Duração média (min) de cada etapa nos últimos 30 dias
SELECT t.cod, t.nome, round(avg(e.duracao_prod_s) / 60, 1) AS min_medio
FROM ciclo_etapa e JOIN etapa_tipo t USING (cod) JOIN ciclo c ON c.id = e.ciclo_id
WHERE c.dia >= current_date - 30 AND NOT c.descartado AND NOT e.estimada
GROUP BY t.cod, t.nome ORDER BY t.cod;

-- Arco por máquina e por turno (min)
SELECT d.dia, d.turno, a.maquina, round(a.arco_s / 60, 1) AS arco_min
FROM turno_arco a JOIN turno_dia d ON d.id = a.turno_id ORDER BY d.dia DESC, d.inicio;
```

### Limitações a conhecer
- **Só o resultado é guardado, não os dados brutos.** Se a regra de detecção mudar, só dá para recalcular o que
  ainda estiver no Influx (~30 dias). Cada linha traz `regra_versao` (`config.REGRA_VERSAO`): **incremente-a**
  sempre que mudar a lógica em `girador.py`, `periodos.py` ou `turnos.py`.
- O ocioso (`parada`, `ocioso_s`) é **todo o tempo de turno sem ciclo**: do início do turno ao 1º ciclo, entre
  ciclos e do último ciclo ao fim do turno (ou até agora, se o turno ainda não acabou). Um turno sem nenhum
  ciclo fica 100% ocioso. O período de ciclos descartados (falha do sensor) fica de fora.
- Um dia sem nenhuma leitura de solda nem do girador não gera linhas.
- Feriados vêm de `feriados.txt`; mantenha-o atualizado também na EC2.

### Retrabalho
Laterais (90°/270°) com solda quando **não houve solda plana (0°/180°) desde a viga anterior** são tratadas como
**retrabalho**: não contam como viga, não entram no tempo em ciclo nem no ocioso e aparecem em outra cor na
linha do tempo. No banco: tabela `retrabalho` (+ `retrabalho_arco`) e coluna `turno_dia.retrabalho_s`.
Limites: o primeiro trabalho dos dados carregados não pode ser classificado (não há viga anterior para comparar),
e um reparo de um lado só com até 10 min, que volta à mesma posição, é removido pelo filtro de ruído.
O tempo mínimo de arco que conta como "houve solda" é `config.SOLDA_MINIMA_S`.
O retrabalho inclui **10 min antes e 10 min depois** das laterais (entrada e saída da viga no girador,
`config.MARGEM_RETRABALHO_S`), cortados onde encostariam num ciclo ou em outro retrabalho; o movimento real
fica em `retrabalho.inicio_giro/fim_giro`.

### As duas porcentagens de arco
| Medida | Conta | Colunas |
|---|---|---|
| **Nos turnos** (aproveitamento do equipamento) | todo o arco nas horas do turno ÷ essas horas (inclui solda fora de ciclo e ciclos descartados) | `turno_arco.arco_turno_s / turno_dia.produtivo_total_s` |
| **Durante os ciclos** (eficiência do processo) | arco dentro dos ciclos válidos ÷ tempo em ciclo | `turno_arco.arco_s / turno_dia.tempo_em_ciclo_s` |

```sql
SELECT d.dia, a.maquina,
       round(100 * sum(a.arco_turno_s) / nullif(sum(d.produtivo_total_s), 0), 1) AS pct_nos_turnos,
       round(100 * sum(a.arco_s)       / nullif(sum(d.tempo_em_ciclo_s), 0), 1)  AS pct_durante_ciclos
FROM turno_arco a JOIN turno_dia d ON d.id = a.turno_id
GROUP BY d.dia, a.maquina ORDER BY d.dia DESC, a.maquina;
```

> **Depois de atualizar o código na EC2, rode `python persistir.py --init-db`** para criar colunas novas.
> Sem isso o job noturno falha ao gravar.

## Feriados
`feriados.txt` lista os dias sem turno (formato `AAAA-MM-DD descrição`, ou intervalo `A..B`). É relido sozinho.
