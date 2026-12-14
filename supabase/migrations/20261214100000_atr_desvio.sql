-- Desvio padrao do ATR (mm) no segmento: amostral (n - 1), so dos intervalos de 200 m medidos; nulo com menos de dois medidos.
-- Calcula a coluna a partir de public.intervalo para a carga ja existente (mesma regra de supabase/exportar_dados.py).
-- dados_sre() ja devolve a coluna nova (to_jsonb); segmentos_rede_completo() ganha a coluna no fim de cada linha.

alter table public.segmento add column if not exists atr_desvio double precision;

update public.segmento g
set atr_desvio = c.dp
from (
    select s.fator, s.tipo, s.sre, s.seg_id, round(stddev_samp(i.atr)::numeric, 4)::double precision as dp
    from public.segmento s
    join public.intervalo i on i.sre = s.sre and i.km_inicial >= s.km_inicial - 5e-4 and i.km_inicial < s.km_final - 5e-4
    where i.atr is not null
    group by s.fator, s.tipo, s.sre, s.seg_id
) c
where g.fator = c.fator and g.tipo = c.tipo and g.sre = c.sre and g.seg_id = c.seg_id;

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
                   g.ciclo_iri, g.ciclo_igg, g.ciclo_d0,
                   g.atr_medio, g.fc2_medio, g.fc3_medio, g.atr_desvio)
               order by g.sre, g.seg_id), '[]')
        from public.segmento g
        where g.fator = 1 and g.tipo = p_tipo
    );
end;
$$;

revoke all on function public.segmentos_rede_completo(text) from public;
grant execute on function public.segmentos_rede_completo(text) to anon, authenticated;
