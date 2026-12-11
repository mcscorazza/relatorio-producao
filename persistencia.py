"""
Camada de banco do histórico por turno (PostgreSQL).

Conexão por variáveis de ambiente (.env): PG_HOST (padrão 127.0.0.1), PG_PORT (5432),
PG_DB, PG_USER, PG_PASSWORD.

`gravar_dia` é idempotente: apaga tudo do dia e regrava na mesma transação,
então reprocessar um dia nunca duplica linhas.
"""
import os
from pathlib import Path

import psycopg

SCHEMA = Path(__file__).resolve().parent / "sql" / "schema.sql"


def conectar():
    """Abre a conexão (sem autocommit: quem chama controla a transação)."""
    faltando = [v for v in ("PG_DB", "PG_USER") if not os.getenv(v)]
    if faltando:
        raise RuntimeError(f"Variáveis do Postgres ausentes no ambiente/.env: {', '.join(faltando)}.")
    return psycopg.connect(
        host=os.getenv("PG_HOST", "127.0.0.1"),
        port=int(os.getenv("PG_PORT", "5432")),
        dbname=os.environ["PG_DB"],
        user=os.environ["PG_USER"],
        password=os.getenv("PG_PASSWORD") or None,
        connect_timeout=10,
    )


def aplicar_schema(conn):
    """Cria as tabelas (se ainda não existirem)."""
    with conn.cursor() as cur:
        cur.execute(SCHEMA.read_text(encoding="utf-8"))


def _arcos(cur, sql, chave, arco):
    for maq, v in arco.items():
        cur.execute(sql, (chave, maq, v["arco_s"] or 0.0, v["corrente_A"]))


def _arcos_turno(cur, turno_id, nos_ciclos, no_turno):
    """turno_arco: arco dentro dos ciclos (arco_s) e em todo o turno (arco_turno_s)."""
    for maq in sorted(set(nos_ciclos) | set(no_turno)):
        c, t = nos_ciclos.get(maq, {}), no_turno.get(maq, {})
        cur.execute(
            """INSERT INTO turno_arco (turno_id, maquina, arco_s, corrente_a, arco_turno_s, corrente_turno_a)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (turno_id, maq, c.get("arco_s") or 0.0, c.get("corrente_A"),
             t.get("arco_s") or 0.0, t.get("corrente_A")),
        )


def gravar_dia(cur, dia, resumos, pausas, ciclos, tombos, regra_versao, origem_pausa, retrabalhos=()):
    """Apaga e regrava todo o histórico de um dia produtivo. Retorna as contagens gravadas.

    resumos: lista de analise.resumo_por_turno(...).values() do dia
    pausas:  [(inicio, fim, dia, nome)] da jornada
    ciclos:  analise.montar_ciclos(...) do dia
    tombos:  analise.montar_tombos(...) do dia
    (As paradas são gravadas depois, por `gravar_paradas`, quando todos os ciclos do bloco já existem.)
    origem_pausa: função (nome, inicio) -> 'padrao' | 'inferida'
    """
    # Ordem importa: turno_dia leva junto (cascata) turno_arco, pausa e parada.
    cur.execute("DELETE FROM turno_dia WHERE dia = %s", (dia,))
    cur.execute("DELETE FROM ciclo WHERE dia = %s", (dia,))          # cascata: etapas e arcos
    cur.execute("DELETE FROM girador_tombo WHERE dia = %s", (dia,))
    cur.execute("DELETE FROM retrabalho WHERE dia = %s", (dia,))     # cascata: arcos

    n = {"turnos": 0, "ciclos": 0, "etapas": 0, "tombos": 0, "pausas": 0}

    # --- turnos ---------------------------------------------------------------
    turno_id = {}
    for r in sorted(resumos, key=lambda x: x["inicio"]):
        cur.execute(
            """INSERT INTO turno_dia (dia, turno, inicio, fim, produtivo_s, vigas_concluidas, ciclos_total,
                                      ciclos_descartados, tempo_em_ciclo_s, ocioso_s, ocupacao_pct, regra_versao,
                                      produtivo_total_s, retrabalho_s)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (r["dia"], r["turno"], r["inicio"], r["fim"], r["produtivo_s"], r["vigas_concluidas"],
             r["ciclos_total"], r["ciclos_descartados"], r["tempo_em_ciclo_s"], r["ocioso_s"],
             r["ocupacao_pct"], regra_versao, r["produtivo_total_s"], r["retrabalho_s"]),
        )
        turno_id[r["turno"]] = cur.fetchone()[0]
        _arcos_turno(cur, turno_id[r["turno"]], r["arco"], r["arco_turno"])
        n["turnos"] += 1
    limites = [(r["inicio"], r["fim"], r["turno"]) for r in resumos]

    # --- pausas (almoço/janta), ligadas ao turno que as contém ------------------
    for p_ini, p_fim, _, nome in pausas:
        tid = next((turno_id[t] for i, f, t in limites if i <= p_ini < f), None)
        cur.execute(
            "INSERT INTO pausa (turno_id, dia, nome, inicio, fim, origem) VALUES (%s,%s,%s,%s,%s,%s)",
            (tid, dia, nome, p_ini, p_fim, origem_pausa(nome, p_ini)),
        )
        n["pausas"] += 1

    # --- ciclos, etapas e arcos -----------------------------------------------
    for c in ciclos:
        cur.execute(
            """INSERT INTO ciclo (dia, turno, numero, inicio, fim, status, fim_forcado, sequencia, duracao_s,
                                  duracao_prod_s, descartado, motivo_descarte, regra_versao)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (c["dia"], c["turno"], c["numero"], c["inicio"], c["fim"], c["status"], c["fim_forcado"],
             c["sequencia"], c["duracao_s"], c["duracao_prod_s"], c["descartado"], c["motivo_descarte"],
             regra_versao),
        )
        cid = cur.fetchone()[0]
        _arcos(cur, "INSERT INTO ciclo_arco (ciclo_id, maquina, arco_s, corrente_a) VALUES (%s,%s,%s,%s)",
               cid, c["arco"])
        n["ciclos"] += 1
        for e in c["etapas"]:
            cur.execute(
                """INSERT INTO ciclo_etapa (ciclo_id, cod, angulo, inicio, fim, duracao_s, duracao_prod_s,
                                            estimada, retrabalho, inicio_giro)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (cid, e["cod"], e["angulo"], e["inicio"], e["fim"], e["duracao_s"], e["duracao_prod_s"],
                 e["estimada"], e["retrabalho"], e["inicio_giro"]),
            )
            _arcos(cur, "INSERT INTO etapa_arco (etapa_id, maquina, arco_s, corrente_a) VALUES (%s,%s,%s,%s)",
                   cur.fetchone()[0], e["arco"])
            n["etapas"] += 1

    # --- retrabalhos (não são vigas) -------------------------------------------
    for w in retrabalhos:
        tid = turno_id.get(w["turno"])
        cur.execute(
            """INSERT INTO retrabalho (turno_id, dia, turno, inicio, fim, posicoes, duracao_prod_s, regra_versao,
                                       inicio_giro, fim_giro)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (tid, w["dia"], w["turno"], w["inicio"], w["fim"], "→".join(f"{p}°" for p in w["posicoes"]),
             w["duracao_prod_s"], regra_versao, w["inicio_giro"], w["fim_giro"]),
        )
        _arcos(cur, "INSERT INTO retrabalho_arco (retrabalho_id, maquina, arco_s, corrente_a) VALUES (%s,%s,%s,%s)",
               cur.fetchone()[0], w["arco"])
        n["retrabalhos"] = n.get("retrabalhos", 0) + 1

    # --- tombos do girador --------------------------------------------------------
    for t in tombos:
        cur.execute(
            """INSERT INTO girador_tombo (dia, instante, angulo, duracao_s, ruido) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (instante) DO UPDATE SET dia = EXCLUDED.dia, angulo = EXCLUDED.angulo,
                    duracao_s = EXCLUDED.duracao_s, ruido = EXCLUDED.ruido""",
            (t["dia"], t["instante"], t["angulo"], t["duracao_s"], t["ruido"]),
        )
        n["tombos"] += 1
    return n


def gravar_paradas(cur, paradas):
    """Grava o tempo ocioso (todo o tempo de turno sem ciclo). Roda DEPOIS de gravar_dia de todos os dias do bloco, porque uma
    parada pode ligar um ciclo de um dia ao do dia seguinte (os ciclos são achados pelo início)."""
    def ciclo_id(inicio):
        if inicio is None:  # o período é delimitado pela borda do turno, não por um ciclo
            return None
        cur.execute("SELECT id FROM ciclo WHERE inicio = %s AND NOT descartado LIMIT 1", (inicio,))
        linha = cur.fetchone()
        return linha[0] if linha else None

    for p in paradas:
        cur.execute("SELECT id FROM turno_dia WHERE dia = %s AND turno = %s", (p["dia"], p["turno"]))
        linha = cur.fetchone()
        cur.execute(
            """INSERT INTO parada (turno_id, dia, turno, inicio, fim, duracao_prod_s, ciclo_anterior_id,
                                   ciclo_seguinte_id, limite_inicio, limite_fim)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (linha[0] if linha else None, p["dia"], p["turno"], p["inicio"], p["fim"], p["duracao_s"],
             ciclo_id(p["ciclo_antes_inicio"]), ciclo_id(p["ciclo_depois_inicio"]),
             p["inicio_em"], p["fim_em"]),
        )
    return len(paradas)


def registrar_execucao(cur, iniciado_em, dia_inicio, dia_fim, status, contagens, detalhe, regra_versao, versao_codigo):
    cur.execute(
        """INSERT INTO execucao_etl (iniciado_em, finalizado_em, dia_inicio, dia_fim, status, turnos, ciclos,
                                     etapas, paradas, tombos, detalhe, regra_versao, versao_codigo)
           VALUES (%s, now(), %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (iniciado_em, dia_inicio, dia_fim, status, contagens.get("turnos"), contagens.get("ciclos"),
         contagens.get("etapas"), contagens.get("paradas"), contagens.get("tombos"), detalhe,
         regra_versao, versao_codigo),
    )
