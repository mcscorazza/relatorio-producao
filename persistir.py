#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Job noturno: grava no Postgres o histórico por turno (vigas, ciclos, etapas, arco,
tombos do girador, ociosidade, almoço/janta), porque o InfluxDB só guarda ~30 dias.

Uso típico (cron na EC2, depois do fim do 2º turno):
    30 2 * * *  cd /caminho/Viga_HTT && ./venv/bin/python persistir.py >> logs/persistir.log 2>&1

    python persistir.py                       # últimos 2 dias produtivos encerrados (padrão)
    python persistir.py --dia 2026-11-11      # um dia específico
    python persistir.py --desde 2026-10-13 --ate 2026-11-11   # recuperar histórico (backfill)
    python persistir.py --dry-run             # calcula e mostra, sem gravar
    python persistir.py --init-db             # cria as tabelas (sql/schema.sql)
    python persistir.py --mock-dir mock --dia 2026-11-11 --dry-run   # testa com arquivos locais

Cada dia é regravado por inteiro (apaga e insere na mesma transação), então rodar de novo
não duplica nada. Se o Influx falhar, nada é alterado. Um dia sem nenhuma leitura é pulado
e NÃO apaga o que já estava gravado. Código de saída ≠ 0 em qualquer erro.
"""
import argparse
import logging
import subprocess
import sys
from bisect import bisect_left
from datetime import date, datetime, timedelta
from pathlib import Path

from analise import (
    FIM_DIA_PRODUTIVO, analisar_periodo, calcular_paradas, carregar_registros, janela_do_periodo,
    montar_ciclos, montar_retrabalhos, montar_tombos, resumo_por_turno,
)
from config import REGRA_VERSAO, TZ_LOCAL
from dados import parse_iso_utc
from periodos import REFEICOES
from ssh_tunnel import carregar_env

log = logging.getLogger("persistir")

DIAS_POR_BLOCO = 7      # consultas ao Influx em blocos (backfill de 30 dias = 5 blocos)
DIAS_PADRAO = 2         # reprocessa D-2 e D-1 toda noite (cobre ciclo na virada e 1 noite perdida)
RAIZ = Path(__file__).resolve().parent


# ---------------------------------------------------------------------
# Datas
# ---------------------------------------------------------------------
def ultimo_dia_encerrado(agora):
    """Último dia produtivo já terminado (ele vai até as 02:00 do dia seguinte)."""
    return agora.date() - timedelta(days=1 if agora.time() >= FIM_DIA_PRODUTIVO else 2)


def definir_intervalo(args, agora):
    if args.dia:
        return args.dia, args.dia
    fim = args.ate or ultimo_dia_encerrado(agora)
    if args.desde:
        return args.desde, fim
    return fim - timedelta(days=args.dias - 1), fim


def blocos(dia_ini, dia_fim, tamanho=DIAS_POR_BLOCO):
    dia = dia_ini
    while dia <= dia_fim:
        fim = min(dia + timedelta(days=tamanho - 1), dia_fim)
        yield dia, fim
        dia = fim + timedelta(days=1)


def dias_com_dados(dias, reg_soldagem, reg_girador):
    """Dias (produtivos) que têm pelo menos uma leitura de solda ou do girador."""
    instantes = []
    for r in list(reg_soldagem) + list(reg_girador):
        try:
            instantes.append(parse_iso_utc(r["time"]).astimezone(TZ_LOCAL))
        except (KeyError, TypeError, ValueError):
            continue
    instantes.sort()
    com_dados = set()
    for dia in dias:
        ini, fim = janela_do_periodo(dia, dia)
        k = bisect_left(instantes, ini)
        if k < len(instantes) and instantes[k] < fim:
            com_dados.add(dia)
    return com_dados


def origem_pausa(nome, inicio):
    """'padrao' se a pausa caiu no horário padrão da refeição; 'inferida' se veio dos dados de solda."""
    hora = inicio.astimezone(TZ_LOCAL).time()
    for n, _, _, padrao in REFEICOES:
        if n == nome:
            return "padrao" if hora == padrao else "inferida"
    return "inferida"


def versao_codigo():
    try:
        saida = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=RAIZ, capture_output=True,
                               text=True, timeout=3)
        return saida.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


# ---------------------------------------------------------------------
# Processamento
# ---------------------------------------------------------------------
def calcular_bloco(dia_i, dia_f, args, agora):
    """Lê os dados e calcula tudo de [dia_i, dia_f]. Devolve (dias_gravaveis, dias_pulados, por_dia)."""
    janela_i, janela_f = janela_do_periodo(dia_i, dia_f)
    reg_soldagem, reg_girador = carregar_registros(janela_i, janela_f, mock_dir=args.mock_dir)
    log.info("  %d leituras de solda, %d do girador", len(reg_soldagem), len(reg_girador))

    a = analisar_periodo(reg_soldagem, reg_girador, dia_i, dia_f, agora)
    ciclos = montar_ciclos(a)
    paradas = calcular_paradas(a)
    tombos = montar_tombos(a, reg_girador)
    retrabalhos = montar_retrabalhos(a)
    resumo = resumo_por_turno(a, ciclos, paradas)

    dias = [dia_i + timedelta(days=k) for k in range((dia_f - dia_i).days + 1)]
    com_dados = dias_com_dados(dias, reg_soldagem, reg_girador)
    por_dia, pulados = {}, []
    for dia in dias:
        if dia not in com_dados:
            pulados.append(dia)
            continue
        por_dia[dia] = {
            "resumos": [r for (d, _), r in resumo.items() if d == dia],
            "pausas": [p for p in a.jornada.pausas if p[2] == dia],
            "ciclos": [c for c in ciclos if c["dia"] == dia],
            "paradas": [p for p in paradas if p["dia"] == dia],
            "tombos": [t for t in tombos if t["dia"] == dia],
            "retrabalhos": [w for w in retrabalhos if w["dia"] == dia],
        }
    return por_dia, pulados


def mostrar(dia, d):
    log.info("  %s  ciclos=%d (descartados=%d)  paradas=%d  tombos=%d (ruído=%d)  pausas=%s", dia,
             sum(1 for c in d["ciclos"] if not c["descartado"]), sum(1 for c in d["ciclos"] if c["descartado"]),
             len(d["paradas"]), len(d["tombos"]), sum(1 for t in d["tombos"] if t["ruido"]),
             [(p[3], p[0].astimezone(TZ_LOCAL).strftime("%H:%M")) for p in d["pausas"]])
    for w in d["retrabalhos"]:
        log.info("      retrabalho %s-%s (%s)", w["inicio"].astimezone(TZ_LOCAL).strftime("%H:%M"),
                 w["fim"].astimezone(TZ_LOCAL).strftime("%H:%M"), w["turno"])
    for r in sorted(d["resumos"], key=lambda x: x["inicio"]):
        log.info("      %-8s vigas=%d  em ciclo=%5.0f min  disponível=%5.0f min  ocioso=%4.0f min  ocupação=%s%%",
                 r["turno"], r["vigas_concluidas"], r["tempo_em_ciclo_s"] / 60, r["produtivo_s"] / 60,
                 r["ocioso_s"] / 60, "—" if r["ocupacao_pct"] is None else f"{r['ocupacao_pct']:.0f}")


def main():
    parser = argparse.ArgumentParser(description="Grava no Postgres o histórico por turno (job noturno).")
    parser.add_argument("--dia", type=date.fromisoformat, help="Um único dia produtivo (AAAA-MM-DD)")
    parser.add_argument("--desde", type=date.fromisoformat, help="Primeiro dia do intervalo (backfill)")
    parser.add_argument("--ate", type=date.fromisoformat, help="Último dia do intervalo (padrão: último encerrado)")
    parser.add_argument("--dias", type=int, default=DIAS_PADRAO,
                        help=f"Quantos dias encerrados reprocessar (padrão {DIAS_PADRAO})")
    parser.add_argument("--dry-run", action="store_true", help="Calcula e mostra, sem gravar no banco")
    parser.add_argument("--init-db", action="store_true", help="Cria as tabelas (sql/schema.sql)")
    parser.add_argument("--mock-dir", help="Lê soldagem.txt/posicao_girador.txt desta pasta em vez do Influx")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    carregar_env()  # caminho absoluto do .env: funciona no cron
    agora = datetime.now(TZ_LOCAL)

    if args.dias < 1:
        parser.error("--dias deve ser >= 1")
    if args.dia and (args.desde or args.ate):
        parser.error("Use --dia OU --desde/--ate, não os dois.")

    conn = None
    if not args.dry_run:
        from persistencia import aplicar_schema, conectar, gravar_dia, gravar_paradas, registrar_execucao
        conn = conectar()
        if args.init_db:
            aplicar_schema(conn)
            conn.commit()
            log.info("Tabelas criadas/atualizadas (sql/schema.sql).")
            if not (args.dia or args.desde or args.ate):
                conn.close()
                return 0
    elif args.init_db:
        parser.error("--init-db não combina com --dry-run.")

    dia_ini, dia_fim = definir_intervalo(args, agora)
    if dia_fim < dia_ini:
        parser.error("O último dia é anterior ao primeiro.")
    log.info("Intervalo: %s a %s%s", dia_ini, dia_fim, "  (dry-run)" if args.dry_run else "")

    totais = {"turnos": 0, "ciclos": 0, "etapas": 0, "paradas": 0, "tombos": 0}
    erros = 0
    codigo = versao_codigo()
    for b_ini, b_fim in blocos(dia_ini, dia_fim):
        inicio_exec = datetime.now(TZ_LOCAL)
        log.info("Bloco %s a %s", b_ini, b_fim)
        contagens = {k: 0 for k in totais}
        try:
            por_dia, pulados = calcular_bloco(b_ini, b_fim, args, agora)
            for dia in pulados:
                log.warning("  %s: sem nenhuma leitura no período; pulado (nada foi apagado).", dia)
            if args.dry_run:
                for dia, d in por_dia.items():
                    mostrar(dia, d)
                    contagens["turnos"] += len(d["resumos"])
                    contagens["ciclos"] += len(d["ciclos"])
                    contagens["etapas"] += sum(len(c["etapas"]) for c in d["ciclos"])
                    contagens["paradas"] += len(d["paradas"])
                    contagens["tombos"] += len(d["tombos"])
            else:
                with conn.transaction():
                    with conn.cursor() as cur:
                        for dia, d in por_dia.items():
                            n = gravar_dia(cur, dia, d["resumos"], d["pausas"], d["ciclos"],
                                           d["tombos"], REGRA_VERSAO, origem_pausa,
                                           d["retrabalhos"])
                            for k in contagens:
                                contagens[k] += n.get(k, 0)
                            n["paradas"] = len(d["paradas"])
                            log.info("  %s gravado: %s", dia, n)
                        # Fase 2: paradas, quando todos os ciclos do bloco já existem (podem cruzar dias).
                        contagens["paradas"] += gravar_paradas(
                            cur, [p for d in por_dia.values() for p in d["paradas"]])
                        registrar_execucao(
                            cur, inicio_exec, b_ini, b_fim, "ok", contagens,
                            ("dias sem dados: " + ", ".join(map(str, pulados))) if pulados else None,
                            REGRA_VERSAO, codigo,
                        )
            for k in totais:
                totais[k] += contagens[k]
        except Exception as exc:  # noqa: BLE001 - registra e segue para o código de saída
            erros += 1
            log.exception("Falha no bloco %s a %s: %s", b_ini, b_fim, exc)
            if conn is not None:
                try:  # a transação do bloco já sofreu rollback; registra a falha à parte
                    with conn.transaction():
                        with conn.cursor() as cur:
                            registrar_execucao(cur, inicio_exec, b_ini, b_fim, "erro", {}, str(exc)[:1000],
                                               REGRA_VERSAO, codigo)
                except Exception:  # noqa: BLE001
                    log.exception("Também não foi possível registrar a falha em execucao_etl.")

    if conn is not None:
        conn.close()
    log.info("Resumo: %s%s", totais, "  (nada foi gravado: dry-run)" if args.dry_run else "")
    return 1 if erros else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        logging.getLogger("persistir").exception("Erro fatal.")
        sys.exit(1)
