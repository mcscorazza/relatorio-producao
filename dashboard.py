"""
Dashboard gerencial (Blueprint Flask).

Módulo independente: a análise (ciclos, etapas, arco, paradas, jornada) vem de
`analise.py`, o mesmo núcleo usado pelo job de persistência (`persistir.py`);
aqui só se carrega os dados e se monta o JSON da tela.

Todos os tempos (duração de ciclo/etapa, ociosidade, arco, lacunas) consideram
apenas a JORNADA PRODUTIVA: dentro dos turnos e fora das pausas de almoço e
janta (ver periodos.py). Noites, finais de semana e refeições são descartados.

Rotas:
  GET /dashboard            -> página (templates/dashboard.html)
  GET /dashboard/api/dados  -> JSON com ciclos, etapas, arco, paradas

Desenvolvimento sem InfluxDB: defina DASHBOARD_MOCK_DIR apontando para uma
pasta com soldagem.txt e posicao_girador.txt (JSONL), ex.: DASHBOARD_MOCK_DIR=mock
"""
import logging
import os
import threading
import time as _time
from datetime import date, datetime, timedelta

from flask import Blueprint, jsonify, render_template, request

from analise import (
    INICIO_DIA_PRODUTIVO, analisar_periodo, arco_em_janela, arco_por_turno, calcular_paradas,
    carregar_registros, etapa_estimada, janela_do_periodo, montar_retrabalhos,
)
from config import DURACAO_MAXIMA_CICLO_S, TZ_LOCAL
from turnos import feriado

log = logging.getLogger(__name__)
bp = Blueprint("dashboard", __name__)

MAX_DIAS = 31
CACHE_TTL_S = 60

NOMES_ETAPAS = {
    10: "Posicionamento (início)",
    20: "Solda plana da emenda",
    30: "Solda vertical 1 + nervuras",
    40: "Solda vertical 2 + nervuras",
    50: "Limpeza",
    60: "Finalização (viga pronta)",
}

_cache = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------
def _iso(dt):
    return dt.astimezone(TZ_LOCAL).isoformat() if dt else None


def _serializar_ciclo(c, a):
    jornada = a.jornada
    dia, turno = jornada.turno_de(c["etapa_30"]["inicio"])
    forcado = bool(c.get("fim_forcado"))

    etapas = []
    for cod in (10, 20, 30, 40, 50, 60):
        e = c.get(f"etapa_{cod}")
        if not e:
            etapas.append({"cod": cod, "nome": NOMES_ETAPAS[cod], "presente": False})
            continue
        etapas.append({
            "cod": cod,
            "nome": NOMES_ETAPAS[cod],
            "presente": True,
            "angulo": e["angulo"],
            "inicio": _iso(e["inicio"]),
            "fim": _iso(e["fim"]),
            "duracao_s": e["duracao"],
            "duracao_prod_s": jornada.segundos(e["inicio"], e["fim"]),
            "retrabalho": bool(e.get("retrabalho")),
            "estimada": etapa_estimada(cod, c, e),
        })

    ini, fim = c["inicio_ciclo"], a.fim_efetivo(c)
    return {
        "numero": c["numero"],
        "status": c["status"],
        "forcado": forcado,
        "dia": dia.isoformat(),
        "turno": turno,
        "inicio": _iso(c["inicio_ciclo"]),
        "fim": _iso(c["fim_ciclo"]),
        "duracao_s": c["duracao_ciclo"],
        "duracao_prod_s": jornada.segundos(ini, fim),
        "sequencia": c["sequencia"],
        "etapas": etapas,
        "arco": arco_em_janela(a.indices_arco, jornada, ini, fim),
    }


def _paradas_json(a):
    return [
        {
            "inicio": _iso(p["inicio"]),
            "fim": _iso(p["fim"]),
            "duracao_s": p["duracao_s"],
            "dia": p["dia"].isoformat(),
            "turno": p["turno"],
            "entre": p["entre"],
            "inicio_em": p["inicio_em"],
            "fim_em": p["fim_em"],
        }
        for p in calcular_paradas(a)
    ]


# ---------------------------------------------------------------------
# Cálculo principal
# ---------------------------------------------------------------------
def calcular_dashboard(dia_inicio, dia_fim):
    janela_inicio, janela_fim = janela_do_periodo(dia_inicio, dia_fim)
    reg_soldagem, reg_girador = carregar_registros(
        janela_inicio, janela_fim, mock_dir=os.getenv("DASHBOARD_MOCK_DIR")
    )
    a = analisar_periodo(reg_soldagem, reg_girador, dia_inicio, dia_fim)
    jornada = a.jornada

    descartados = [
        {
            "inicio": _iso(c["inicio_ciclo"]),
            "fim": _iso(c["fim_ciclo"] or a.referencia),
            "em_andamento": c["fim_ciclo"] is None,
            "duracao_s": c["duracao_descartada_s"],
        }
        for c in a.descartados
    ]
    ciclos_json = [_serializar_ciclo(c, a) for c in a.ciclos]

    # Lacunas de dados (sensor/rede): só as que caem dentro da jornada produtiva.
    lacunas = []
    for x, y, _ in a.lacunas_girador:
        prod = jornada.segundos(x, y)
        if prod >= 1:
            lacunas.append({"fonte": "Girador", "inicio": _iso(x), "fim": _iso(y), "duracao_s": prod})
    for (e_ini, e_fim), d in zip(a.excluidos, descartados):
        prod = jornada.segundos(e_ini, e_fim)
        if prod >= 1:
            lacunas.append({
                "fonte": f"Ciclo descartado (> {DURACAO_MAXIMA_CICLO_S // 3600} h)",
                "inicio": d["inicio"], "fim": d["fim"], "duracao_s": prod,
            })
    lacunas.sort(key=lambda x: x["inicio"])

    # Arco total por máquina no período, dentro da jornada produtiva.
    maquinas = arco_em_janela(a.indices_arco, jornada, janela_inicio, a.referencia)

    disponivel = [
        {"dia": d.isoformat(), "turno": t, "produtivo_s": s}
        for (d, t), s in sorted(jornada.disponivel(a.agora, a.excluidos).items())
    ]
    # Laterais soldadas sem solda plana antes: não contam como viga.
    retrabalhos = [
        {**w, "dia": w["dia"].isoformat(), "inicio": _iso(w["inicio"]), "fim": _iso(w["fim"]),
         "inicio_giro": _iso(w["inicio_giro"]), "fim_giro": _iso(w["fim_giro"])}
        for w in montar_retrabalhos(a)
    ]
    # Arco de todo o turno (inclui descartados e solda fora de ciclo) e as horas correspondentes.
    arco_turnos = [
        {"dia": d.isoformat(), "turno": t, "produtivo_s": v["produtivo_s"], "arco": v["arco"]}
        for (d, t), v in sorted(arco_por_turno(a).items())
    ]
    # Feriados em dias úteis do período (para a linha do tempo explicar a ausência de turno).
    feriados = []
    dia = dia_inicio
    while dia <= dia_fim:
        nome = feriado(dia)
        if nome and dia.weekday() < 5:
            feriados.append({"dia": dia.isoformat(), "nome": nome})
        dia += timedelta(days=1)

    turnos = [
        {"dia": d.isoformat(), "turno": r, "inicio": _iso(x), "fim": _iso(y)}
        for x, y, d, r in jornada.turnos
    ]
    pausas = [
        {"dia": d.isoformat(), "nome": n, "inicio": _iso(x), "fim": _iso(y)}
        for x, y, d, n in sorted(jornada.pausas)
    ]

    return {
        "periodo": {
            "inicio": _iso(janela_inicio),
            "fim": _iso(janela_fim),
            "dia_inicio": dia_inicio.isoformat(),
            "dia_fim": dia_fim.isoformat(),
        },
        "gerado_em": _iso(a.agora),
        "ciclos": ciclos_json,
        "paradas": _paradas_json(a),
        "descartados": descartados,
        "limite_ciclo_s": DURACAO_MAXIMA_CICLO_S,
        "lacunas_dados": lacunas,
        "maquinas_periodo": maquinas,
        "disponivel": disponivel,
        "arco_turnos": arco_turnos,
        "retrabalhos": retrabalhos,
        "turnos": turnos,
        "feriados": feriados,
        "pausas": pausas,
    }


# ---------------------------------------------------------------------
# Rotas
# ---------------------------------------------------------------------
@bp.route("/dashboard")
def pagina():
    agora = datetime.now(TZ_LOCAL)
    hoje = agora.date()
    # Antes das 06:30 ainda é o dia produtivo anterior.
    if agora.time() < INICIO_DIA_PRODUTIVO:
        hoje -= timedelta(days=1)
    return render_template("dashboard.html", hoje=hoje.isoformat())


@bp.route("/dashboard/api/dados")
def api_dados():
    try:
        dia_inicio = date.fromisoformat(request.args.get("data_inicio", ""))
        dia_fim = date.fromisoformat(request.args.get("data_fim", ""))
    except ValueError:
        return jsonify(erro="Datas inválidas. Use AAAA-MM-DD."), 400
    if dia_fim < dia_inicio:
        return jsonify(erro="A data final deve ser igual ou posterior à inicial."), 400
    if (dia_fim - dia_inicio).days >= MAX_DIAS:
        return jsonify(erro=f"Período máximo: {MAX_DIAS} dias."), 400

    chave = (dia_inicio, dia_fim)
    agora = _time.monotonic()
    with _cache_lock:
        hit = _cache.get(chave)
        if hit and agora - hit[0] < CACHE_TTL_S:
            return jsonify(hit[1])

    try:
        dados = calcular_dashboard(dia_inicio, dia_fim)
    except RuntimeError as exc:
        log.exception("Falha ao consultar dados do dashboard.")
        return jsonify(erro=str(exc)), 502
    except Exception:
        log.exception("Erro inesperado no dashboard.")
        return jsonify(erro="Erro interno ao calcular o dashboard. Verifique os logs."), 500

    with _cache_lock:
        _cache[chave] = (agora, dados)
        if len(_cache) > 50:
            _cache.pop(next(iter(_cache)))
    return jsonify(dados)
