# 07 — Entrada do modelo vinda do banco de produção

A partir de 08/12/2026 o modelo pode ler a entrada **direto do SGP Prod** (via projeto `metabase-auto`), sem o export
manual do Metabase. O formato é o mesmo de `analitica_segmentacao_<data>.xlsx` (29 colunas); só muda de onde vem.

## Como o modelo lê

| `INPUT_FILE` (notebooks v8 e sensibilidade, célula 1) | Fonte |
|---|---|
| `'analitica_segmentacao_07-12-26.xlsx'` | export manual antigo (continua funcionando) |
| `'producao_segmentacao_08-12-26.parquet'` | arquivo gerado do SGP Prod (também há `.xlsx`, para abrir no Excel) |
| `'db:entrada_segmentacao'` | tabela `public.entrada_segmentacao` do banco de teste (`sgp_local`) |

Leitura em `entrada_dados.py` (`ler_entrada(origem, colunas)`), usada por `carregar_dados()` dos notebooks e por
`supabase/exportar_dados.py`. Para o banco, a conexão é `ENTRADA_DB_URL` (variável de ambiente ou `.env` desta pasta);
padrão `postgresql://postgres@localhost:5432/sgp_local`. Com `db:` não há cache `_agg_cache_v8.parquet`.

## Como a entrada é atualizada (fica no `metabase-auto`)

```
cd ..\metabase-auto
python scripts\entrada_segmentacao.py --sync --publicar-banco
```

1. copia as tabelas do SGP Prod para o `sgp_local` com checksum de 100% (`sync_sgp_local.py -Segmentacao`);
2. roda `scripts/sql/entrada_segmentacao.sql` (a mesma consulta que alimentará o modelo em produção);
3. confere (colunas, chave única, pistas, trava se a malha encolher mais de 2%);
4. grava `producao_segmentacao_<dd-mm-aa>.parquet/.xlsx/.manifest.json` **nesta pasta** e a tabela do banco.

Regras de negócio da consulta, tabela de conferência com o dataset original e passagem para produção: ver
`metabase-auto/docs/11-entrada-segmentacao.md`. Resumo da conferência (07/12 × 08/12): grade 100% igual; IGG 98,7%;
IRI/ATR 95,5%; deflexões ~94%; ciclos e meses 95–99%. As diferenças restantes são em parte dados que mudaram na
produção depois de 07/12 (FWD) e em parte regra ainda não reproduzida (IRI/ATR/IGG).

## Cuidados

- Os resultados do modelo sobre `producao_segmentacao_*` **não são idênticos** aos de `analitica_segmentacao_07-12-26`
  (os dados também mudaram). Compare as duas rodadas antes de trocar o `INPUT_FILE` de referência: nº de segmentos por
  SRE e `BETA_REDE` / `ALPHA_KM_FUNC_OPT`.
- Pistas duplicadas: `sentido` CRESCENTE/DECRESCENTE gera as séries `SRE+C` e `SRE+D`; pista simples vem como
  `CRESCENTE/DECRESCENTE` (mesma regra do `chave_pista`).
- Não edite `public.entrada_segmentacao`: cada rodada apaga e recria.
