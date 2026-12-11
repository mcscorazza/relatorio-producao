-- Histórico de produção por turno (Viga HTT).
-- Idempotente: pode ser aplicado quantas vezes quiser (python persistir.py --init-db).
--
-- Convenções
--   * Todos os instantes são timestamptz (guardados em UTC; consulte com AT TIME ZONE 'America/Sao_Paulo').
--   * "dia" = dia PRODUTIVO (06:30 do dia até 02:00 do dia seguinte). O turno de um ciclo é o da
--     etapa 30; ciclos feitos fora dos turnos (fim de semana, feriado) ficam com turno = 'Fora de turno'.
--   * Tempos em segundos (numeric, 0,1 s de precisão: dá para usar round(x/60, 1) direto).
--     *_prod_s = só tempo PRODUTIVO (dentro do turno, sem almoço/janta e sem o
--     período de ciclos descartados). duracao_s = tempo corrido (bruto).
--   * Reprocessar um dia apaga e regrava tudo daquele dia (ver persistencia.gravar_dia).

-- Etapas do ciclo (tabela de apoio) -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS etapa_tipo (
    cod   smallint PRIMARY KEY,
    nome  text NOT NULL
);
INSERT INTO etapa_tipo (cod, nome) VALUES
    (10, 'Posicionamento (início)'),
    (20, 'Solda plana da emenda'),
    (30, 'Solda vertical 1 + nervuras'),
    (40, 'Solda vertical 2 + nervuras'),
    (50, 'Limpeza'),
    (60, 'Finalização (viga pronta)')
ON CONFLICT (cod) DO NOTHING;

-- Resumo de cada turno ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS turno_dia (
    id                  bigserial PRIMARY KEY,
    dia                 date             NOT NULL,
    turno               text             NOT NULL,            -- '1º turno' | '2º turno'
    inicio              timestamptz      NOT NULL,
    fim                 timestamptz      NOT NULL,
    produtivo_s         numeric(12,1) NOT NULL,            -- horas disponíveis (sem pausas e sem descartados)
    vigas_concluidas    integer          NOT NULL,            -- ciclos completos
    ciclos_total        integer          NOT NULL,            -- ciclos válidos (completos ou em andamento)
    ciclos_descartados  integer          NOT NULL,            -- descartados por duração anormal (sensor)
    tempo_em_ciclo_s    numeric(12,1) NOT NULL,
    ocioso_s            numeric(12,1) NOT NULL,            -- todo o tempo de turno sem ciclo
    ocupacao_pct        numeric(6,2),                         -- tempo_em_ciclo / produtivo
    regra_versao        integer          NOT NULL,
    calculado_em        timestamptz      NOT NULL DEFAULT now(),
    produtivo_total_s   numeric(12,1),   -- horas do turno SEM descontar ciclos descartados (base do % de arco nos turnos)
    UNIQUE (dia, turno)
);
ALTER TABLE turno_dia ADD COLUMN IF NOT EXISTS produtivo_total_s numeric(12,1);

-- Retrabalho: laterais soldadas sem solda plana antes (viga anterior). NÃO conta como viga nem como ocioso.
ALTER TABLE turno_dia ADD COLUMN IF NOT EXISTS retrabalho_s numeric(12,1);
CREATE TABLE IF NOT EXISTS retrabalho (
    id              bigserial PRIMARY KEY,
    turno_id        bigint REFERENCES turno_dia(id) ON DELETE CASCADE,   -- nulo se fora de turno
    dia             date        NOT NULL,
    turno           text        NOT NULL,
    inicio          timestamptz NOT NULL,                    -- inclui 10 min antes (entrada da viga no girador)
    fim             timestamptz NOT NULL,                    -- inclui 10 min depois (saída da viga)
    inicio_giro     timestamptz,                             -- movimento real nas laterais
    fim_giro        timestamptz,
    posicoes        text,                                    -- ex.: 270°→90°
    duracao_prod_s  numeric(12,1) NOT NULL,
    regra_versao    integer     NOT NULL
);
-- bancos criados antes da margem (idempotente)
ALTER TABLE retrabalho ADD COLUMN IF NOT EXISTS inicio_giro timestamptz;
ALTER TABLE retrabalho ADD COLUMN IF NOT EXISTS fim_giro timestamptz;
CREATE INDEX IF NOT EXISTS ix_retrabalho_dia ON retrabalho (dia);
CREATE TABLE IF NOT EXISTS retrabalho_arco (
    retrabalho_id  bigint REFERENCES retrabalho(id) ON DELETE CASCADE,
    maquina        text NOT NULL,
    arco_s         numeric(12,1) NOT NULL,
    corrente_a     numeric(8,1),
    PRIMARY KEY (retrabalho_id, maquina)
);

-- Arco/corrente por máquina no turno
--   arco_s        = soma dos ciclos válidos do turno   -> % durante os ciclos = arco_s / turno_dia.tempo_em_ciclo_s
--   arco_turno_s  = TODO o arco nas horas do turno     -> % nos turnos        = arco_turno_s / turno_dia.produtivo_total_s
--                   (inclui solda fora de ciclo e durante ciclos descartados)
CREATE TABLE IF NOT EXISTS turno_arco (
    turno_id    bigint REFERENCES turno_dia(id) ON DELETE CASCADE,
    maquina     text NOT NULL,
    arco_s      numeric(12,1) NOT NULL,
    corrente_a  numeric(8,1),                              -- média ponderada pelo tempo de arco
    arco_turno_s      numeric(12,1),
    corrente_turno_a  numeric(8,1),
    PRIMARY KEY (turno_id, maquina)
);
ALTER TABLE turno_arco ADD COLUMN IF NOT EXISTS arco_turno_s numeric(12,1);
ALTER TABLE turno_arco ADD COLUMN IF NOT EXISTS corrente_turno_a numeric(8,1);

-- Almoço / janta de cada dia ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pausa (
    id        bigserial PRIMARY KEY,
    turno_id  bigint REFERENCES turno_dia(id) ON DELETE CASCADE,
    dia       date        NOT NULL,
    nome      text        NOT NULL,                            -- 'Almoço' | 'Janta'
    inicio    timestamptz NOT NULL,
    fim       timestamptz NOT NULL,
    origem    text        NOT NULL                             -- 'padrao' | 'inferida' (pelos dados de solda)
);

-- Ciclos (uma viga) -------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ciclo (
    id               bigserial PRIMARY KEY,
    dia              date             NOT NULL,
    turno            text             NOT NULL,                -- inclui 'Fora de turno'
    numero           integer,                                  -- sequência na execução que o gerou
    inicio           timestamptz      NOT NULL,                -- início da etapa 10
    fim              timestamptz,
    status           text             NOT NULL,                -- 'Completo' | 'Em andamento' | 'Descartado'
    fim_forcado      boolean          NOT NULL DEFAULT false,  -- fim estimado pelo início do próximo ciclo
    sequencia        text,                                     -- ex.: 0°→90°→270°→90°→180°→0°
    duracao_s        numeric(12,1),
    duracao_prod_s   numeric(12,1),
    descartado       boolean          NOT NULL DEFAULT false,
    motivo_descarte  text,
    regra_versao     integer          NOT NULL,
    calculado_em     timestamptz      NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ciclo_dia    ON ciclo (dia);
CREATE INDEX IF NOT EXISTS ix_ciclo_inicio ON ciclo (inicio);

CREATE TABLE IF NOT EXISTS ciclo_etapa (
    id              bigserial PRIMARY KEY,
    ciclo_id        bigint   NOT NULL REFERENCES ciclo(id) ON DELETE CASCADE,
    cod             smallint NOT NULL REFERENCES etapa_tipo(cod),
    angulo          smallint,
    inicio          timestamptz NOT NULL,
    fim             timestamptz,
    duracao_s       numeric(12,1),
    duracao_prod_s  numeric(12,1),
    estimada        boolean NOT NULL DEFAULT false,            -- etapas 10/60 e etapa encerrada à força
    retrabalho      boolean NOT NULL DEFAULT false,            -- etapa 40 com lateral de retrabalho
    inicio_giro     timestamptz                                -- etapa 20: quando o girador chegou (antes do 1º arco)
);
CREATE INDEX IF NOT EXISTS ix_ciclo_etapa_ciclo ON ciclo_etapa (ciclo_id);

-- Arco de solda por etapa e por ciclo (por máquina)
CREATE TABLE IF NOT EXISTS etapa_arco (
    etapa_id    bigint REFERENCES ciclo_etapa(id) ON DELETE CASCADE,
    maquina     text NOT NULL,
    arco_s      numeric(12,1) NOT NULL,
    corrente_a  numeric(8,1),
    PRIMARY KEY (etapa_id, maquina)
);
CREATE TABLE IF NOT EXISTS ciclo_arco (
    ciclo_id    bigint REFERENCES ciclo(id) ON DELETE CASCADE,
    maquina     text NOT NULL,
    arco_s      numeric(12,1) NOT NULL,
    corrente_a  numeric(8,1),
    PRIMARY KEY (ciclo_id, maquina)
);

-- Tempo ocioso: TODO o tempo de turno sem ciclo (só dentro da jornada produtiva) -------------------
CREATE TABLE IF NOT EXISTS parada (
    id                   bigserial PRIMARY KEY,
    turno_id             bigint REFERENCES turno_dia(id) ON DELETE CASCADE,
    dia                  date        NOT NULL,
    turno                text        NOT NULL,
    inicio               timestamptz NOT NULL,
    fim                  timestamptz NOT NULL,
    duracao_prod_s       numeric(12,1) NOT NULL,
    ciclo_anterior_id    bigint REFERENCES ciclo(id) ON DELETE SET NULL,   -- nulo se começa no início do turno
    ciclo_seguinte_id    bigint REFERENCES ciclo(id) ON DELETE SET NULL,   -- nulo se vai até o fim do turno/agora
    limite_inicio        text,       -- 'inicio_turno' | 'ciclo' | 'descartado' | 'retrabalho'
    limite_fim           text        -- 'fim_turno' | 'agora' | 'ciclo' | 'descartado' | 'retrabalho'
);
-- bancos criados antes desta definição (idempotente)
ALTER TABLE parada ADD COLUMN IF NOT EXISTS limite_inicio text;
ALTER TABLE parada ADD COLUMN IF NOT EXISTS limite_fim text;
CREATE INDEX IF NOT EXISTS ix_parada_dia ON parada (dia);

-- Cada "tombo" (mudança de posição) do girador ------------------------------------------------------
CREATE TABLE IF NOT EXISTS girador_tombo (
    id          bigserial PRIMARY KEY,
    dia         date        NOT NULL,
    instante    timestamptz NOT NULL UNIQUE,
    angulo      smallint    NOT NULL,                          -- posição para a qual o girador foi (0/90/180/270)
    duracao_s   numeric(12,1),                              -- tempo até a próxima mudança (nulo na última)
    ruido       boolean     NOT NULL DEFAULT false             -- transição descartada pelo filtro de ruído
);
CREATE INDEX IF NOT EXISTS ix_girador_tombo_dia ON girador_tombo (dia);

-- Auditoria do job noturno ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS execucao_etl (
    id             bigserial PRIMARY KEY,
    iniciado_em    timestamptz NOT NULL,
    finalizado_em  timestamptz,
    dia_inicio     date,
    dia_fim        date,
    status         text NOT NULL,                              -- 'ok' | 'erro'
    turnos         integer,
    ciclos         integer,
    etapas         integer,
    paradas        integer,
    tombos         integer,
    detalhe        text,                                       -- dias pulados (sem dados) ou mensagem de erro
    regra_versao   integer,
    versao_codigo  text
);
