from datetime import timezone
from zoneinfo import ZoneInfo

TZ_LOCAL = ZoneInfo("America/Sao_Paulo")
TZ_UTC = timezone.utc

# Ciclo que dura mais que isso (já terminado ou ainda "em andamento") é descartado:
# na prática indica falha do sensor do girador, não uma viga real.
DURACAO_MAXIMA_CICLO_S = 10 * 3600

# Versão das regras de detecção (ciclos, etapas, jornada). Gravada em cada linha do
# histórico (Postgres). INCREMENTE quando mudar a lógica em girador.py/periodos.py/turnos.py:
# assim dá para saber quais dias foram calculados com qual regra.
# v2: ocioso passou a ser todo o tempo de turno sem ciclo (antes: só entre ciclos).
# v3: laterais com solda sem solda plana antes passaram a ser RETRABALHO (não contam como viga).
REGRA_VERSAO = 3

# Tempo mínimo de arco (s) para dizer que "houve solda" num trecho (distingue viga nova de retrabalho).
SOLDA_MINIMA_S = 60
