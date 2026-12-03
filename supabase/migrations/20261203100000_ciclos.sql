-- Ciclo de levantamento dos dados de IRI, IGG e deflexao (colunas ciclo_nome_* da entrada), nos intervalos de 200 m
-- e nos segmentos (ciclos distintos dos intervalos do segmento, "A / B"). Vazio onde o dado nao foi medido.
-- dados_sre() ja devolve as colunas novas (to_jsonb); intervalos_sres() e segmentos_rede_completo() ganham as tres no fim de cada linha.
-- Aplique esta migracao ANTES de rodar supabase/carregar_dados.py.

alter table public.intervalo add column if not exists ciclo_iri text;
alter table public.intervalo add column if not exists ciclo_igg text;
alter table public.intervalo add column if not exists ciclo_d0  text;
alter table public.segmento  add column if not exists ciclo_iri text;
alter table public.segmento  add column if not exists ciclo_igg text;
alter table public.segmento  add column if not exists ciclo_d0  text;

-- Linhas compactas: [sre, km_inicial, km_final, d0, igg, iri, aca, d0_obs, igg_obs, iri_obs, raio, raio_obs, ciclo_iri, ciclo_igg, ciclo_d0]
create or replace function public.intervalos_sres(p_sres text[], p_geom boolean default false)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
begin
    if p_sres is null or cardinality(p_sres) = 0 or cardinality(p_sres) > 300 then
        raise exception 'informe de 1 a 300 SREs' using errcode = '22023';
    end if;
    if exists (select 1 from unnest(p_sres) as s(c) where c is null or c !~ '^[0-9A-Z]{3,16}$') then
        raise exception 'codigo de SRE invalido' using errcode = '22023';
    end if;
    return jsonb_build_object(
        'intervalos', (
            select coalesce(jsonb_agg(jsonb_build_array(i.sre, i.km_inicial, i.km_final, i.d0, i.igg, i.iri, i.aca,
                                                        i.d0_obs, i.igg_obs, i.iri_obs, i.raio, i.raio_obs,
                                                        i.ciclo_iri, i.ciclo_igg, i.ciclo_d0) order by i.sre, i.ordem), '[]')
            from public.intervalo i
            where i.sre = any (p_sres)
        ),
        'geom', case when p_geom then (
            select coalesce(jsonb_object_agg(s.sre, s.geom_detalhe), '{}')
            from public.sre s
            where s.sre = any (p_sres)
        ) else null end
    );
end;
$$;

revoke all on function public.intervalos_sres(text[], boolean) from public;
grant execute on function public.intervalos_sres(text[], boolean) to anon, authenticated;

create or replace function public.segmentos_rede_completo(p_tipo text)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
begin
    if p_tipo is null or p_tipo not in ('funcional', 'estrutural', 'combinada') then
        raise exception 'tipo de segmentacao invalido' using errcode = '22023';
    end if;
    return (
        select coalesce(jsonb_agg(jsonb_build_array(
                   g.sre, g.seg_id, g.km_inicial, g.km_final, g.comprimento_km, g.n_intervalos,
                   g.d0_medio, g.d0_desvio, g.d0_erro_padrao, g.d0_cv, g.d0_frac_medido,
                   g.igg_medio, g.igg_desvio, g.igg_cv, g.iri_medio, g.iri_desvio, g.iri_cv, g.coerente,
                   g.ciclo_iri, g.ciclo_igg, g.ciclo_d0)
               order by g.sre, g.seg_id), '[]')
        from public.segmento g
        where g.fator = 1 and g.tipo = p_tipo
    );
end;
$$;

revoke all on function public.segmentos_rede_completo(text) from public;
grant execute on function public.segmentos_rede_completo(text) to anon, authenticated;
