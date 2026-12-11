"""
Núcleo de análise: transforma os registros brutos (solda + girador) em ciclos,
etapas, arco, paradas, pausas e resumo por turno.

É usado pelo dashboard (JSON para a tela) e pelo job de persistência
(`persistir.py`, Postgres). Como os dois chamam as mesmas funções, os números
gravados no banco nunca divergem do que o dashboard mostra.

Todos os tempos "produtivos" consideram só a jornada (turnos, sem feriados,
fins de semana, almoço/janta e sem o período de ciclos descartados).
"""
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from config import TZ_LOCAL
from dados import ler_jsonl, parse_iso_utc
from girador import angulo_girador_registro, detectar_ciclos_por_ancora, resumir_girador
from influx_client import consultar_tabelas_influx
from periodos import IndiceArco, Jornada, intervalos_de_arco, subtrair_intervalos, uniao_de_arcos

BASE_DIR = Path(__file__).resolve().parent

# Janela de análise por dia produtivo: 06:30 até 02:00 do dia seguinte
# (o 2º turno de segunda a quinta termina às 01:40).
INICIO_DIA_PRODUTIVO = time(6, 30)
FIM_DIA_PRODUTIVO = time(2, 0)


# ---------------------------------------------------------------------
# Entrada de dados
# ---------------------------------------------------------------------
def janela_do_periodo(dia_inicio, dia_fim):
    """(início, fim) da janela de análise para os dias produtivos [dia_inicio, dia_fim]."""
    return (
        datetime.combine(dia_inicio, INICIO_DIA_PRODUTIVO, tzinfo=TZ_LOCAL),
        datetime.combine(dia_fim + timedelta(days=1), FIM_DIA_PRODUTIVO, tzinfo=TZ_LOCAL),
    )


def carregar_registros(janela_inicio, janela_fim, mock_dir=None):
    """Lê (soldagem, girador) do InfluxDB, ou de arquivos JSONL se `mock_dir` for informado."""
    if mock_dir:
        pasta = Path(mock_dir)
        if not pasta.is_absolute():
            pasta = BASE_DIR / pasta
        return ler_jsonl(pasta / "soldagem.txt"), ler_jsonl(pasta / "posicao_girador.txt")

    token = os.getenv("INFLUX_TOKEN")
    if not token:
        raise RuntimeError("INFLUX_TOKEN não definido no ambiente/.env.")
    url = os.getenv("INFLUX_URL", "http://10.20.0.239:8181")
    banco = os.getenv("INFLUX_DB", "manufatura")
    # Margem igual à usada na detecção de ciclos (-6h / +2h).
    return consultar_tabelas_influx(
        url, banco, token,
        janela_inicio - timedelta(hours=6),
        janela_fim + timedelta(hours=2),
    )


# ---------------------------------------------------------------------
# Análise
# ---------------------------------------------------------------------
@dataclass
class Analise:
    dia_inicio: date
    dia_fim: date
    janela_inicio: datetime
    janela_fim: datetime
    agora: datetime
    referencia: datetime   # min(janela_fim, agora): fim de referência p/ o que ainda está aberto
    jornada: Jornada
    indices_arco: dict     # {máquina: IndiceArco}
    ciclos: list           # ciclos mantidos (dicts do detector), em ordem cronológica
    descartados: list      # ciclos descartados por duração anormal (dicts do detector)
    excluidos: list        # [(ini, fim)] períodos dos ciclos descartados (saem dos totais)
    estados: list          # estados do girador já sem ruído: [{"dt", "angulo"}]
    lacunas_girador: list  # [(ini, fim, segundos)] sem leitura do girador
    retrabalhos: list      # [{"inicio", "fim", "posicoes"}] laterais soldadas sem solda plana antes

    def fim_efetivo(self, ciclo):
        return ciclo["fim_ciclo"] or self.referencia


def analisar_periodo(reg_soldagem, reg_girador, dia_inicio, dia_fim, agora=None):
    """Executa toda a análise dos dias produtivos [dia_inicio, dia_fim]."""
    janela_inicio, janela_fim = janela_do_periodo(dia_inicio, dia_fim)
    agora = agora or datetime.now(TZ_LOCAL)

    arcos = intervalos_de_arco(reg_soldagem)
    jornada = Jornada(dia_inicio, dia_fim, arcos, agora)
    indices_arco = {maq: IndiceArco(ivs) for maq, ivs in arcos.items()}

    descartados, estados, retrabalhos = [], [], []
    ciclos = detectar_ciclos_por_ancora(
        reg_girador, janela_inicio, janela_fim,
        arcos=uniao_de_arcos(arcos), descartados=descartados, estados_saida=estados,
        retrabalhos=retrabalhos,
    )
    referencia = min(janela_fim, agora)
    # Ciclos acima do limite de duração (falha do sensor): o período deles sai dos totais.
    excluidos = [(c["inicio_ciclo"], c["fim_ciclo"] or referencia) for c in descartados]
    _, _, lacunas_girador, _ = resumir_girador(reg_girador, janela_inicio, janela_fim)

    return Analise(
        dia_inicio=dia_inicio, dia_fim=dia_fim,
        janela_inicio=janela_inicio, janela_fim=janela_fim,
        agora=agora, referencia=referencia,
        jornada=jornada, indices_arco=indices_arco,
        ciclos=ciclos, descartados=descartados, excluidos=excluidos,
        estados=estados, lacunas_girador=lacunas_girador, retrabalhos=retrabalhos,
    )


def arco_em_janela(indices_arco, jornada, ini, fim):
    """{máquina: {"arco_s", "corrente_A"}} dentro da jornada produtiva entre `ini` e `fim`."""
    trechos = jornada.trechos_ts(ini, fim) if fim > ini else []
    resultado = {}
    for maq, indice in indices_arco.items():
        arco_s, corrente = indice.arco_em(trechos)
        resultado[maq] = {"arco_s": arco_s, "corrente_A": corrente}
    return resultado


def arco_por_turno(a):
    """Arco de TODO o turno: {(dia, turno): {"produtivo_s", "arco": {máquina: {...}}}}.

    Base da "% de arco nos turnos". Diferente dos totais de ciclo, aqui entra todo o arco
    nas horas produtivas, inclusive solda fora de ciclo e durante ciclos DESCARTADOS. Por
    isso `produtivo_s` também NÃO desconta o período dos descartados (numerador e
    divisor cobrem as mesmas horas). Turno em andamento vai só até agora.
    """
    horas = a.jornada.disponivel(a.agora)  # sem excluir os descartados
    resultado = {}
    for ini, fim, dia, rotulo in a.jornada.turnos:
        limite = min(fim, a.agora)
        if limite <= ini:
            continue
        resultado[(dia, rotulo)] = {
            "produtivo_s": horas.get((dia, rotulo), 0.0),
            "arco": arco_em_janela(a.indices_arco, a.jornada, ini, limite),
        }
    return resultado


def etapa_estimada(cod, ciclo, etapa):
    """Etapa 10 é sintética (fixa 5 min) e a 60 é limitada a 5 min; etapa
    encerrada à força (fim do ciclo forçado) também não é uma duração real."""
    forcado = bool(ciclo.get("fim_forcado"))
    return cod in (10, 60) or (forcado and etapa["fim"] == ciclo["fim_ciclo"])


def calcular_paradas(a):
    """Tempo ocioso = TODO o tempo produtivo de cada turno sem ciclo e sem retrabalho.

    Inclui o início do turno até o 1º ciclo, os intervalos entre ciclos e o último
    ciclo até o fim do turno (ou até agora, se o turno ainda não acabou). Só conta
    horas de turno, sem almoço/janta; o período de ciclos descartados (falha do
    sensor) não conta como ocioso. Cada período ocioso contíguo vira uma entrada.

    Retorna [{"inicio", "fim", "duracao_s", "dia" (date), "turno",
              "entre": [n_antes | None, n_depois | None],
              "inicio_em": "inicio_turno" | "ciclo" | "descartado" | "retrabalho",
              "fim_em": "fim_turno" | "agora" | "ciclo" | "descartado" | "retrabalho",
              "ciclo_antes_inicio", "ciclo_depois_inicio"}]
    `inicio_em`/`fim_em` dizem o que delimita o período; os ciclos vizinhos são
    identificados pelo início (estável mesmo quando caem em dias diferentes).
    """
    ocupados = [(c["inicio_ciclo"], a.fim_efetivo(c), "ciclo", c) for c in a.ciclos]
    ocupados += [(x, y, "descartado", None) for x, y in a.excluidos]
    ocupados += [(r["inicio"], r["fim"] or a.referencia, "retrabalho", None) for r in a.retrabalhos]
    ocupados.sort(key=lambda o: o[0])

    paradas = []
    for sh_ini, sh_fim, dia, rotulo in a.jornada.turnos:
        limite = min(sh_fim, a.agora)  # turno em andamento: só até agora
        if limite <= sh_ini:
            continue

        def emitir(g_ini, g_fim, antes, depois):
            if g_fim <= g_ini:
                return
            fatias = a.jornada.fatiar(g_ini, g_fim)  # tira almoço/janta
            segundos = sum((fb - fa).total_seconds() for fa, fb, _, _ in fatias)
            if segundos < 1:
                return
            paradas.append({
                "inicio": fatias[0][0], "fim": fatias[-1][1], "duracao_s": segundos,
                "dia": dia, "turno": rotulo,
                "entre": [antes[1]["numero"] if antes[1] else None, depois[1]["numero"] if depois[1] else None],
                "inicio_em": antes[0], "fim_em": depois[0],
                "ciclo_antes_inicio": antes[1]["inicio_ciclo"] if antes[1] else None,
                "ciclo_depois_inicio": depois[1]["inicio_ciclo"] if depois[1] else None,
            })

        cursor, antes = sh_ini, ("inicio_turno", None)
        for o_ini, o_fim, tipo, ciclo in ocupados:
            o_ini, o_fim = max(o_ini, sh_ini), min(o_fim, limite)
            if o_fim <= o_ini:
                continue  # fora deste turno
            if o_ini > cursor:
                emitir(cursor, o_ini, antes, (tipo, ciclo))
            if o_fim > cursor:
                cursor, antes = o_fim, (tipo, ciclo)
        emitir(cursor, limite, antes, ("fim_turno" if limite == sh_fim else "agora", None))
    paradas.sort(key=lambda p: p["inicio"])
    return paradas


# ---------------------------------------------------------------------
# Visões para persistência
# ---------------------------------------------------------------------
def montar_ciclos(a):
    """Ciclos (mantidos e descartados) como dicionários simples, prontos para gravar.

    Cada ciclo traz as etapas com arco por máquina; `arco` é o do ciclo inteiro.
    Ciclos descartados não têm arco nem tempo produtivo (o período sai dos totais).
    """
    resultado = []
    for descartado, lista in ((False, a.ciclos), (True, a.descartados)):
        for c in lista:
            dia, turno = a.jornada.turno_de(c["etapa_30"]["inicio"])
            fim = a.fim_efetivo(c)
            etapas = []
            for cod in (10, 20, 30, 40, 50, 60):
                e = c.get(f"etapa_{cod}")
                if not e:
                    continue
                e_fim = e["fim"]
                etapas.append({
                    "cod": cod,
                    "angulo": e["angulo"],
                    "inicio": e["inicio"],
                    "fim": e_fim,
                    "duracao_s": e["duracao"],
                    "duracao_prod_s": 0.0 if descartado else a.jornada.segundos(e["inicio"], e_fim),
                    "estimada": etapa_estimada(cod, c, e),
                    "retrabalho": bool(e.get("retrabalho")),
                    "inicio_giro": e.get("inicio_giro"),
                    "arco": {} if descartado or not e_fim
                    else arco_em_janela(a.indices_arco, a.jornada, e["inicio"], e_fim),
                })
            resultado.append({
                "numero": c["numero"],
                "descartado": descartado,
                "motivo_descarte": (
                    f"duração acima do limite ({c['duracao_descartada_s'] / 3600:.1f} h)"
                    if descartado else None
                ),
                "dia": dia,
                "turno": turno,
                "inicio": c["inicio_ciclo"],
                "fim": c["fim_ciclo"] if not descartado else fim,
                "status": "Descartado" if descartado else c["status"],
                "fim_forcado": bool(c.get("fim_forcado")),
                "sequencia": c["sequencia"],
                "duracao_s": c["duracao_descartada_s"] if descartado else c["duracao_ciclo"],
                "duracao_prod_s": 0.0 if descartado else a.jornada.segundos(c["inicio_ciclo"], fim),
                "arco": {} if descartado else arco_em_janela(a.indices_arco, a.jornada, c["inicio_ciclo"], fim),
                "etapas": etapas,
            })
    resultado.sort(key=lambda x: x["inicio"])
    return resultado


def montar_retrabalhos(a):
    """Retrabalhos com dia/turno, tempo produtivo e arco por máquina (tela e banco)."""
    resultado = []
    for r in a.retrabalhos:
        fim = r["fim"] or a.referencia
        dia, turno = a.jornada.turno_de(r["inicio"])
        resultado.append({
            "dia": dia, "turno": turno, "inicio": r["inicio"], "fim": fim,
            "em_andamento": r["fim"] is None,
            "posicoes": r["posicoes"],
            "inicio_giro": r["inicio_giro"], "fim_giro": r["fim_giro"],
            "duracao_prod_s": a.jornada.segundos(r["inicio"], fim),
            "arco": arco_em_janela(a.indices_arco, a.jornada, r["inicio"], fim),
        })
    return resultado


def montar_tombos(a, reg_girador):
    """Cada mudança de posição do girador (tombo) nos dias analisados.

    `ruido` = a transição foi descartada pelo filtro de ruído do detector.
    `duracao_s` = tempo até a próxima mudança (None na última leitura).
    """
    leituras = []
    for r in reg_girador:
        try:
            leituras.append((parse_iso_utc(r["time"]).astimezone(TZ_LOCAL), angulo_girador_registro(r)))
        except (KeyError, TypeError, ValueError):
            continue
    leituras.sort(key=lambda x: x[0])

    brutos = []
    for dt, ang in leituras:
        if not brutos or brutos[-1][1] != ang:
            brutos.append((dt, ang))

    validos = {e["dt"] for e in a.estados}
    tombos = []
    for k, (dt, ang) in enumerate(brutos):
        if not (a.janela_inicio <= dt < a.janela_fim):
            continue
        dia, _ = a.jornada.turno_de(dt)
        if not (a.dia_inicio <= dia <= a.dia_fim):
            continue
        prox = brutos[k + 1][0] if k + 1 < len(brutos) else None
        tombos.append({
            "dia": dia, "instante": dt, "angulo": ang,
            "duracao_s": (prox - dt).total_seconds() if prox else None,
            "ruido": dt not in validos,
        })
    return tombos


def resumo_por_turno(a, ciclos, paradas):
    """Totais por (dia, turno) a partir de `montar_ciclos` e `calcular_paradas`.

    Retorna {(dia, turno): {...}} com uma entrada para cada turno da jornada,
    mesmo sem produção. Ciclos "Fora de turno" não entram aqui.
    """
    disponivel = a.jornada.disponivel(a.agora, a.excluidos)
    resumo = {}
    for ini, fim, dia, rotulo in a.jornada.turnos:
        resumo[(dia, rotulo)] = {
            "dia": dia, "turno": rotulo, "inicio": ini, "fim": fim,
            "produtivo_s": disponivel.get((dia, rotulo), 0.0),
            "vigas_concluidas": 0, "ciclos_total": 0, "ciclos_descartados": 0,
            "tempo_em_ciclo_s": 0.0, "ocioso_s": 0.0, "retrabalho_s": 0.0, "arco": {},
        }
    for c in ciclos:
        r = resumo.get((c["dia"], c["turno"]))
        if not r:
            continue
        if c["descartado"]:
            r["ciclos_descartados"] += 1
            continue
        r["ciclos_total"] += 1
        if c["status"] == "Completo":
            r["vigas_concluidas"] += 1
        r["tempo_em_ciclo_s"] += c["duracao_prod_s"]
        for maq, v in c["arco"].items():
            acc = r["arco"].setdefault(maq, {"arco_s": 0.0, "ampere_s": 0.0})
            acc["arco_s"] += v["arco_s"] or 0.0
            acc["ampere_s"] += (v["corrente_A"] or 0.0) * (v["arco_s"] or 0.0)
    for p in paradas:
        r = resumo.get((p["dia"], p["turno"]))
        if r:
            r["ocioso_s"] += p["duracao_s"]
    for w in montar_retrabalhos(a):
        r = resumo.get((w["dia"], w["turno"]))
        if r:
            r["retrabalho_s"] += w["duracao_prod_s"]
    turnos_arco = arco_por_turno(a)
    for chave, r in resumo.items():
        total = turnos_arco.get(chave, {"produtivo_s": 0.0, "arco": {}})
        r["produtivo_total_s"] = total["produtivo_s"]  # inclui o período de ciclos descartados
        r["arco_turno"] = total["arco"]
    for r in resumo.values():
        r["ocupacao_pct"] = (
            min(100.0, r["tempo_em_ciclo_s"] / r["produtivo_s"] * 100.0) if r["produtivo_s"] else None
        )
        for maq, acc in r["arco"].items():
            acc["corrente_A"] = acc["ampere_s"] / acc["arco_s"] if acc["arco_s"] else None
            del acc["ampere_s"]
    return resumo
