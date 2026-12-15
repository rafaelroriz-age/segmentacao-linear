"""
Exporta o modelo de segmentacao (v8) e a analise de sensibilidade para o banco e o site.

Executa as celulas 1-7 de `segmentacao_rede_v8_sensibilidade.ipynb` (leitura, helpers, calibracao,
segmentacao e cenarios de penalidade) sem gerar graficos, e grava as tabelas do banco em
`supabase/dados/*.parquet`. O fator 1.00 e exatamente o resultado da v8 (modelo atual).

Tambem grava `site/dados-local/` (mesma estrutura que as funcoes `dados_rede()` e `dados_sre()`
do banco devolvem) para rodar o site sem Supabase. As duas pastas ficam fora do git.

Uso:  python supabase/exportar_dados.py            (roda o modelo e grava tudo)
      python supabase/exportar_dados.py --so-site  (so regrava site/dados-local/ a partir de supabase/dados/)
"""
import os, re, sys, json, time, shutil, hashlib, tempfile
from datetime import datetime

import matplotlib
matplotlib.use('Agg')
import numpy as np
import pandas as pd
import geopandas as gpd
import shapely

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.dirname(AQUI)
NOTEBOOK = os.path.join(RAIZ, 'segmentacao_rede_v8_sensibilidade.ipynb')
SHAPE_SRE = os.path.join(RAIZ, 'sre-go_2026_set', 'SRE-GO_2026_SET_SGP.shp')   # SRE-GO set/2026 (SGP)
SAIDA_DB = os.path.join(AQUI, 'dados')
SHAPE_CRS = 'EPSG:4674'   # SIRGAS 2000 geografico (crs do shape)
SAIDA_SITE = os.path.join(RAIZ, 'site', 'dados-local')

# So entram no modelo e no site os SREs pavimentados: pavimentada, duplicada e em obras de duplicacao.
# Leito natural, planejada, implantada e em obras de pavimentacao ficam fora (calibracao inclusive).
SITUACOES = ('PAV', 'DUP', 'EOD')
# Mesma base do SGP GOINFRA ("rodovias pavimentadas estaduais", 12.683 km): so trechos estaduais e do eixo
# principal. Sem isso entram trechos federais coincidentes e trechos nao principais (14.132 km).
JURISDICAO = 'Estadual'
PRINCIPAL = 's'


def filtro_malha(g):
    return g['situacao'].isin(SITUACOES) & (g['jurisdicao'] == JURISDICAO) & (g['principal'] == PRINCIPAL)

TOL_GEOM_MAPA = 0.0004      # graus (~40 m): malha inteira no mapa
TOL_GEOM_DETALHE = 0.00003  # graus (~3 m): SRE selecionado, recortado a cada 200 m
CASAS_COORD = 5

# Classes de condicao (limite superior de cada classe; a ultima vai ao infinito).
# IGG: DNIT 006/2003-PRO. IRI: DNIT/IPR-745 (2011). d0: faixas provisorias -- ajustar ao criterio do SGP.
CLASSES = {
    'iri': [('Ótimo', 1.9, '#1a9850'), ('Bom', 2.7, '#66bd63'), ('Regular', 3.5, '#e5c02a'),
            ('Ruim', 4.6, '#e07b24'), ('Péssimo', None, '#d73027')],
    'igg': [('Ótimo', 20, '#1a9850'), ('Bom', 40, '#66bd63'), ('Regular', 80, '#e5c02a'),
            ('Ruim', 160, '#e07b24'), ('Péssimo', None, '#d73027')],
    'd0':  [('Bom', 50, '#66bd63'), ('Regular', 80, '#e5c02a'), ('Ruim', None, '#e07b24')],
}


def log(msg):
    print(f'[{datetime.now():%H:%M:%S}] {msg}', flush=True)


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for bloco in iter(lambda: f.read(1 << 20), b''):
            h.update(bloco)
    return h.hexdigest()


MIN_COMP_KM = 1.0    # todo segmento (funcional, estrutural e resultado): minimo 1 km (SRE menor que isso = 1 segmento)
MAX_COMP_KM = 20.0   # e maximo 20 km (trechos maiores sao divididos em partes iguais)


def regra_espacial(fronteiras, km_min, km_max):
    """Minimo e maximo por segmento sobre fronteiras em km. Mesma regra de site/js/modelo.js (regraEspacial)."""
    import math
    eps = 1e-9
    limpas, ultimo = [], km_min
    for f in sorted(set(fronteiras)):
        if f - ultimo >= MIN_COMP_KM - eps and km_max - f >= MIN_COMP_KM - eps:
            limpas.append(f)
            ultimo = f
    return dividir_maximo(limpas, km_min, km_max)


def dividir_maximo(fronteiras, km_min, km_max):
    """Divide em partes iguais os trechos maiores que MAX_COMP_KM."""
    import math
    eps = 1e-9
    lim, out = [km_min] + list(fronteiras) + [km_max], []
    for i in range(len(lim) - 1):
        if i > 0:
            out.append(lim[i])
        L = lim[i + 1] - lim[i]
        if L > MAX_COMP_KM + eps:
            n = math.ceil(L / MAX_COMP_KM - eps)
            out += [lim[i] + j * L / n for j in range(1, n)]
    return out


def regra_espacial_homogenea(fronteiras, km_min, km_max, ini, sinais):
    """Minimo por homogeneidade: enquanto houver segmento menor que MIN_COMP_KM, o mais curto e fundido ao vizinho
    mais parecido (menor custo de Ward n1*n2/(n1+n2)*||m1-m2||^2 sobre os sinais padronizados pelo desvio do SRE);
    a fusao que passaria de MAX_COMP_KM so vale se a outra tambem passar. Depois divide o que passa do maximo.
    Mesma regra de site/js/modelo.js (regraEspacialHomogenea)."""
    eps, N = 1e-9, len(ini)
    z = []
    for sig in sinais:
        sig = np.asarray(sig, dtype=float)
        sd = float(np.sqrt(np.mean((sig - sig.mean()) ** 2)))
        z.append((sig - sig.mean()) / sd if sd > 0 and np.isfinite(sd) else np.zeros(len(sig)))
    b = sorted(f for f in set(fronteiras) if km_min < f < km_max)

    def estat(k0, k1):
        lo = 0 if k0 <= km_min else int(np.searchsorted(ini, k0))
        hi = N if k1 >= km_max else int(np.searchsorted(ini, k1))
        n = max(hi - lo, 1)
        return n, [float(np.sum(s[lo:hi])) / n for s in z]

    def custo(k0, k1, k2):
        na, ma = estat(k0, k1)
        nb, mb = estat(k1, k2)
        return na * nb / (na + nb) * sum((x - y) ** 2 for x, y in zip(ma, mb))

    while True:
        lim = [km_min] + b + [km_max]
        if len(lim) < 3:
            break
        i, Lmin = -1, float('inf')
        for k in range(len(lim) - 1):
            L = lim[k + 1] - lim[k]
            if L < MIN_COMP_KM - eps and L < Lmin - eps:
                Lmin, i = L, k
        if i < 0:
            break
        cand = []
        if i > 0:
            cand.append((i - 1, custo(lim[i - 1], lim[i], lim[i + 1]), lim[i + 1] - lim[i - 1]))
        if i < len(lim) - 2:
            cand.append((i, custo(lim[i], lim[i + 1], lim[i + 2]), lim[i + 2] - lim[i]))
        ok = [c for c in cand if c[2] <= MAX_COMP_KM + eps]
        pool = ok if ok else cand
        esc = pool[0]
        for c in pool[1:]:
            if c[1] < esc[1]:
                esc = c
        del b[esc[0]]
    return dividir_maximo(b, km_min, km_max)


def regra_espacial_idx(quebras, ini, km_min, km_max, fixas=(), serie=None):
    """regra_espacial sobre quebras em indices (1o intervalo do segmento seguinte).
    fixas = fronteiras dos trechos sem dado: ficam sempre, e a regra vale dentro de cada bloco entre elas;
    o bloco sem dado (serie vazia no bloco) e um segmento unico, mesmo menor que o minimo ou maior que o maximo.
    Mesma regra de site/js/modelo.js (regraEspacialIdx)."""
    N = len(ini)
    fixas = sorted({int(s) for s in fixas if 0 < s < N})
    lims = [0] + fixas + [N]
    out = set(fixas)
    for lo, hi in zip(lims[:-1], lims[1:]):
        if serie is not None and not np.isfinite(serie[lo]):
            continue
        k0 = km_min if lo == 0 else float(ini[lo])
        k1 = km_max if hi == N else float(ini[hi])
        km = regra_espacial([float(ini[s]) for s in quebras if lo < s < hi], k0, k1)
        out |= {int(i) for i in np.searchsorted(ini, km) if lo < i < hi}
    return sorted(out)


def reconciliar_uniao(func_km, sub_km_raw, km_min, km_max, min_comp_km=None, buffer_km=0.4, ini=None, sinais=()):
    """Funcional + estrutural: fronteiras estruturais + funcionais a mais de buffer_km de uma estrutural;
    depois segmentos menores que o minimo sao fundidos ao vizinho mais homogeneo e o maximo e imposto.
    Mesma regra de site/js/modelo.js (reconciliarCombinada)."""
    fronteiras = list(sub_km_raw)
    for fk in func_km:
        if not any(abs(fk - sk) <= buffer_km for sk in sub_km_raw):
            fronteiras.append(fk)
    if ini is not None and len(sinais):
        return regra_espacial_homogenea(fronteiras, km_min, km_max, ini, sinais)
    return regra_espacial(fronteiras, km_min, km_max)


# Ciclo de levantamento de cada dado (colunas ciclo_nome_* da entrada) -> colunas do banco e das saidas
CICLOS_ENTRADA = {'ciclo_nome_iri': 'ciclo_iri', 'ciclo_nome_igg': 'ciclo_igg', 'ciclo_nome_deflexao': 'ciclo_d0'}
SEP_CICLO = ' / '
# ATR (mm), FC-2 e FC-3 (fracao da area, 0 a 1): entrada -> coluna do intervalo; media do segmento = so intervalos medidos
MEDIDAS_ENTRADA = {'atr': 'atr_medio', 'fc_2': 'fc2_medio', 'fc_3': 'fc3_medio'}


def juntar_ciclos(valores):
    """Ciclos distintos (ordenados) de um conjunto de linhas, "A / B"; None se nenhuma linha tem ciclo.
    Mesma regra de site/js/modelo.js (juntarCiclos)."""
    cj = set()
    for v in valores:
        if isinstance(v, str) and v.strip():
            cj.update(p.strip() for p in v.split(SEP_CICLO.strip()) if p.strip())
    return SEP_CICLO.join(sorted(cj)) if cj else None


def ciclos_dos_segmentos(segmento, intervalo):
    """Ciclos de IRI, IGG e deflexao de cada segmento = ciclos distintos dos intervalos de 200 m dentro dele,
    mais as medias de ATR, FC-2 e FC-3 e o desvio padrao amostral do ATR dos intervalos medidos dentro dele."""
    segmento = segmento.copy()
    por = {s: g for s, g in intervalo.groupby('sre', sort=False)}
    novos = {c: [None] * len(segmento) for c in CICLOS_ENTRADA.values()}
    medias = {c: [None] * len(segmento) for c in MEDIDAS_ENTRADA.values()}
    medias['atr_desvio'] = [None] * len(segmento)
    for pos, (s, k0, k1) in enumerate(zip(segmento['sre'], segmento['km_inicial'], segmento['km_final'])):
        g = por.get(s)
        if g is None:
            continue
        m = ((g['km_inicial'] >= k0 - 5e-4) & (g['km_inicial'] < k1 - 5e-4)).to_numpy()
        for c in novos:
            novos[c][pos] = juntar_ciclos(g[c].to_numpy()[m])
        for c, dest in MEDIDAS_ENTRADA.items():   # media so dos intervalos medidos (NaN fica de fora); sem nenhum -> nulo
            v = g[c].to_numpy(dtype=float)[m]
            v = v[np.isfinite(v)]
            medias[dest][pos] = round(float(v.mean()), 4) if len(v) else None
            if c == 'atr':   # desvio amostral (n - 1): nulo com menos de dois intervalos medidos
                medias['atr_desvio'][pos] = round(float(v.std(ddof=1)), 4) if len(v) > 1 else None
    for c, v in {**novos, **medias}.items():
        segmento[c] = v
    return segmento


COLS_ATRIB = ['sre', 'situacao', 'jurisdicao', 'principal', 'rodovia', 'trecho', 'km_inicial', 'km_final']


def atributos_entrada(origem):
    """Atributos de cada SRE (situacao, jurisdicao, principal, rodovia, trecho, km) lidos da propria entrada do
    modelo (analitica / SGP Prod), que e mais recente que o shape. None se a entrada nao trouxer essas colunas."""
    sys.path.insert(0, RAIZ)
    from entrada_dados import ler_entrada
    ent = ler_entrada(origem, COLS_ATRIB)
    if not {'situacao', 'jurisdicao', 'principal'} <= set(ent.columns):
        return None
    ent['sre'] = ent['sre'].astype(str).str.strip()
    for c in ('situacao', 'jurisdicao', 'principal'):
        ent[c] = ent[c].astype(str).str.strip()
    ag = {c: (c, 'first') for c in ('situacao', 'jurisdicao', 'principal', 'rodovia', 'trecho') if c in ent.columns}
    ag.update(km_inicial=('km_inicial', 'min'), km_final=('km_final', 'max'))
    return ent.groupby('sre').agg(**ag)


def rodovia_go(v):
    """'GO-010' a partir de 10, '10' ou 'GO-010'."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    v = str(v).strip()
    return f'GO-{int(v):03d}' if v.isdigit() else v


def sres_elegiveis(atrib):
    """SREs da malha do modelo. O filtro usa os atributos da entrada; o shape so entra se a entrada nao os tiver
    (um shape defasado em relacao a entrada deixava de fora SREs novos ou com situacao/principal alterados)."""
    if atrib is not None:
        return atrib.index[filtro_malha(atrib)].tolist()
    g = gpd.read_file(SHAPE_SRE, columns=['sre', 'situacao', 'jurisdicao', 'principal'], ignore_geometry=True)
    return g.loc[filtro_malha(g), 'sre'].astype(str).tolist()


# ── 1. Roda o modelo a partir do proprio notebook (sem copiar codigo) ─────────
def rodar_notebook():
    nb = json.load(open(NOTEBOOK, encoding='utf-8'))
    celulas = {}
    for c in nb['cells']:
        src = ''.join(c['source'])
        m = re.match(r'#\s*─+\s*(\d+)\.', src)
        if c['cell_type'] == 'code' and m:
            celulas[int(m.group(1))] = src
    faltam = [i for i in range(1, 8) if i not in celulas]
    if faltam:
        sys.exit(f'Celulas {faltam} nao encontradas em {NOTEBOOK}')

    tmp = tempfile.mkdtemp(prefix='sgp_export_')
    ns = {'__name__': '__main__'}
    os.chdir(RAIZ)
    for i in range(1, 8):
        src = celulas[i]
        src = '\n'.join(l for l in src.splitlines() if not l.lstrip().startswith(('%', '!')))
        if i == 2:
            alvo = 'os.makedirs(OUTPUT_DIR, exist_ok=True)'
            if alvo not in src:
                sys.exit('Celula 2 mudou: nao achei a criacao de OUTPUT_DIR')
            # a exportacao precisa dos cenarios de todos os SREs, qualquer que seja SRES_ANALISE no notebook
            src = src.replace(alvo, f'OUTPUT_DIR = {tmp!r}; GERAR_GRAFICOS = False; SRES_ANALISE = None')
        if i == 6:   # regra espacial (min. 1 km, max. 20 km) tambem nas segmentacoes funcional e estrutural
            alvo = '    # Combinada (2 etapas)'
            if alvo not in src:
                sys.exit('Celula 6 mudou: nao achei o inicio da combinada em segmentar_sre')
            if 'fix_f' not in src or 'fix_e' not in src:
                sys.exit('Celula 6 mudou: nao achei as fronteiras de lacuna (fix_f, fix_e) em segmentar_sre')
            src = src.replace(alvo, "    func_s = regra_espacial_idx(func_s, ini, km_min, km_max, fixas=fix_f, serie=a['igg'])\n"
                                    "    estrut_s = regra_espacial_idx(estrut_s, ini, km_min, km_max, fixas=fix_e, serie=a['d0'])\n" + alvo)
            ns['regra_espacial_idx'] = regra_espacial_idx
            # a combinada (regiao a regiao entre lacunas) ja passa ini= e sinais= para reconciliar_combinada,
            # que depois desta celula passa a ser reconciliar_uniao (regra homogenea)
            if 'ini=ini[lo:hi], sinais=' not in src:
                sys.exit('Celula 6 mudou: nao achei a chamada de reconciliar_combinada por regiao')
        t0 = time.time()
        log(f'celula {i} ...')
        exec(compile(src, f'<celula {i}>', 'exec'), ns)
        log(f'celula {i} ok ({time.time() - t0:.0f}s)')
        if i == 6:   # resultado "funcional + estrutural": uniao das fronteiras, min. 1 km, max. 20 km (como os demais)
            ns.update(SUBSEGMENTAR_COMB=False, FUNDIR_COMB=False, MIN_COMP_COMB_KM=MIN_COMP_KM, reconciliar_combinada=reconciliar_uniao)
            log(f'resultado = uniao funcional + estrutural (min {MIN_COMP_KM} km, max {MAX_COMP_KM} km)')
        if i == 3:   # depois da leitura: so os SREs das SITUACOES, antes de qualquer calibracao
            ns['ATRIB_ENTRADA'] = atributos_entrada(ns['INPUT_FILE'])
            eleg = set(sres_elegiveis(ns['ATRIB_ENTRADA']))
            ns['SRES_ELEGIVEIS'] = eleg
            antes = len(ns['sres'])
            # o filtro e pelo SRE do shape (sre_base): numa duplicada as duas pistas (SRE + C/D) entram juntas
            ns['df'] = ns['df'][ns['df']['sre_base'].isin(eleg)].reset_index(drop=True)
            ns['sres'] = sorted(ns['df']['sre'].unique().tolist())
            ns['grupos'] = {s: a for s, a in ns['grupos'].items() if s in set(ns['sres'])}
            log(f'filtro {SITUACOES} + {JURISDICAO} + principal={PRINCIPAL}: {len(ns["sres"])} de {antes} series, {len(ns["df"])} intervalos')
            n_pistas = int((ns['df']['sre'] != ns['df']['sre_base']).groupby(ns['df']['sre']).any().sum())
            log(f'  duplicadas: {n_pistas} pistas segmentadas separadamente (SRE + C/D)')
    shutil.rmtree(tmp, ignore_errors=True)
    if ns['SENS_ALVO'] != 'estrutural':
        log("AVISO: SENS_ALVO != 'estrutural'; o site descreve a sensibilidade do beta estrutural")
    return ns


# ── 2. Monta as tabelas ────────────────────────────────────────────────────────
def minusculas(df):
    return df.rename(columns={c: c.lower() for c in df.columns})


def classe_de(valor, param):
    if valor is None or not np.isfinite(valor):
        return 'Sem dado'
    for nome, sup, _ in CLASSES[param]:
        if sup is None or valor <= sup:
            return nome
    return 'Sem dado'


def coords(geom, tol):
    g = geom.simplify(tol, preserve_topology=False) if tol else geom
    if g.is_empty or len(g.coords) < 2:
        g = geom
    return [[round(x, CASAS_COORD), round(y, CASAS_COORD)] for x, y in g.coords]


DESLOC_PISTA_M = 20.0   # duplicada: cada pista e desenhada a 20 m do eixo do shape, do seu lado da via
CRS_METRICO = 'EPSG:31982'   # SIRGAS 2000 / UTM 22S (Goias)


def deslocar_pista(geom, sentido):
    """Linha paralela ao eixo para a pista da duplicada (mao direita: crescente a direita do sentido do km).
    Sem sentido (pista simples) devolve a propria geometria."""
    if sentido is None:
        return geom
    from pyproj import Transformer
    from shapely.ops import transform
    ida = Transformer.from_crs(SHAPE_CRS, CRS_METRICO, always_xy=True).transform
    volta = Transformer.from_crs(CRS_METRICO, SHAPE_CRS, always_xy=True).transform
    d = -DESLOC_PISTA_M if sentido == 'crescente' else DESLOC_PISTA_M   # offset_curve: positivo = esquerda
    try:
        off = transform(ida, geom).offset_curve(d, join_style='mitre', mitre_limit=2.0)
    except Exception:
        return geom
    if off.geom_type != 'LineString' or off.is_empty or len(off.coords) < 2:
        return geom
    off = transform(volta, off)
    p0 = geom.coords[0]
    if (off.coords[-1][0] - p0[0]) ** 2 + (off.coords[-1][1] - p0[1]) ** 2 < (off.coords[0][0] - p0[0]) ** 2 + (off.coords[0][1] - p0[1]) ** 2:
        off = type(off)(list(off.coords)[::-1])   # mantem o km crescendo do inicio para o fim
    return off


def linha_sre(r, s, sentido, geom, med, ref, grupos):
    """Linha da tabela sre para a serie s (SRE ou pista C/D da duplicada) do registro r do shape."""
    m = med.loc[s] if s in med.index else pd.Series(dtype=float)
    c = ref.loc[s] if s in ref.index else None
    row = {
        'sre': s, 'sre_base': r.sre, 'sentido': sentido,
        'rodovia': r.go, 'classe_via': r.classe, 'inicio': r.inicio, 'fim': r.fim,
        'km_inicial': round(float(r.km_inicial), 3), 'km_final': round(float(r.km_final), 3),
        'extensao_km': round(float(r.extensao), 3), 'situacao': r.situacao, 'jurisdicao': r.jurisdicao,
        'regional': int(r.regional) if pd.notna(r.regional) else None, 'trecho': r.trecho,
        'perimetro_urbano': r.perim_urb == 's', 'federal': r.federal if isinstance(r.federal, str) else None,
        'tem_dados': s in grupos,
        'n_intervalos': int(len(grupos[s]['ini'])) if s in grupos else 0,
        'iri_medio': m.get('iri_medio'), 'igg_medio': m.get('igg_medio'), 'd0_medio': m.get('d0_medio'),
        'n_seg_funcional': int(c['quebras_func']) + 1 if c is not None else None,
        'n_seg_estrutural': int(c['quebras_estrut']) + 1 if c is not None else None,
        'n_seg_combinada': int(c['quebras_comb']) + 1 if c is not None else None,
        'beta_estrut': c['beta_estrut'] if c is not None else None,
        'geom_mapa': coords(geom, TOL_GEOM_MAPA) if geom is not None else [],
    }
    for p in ('iri', 'igg', 'd0'):
        row[f'classe_{p}'] = classe_de(row[f'{p}_medio'], p)
    return row


def montar_tabelas(ns):
    df, grupos, sres = ns['df'], ns['grupos'], ns['sres']
    FATORES, PLOTS, I_REF = ns['FATORES'], ns['PLOTS'], ns['I_REF']

    # intervalos de 200 m (sinais usados pelo modelo; *_obs = medido antes da interpolacao)
    cols_bruto = ('sre', 'sre_segmento', 'sentido', 'igg', 'iri_medio', 'd0', 'd20', *CICLOS_ENTRADA, *MEDIDAS_ENTRADA)
    if str(ns['INPUT_FILE']).startswith('db:') or str(ns['INPUT_FILE']).lower().endswith('.parquet'):
        sys.path.insert(0, RAIZ)
        from entrada_dados import ler_entrada   # arquivo parquet ou tabela do banco (db:entrada_segmentacao)
        bruto = ler_entrada(ns['INPUT_FILE'], cols_bruto)
    else:
        bruto = pd.read_excel(ns['INPUT_FILE'], usecols=lambda c: c in cols_bruto)
    bruto['sre'] = ns['chave_pista'](bruto)   # mesma chave da leitura do notebook (pistas da duplicada separadas)
    for c in ('d0', 'd20', *MEDIDAS_ENTRADA):
        if c in bruto.columns:
            bruto[c] = pd.to_numeric(bruto[c], errors='coerce')
    ag = dict(igg_obs=('igg', lambda s: s.notna().any()), iri_obs=('iri_medio', lambda s: s.notna().any()),
              d0_bruto=('d0', 'mean'), d20=('d20', 'mean'))
    for c in MEDIDAS_ENTRADA:   # media do intervalo de 200 m das linhas medidas (NaN fica de fora)
        if c in bruto.columns:
            ag[c] = (c, 'mean')
    for ent, dest in CICLOS_ENTRADA.items():   # ciclo de cada dado (so onde foi medido): ciclos distintos do intervalo, "A / B"
        if ent in bruto.columns:
            ag[dest] = (ent, juntar_ciclos)
    obs = bruto.groupby(['sre', 'sre_segmento']).agg(**ag).reset_index()
    for dest in CICLOS_ENTRADA.values():
        if dest not in obs.columns:
            obs[dest] = None
    for dest in MEDIDAS_ENTRADA:
        if dest not in obs.columns:
            obs[dest] = np.nan
    itv = df.merge(obs, on=['sre', 'sre_segmento'], how='left', validate='1:1')
    itv['ordem'] = itv.groupby('sre').cumcount()
    # raio de curvatura (DNER-ME 024): R = 6250 / (2 (D0 - D20)), em m, so onde D0 e D20 foram medidos e D0 > D20;
    # o resto segue a regra dos demais sinais do notebook: so lacuna de 1 intervalo e preenchida (preencher_lacunas)
    dif = itv['d0_bruto'] - itv['d20']
    itv['raio'] = np.where(dif > 0, 6250.0 / (2.0 * dif), np.nan)
    itv['raio_obs'] = itv['raio'].notna()
    for c in ('raio', 'd20'):
        itv[c] = itv.groupby('sre')[c].transform(ns['preencher_lacunas'])
    intervalo = itv[['sre', 'ordem', 'km_inicial', 'km_final', 'd0', 'igg', 'iri', 'aca', 'd20', 'raio',
                     'd0_obs', 'igg_obs', 'iri_obs', 'raio_obs', *CICLOS_ENTRADA.values(), *MEDIDAS_ENTRADA]].copy()
    for c in ('igg_obs', 'iri_obs', 'raio_obs'):
        intervalo[c] = intervalo[c].fillna(False).astype(bool)
    for c, n in (('km_inicial', 3), ('km_final', 3), ('d0', 2), ('igg', 2), ('iri', 3), ('aca', 2), ('d20', 2), ('raio', 1), ('atr', 3), ('fc_2', 4), ('fc_3', 4)):
        intervalo[c] = intervalo[c].round(n)

    # segmentos, cenarios e auditoria por fator (fator 1 = v8)
    segmento = ciclos_dos_segmentos(minusculas(ns['df_seg_s']), intervalo)
    cenario = minusculas(ns['df_info_s'])
    auditoria = minusculas(ns['df_aud_s'])
    crops = minusculas(ns['TAB_CROPS'])

    # sensibilidade por SRE: forma longa (sre, fator, tipo) + faixa estavel do beta
    conc, tol = ns['concordancia'], ns['SENS_TOL_KM']
    linhas = []
    for s in sres:
        ps = PLOTS[s]
        for t in ns['TIPOS']:
            k = ns['CHAVE_KM'][t]
            kr = ps[I_REF][k]
            for i, f in enumerate(FATORES):
                kc = ps[i][k]
                r_, p_ = conc(kr, kc, tol)
                R = r_ / len(kr) if len(kr) else 1.0
                P = p_ / len(kc) if len(kc) else 1.0
                linhas.append({'sre': s, 'fator': f, 'tipo': t, 'n_segmentos': len(kc) + 1,
                               'quebras_km': [round(float(x), 3) for x in kc],
                               'recall_ref': round(R, 4), 'precisao_ref': round(P, 4),
                               'f1_ref': round(2 * R * P / (R + P), 4) if R + P > 0 else 0.0,
                               'identico_ref': list(kr) == list(kc)})
    sens_fator = pd.DataFrame(linhas)
    cols_sre = ['sre', 'beta_ref', 'K_ref', 'beta_estavel_inf', 'beta_estavel_sup', 'fator_estavel_inf', 'fator_estavel_sup']
    sens_sre = minusculas(ns['SENS_POR_SRE'].reindex(columns=cols_sre + ['tem_d0']))

    sens_rede = ns['SENS_REDE'].copy()
    sens_rede = pd.DataFrame({'fator': sens_rede['fator'],
                              'metricas': [json.loads(r.to_json()) for _, r in sens_rede.drop(columns=['fator']).iterrows()]})
    diag_rede = ns['DIAG_REDE'].round(5)
    calib = ns['CURVA_FUNC'].round(6) if ns['CURVA_FUNC'] is not None else pd.DataFrame(columns=['alpha_km', 'soma_bic', 'quebras_por_km'])

    # SREs: atributos do shape + medias ponderadas por comprimento (so valores medidos) + classes
    # a malha e a dos SREs elegiveis pela entrada; o shape da a geometria e os atributos que a entrada nao tem
    g = gpd.read_file(SHAPE_SRE)
    g['sre'] = g['sre'].astype(str)
    g['geometry'] = shapely.force_2d(g.geometry.values)   # o shape SRE-GO_2026_SET tem Z; o site usa [lon, lat]
    g['go'] = g['go'].map(rodovia_go)   # o shape SRE-GO_2026_SET traz so o numero (338); o site mostra 'GO-338'
    eleg, atrib = ns['SRES_ELEGIVEIS'], ns['ATRIB_ENTRADA']
    if atrib is None:
        g = g[filtro_malha(g)]
    else:   # + SREs da malha do shape sem dados na entrada (aparecem no mapa como "sem dados")
        g = g[g['sre'].isin(eleg) | (filtro_malha(g) & ~g['sre'].isin(atrib.index))].copy()
        for c in ('situacao', 'jurisdicao'):   # valem as da entrada (as mesmas do filtro)
            g[c] = g['sre'].map(atrib[c]).fillna(g[c])
    comp = (intervalo['km_final'] - intervalo['km_inicial']).clip(lower=0)
    medias = {}
    for p, col, ob in (('iri', 'iri', 'iri_obs'), ('igg', 'igg', 'igg_obs'), ('d0', 'd0', 'd0_obs')):
        w = comp.where(intervalo[ob], 0.0)
        num = (intervalo[col].fillna(0) * w).groupby(intervalo['sre']).sum()
        den = w.groupby(intervalo['sre']).sum()
        medias[f'{p}_medio'] = (num / den.replace(0, np.nan)).round(3)
    med = pd.DataFrame(medias)
    ref = cenario[cenario['fator'] == 1.0].set_index('sre')

    sre_rows, geom_det = [], {}
    for _, r in g.iterrows():
        geom = r.geometry
        if geom is None or geom.is_empty:
            continue
        # o km cresce do ponto inicial para o final do SRE
        p0, pn = geom.coords[0], geom.coords[-1]
        if (pn[0] - r.lon_inicia) ** 2 + (pn[1] - r.lat_inicia) ** 2 < (p0[0] - r.lon_inicia) ** 2 + (p0[1] - r.lat_inicia) ** 2:
            geom = type(geom)(list(geom.coords)[::-1])
        # duplicada: uma linha por pista (SRE + C/D), desenhada deslocada para o seu lado da via
        pistas = [(r.sre + suf, sent) for suf, sent in (('C', 'crescente'), ('D', 'decrescente')) if r.sre + suf in grupos]
        for s, sentido in pistas or [(r.sre, None)]:
            geom_p = deslocar_pista(geom, sentido)
            sre_rows.append(linha_sre(r, s, sentido, geom_p, med, ref, grupos))
            geom_det[s] = coords(geom_p, TOL_GEOM_DETALHE)
    # SREs elegiveis que nao existem no shape: entram sem geometria (tabela, graficos e exportacoes; fora do mapa)
    sem_shape = sorted(set(eleg) - set(g['sre'])) if atrib is not None else []
    for b in sem_shape:
        a = atrib.loc[b]
        r = pd.Series({'sre': b, 'go': rodovia_go(a.get('rodovia')), 'classe': None, 'inicio': None, 'fim': None,
                       'km_inicial': a['km_inicial'], 'km_final': a['km_final'], 'extensao': a['km_final'] - a['km_inicial'],
                       'situacao': a['situacao'], 'jurisdicao': a['jurisdicao'], 'regional': None,
                       'trecho': a.get('trecho'), 'perim_urb': None, 'federal': None})
        pistas = [(b + suf, sent) for suf, sent in (('C', 'crescente'), ('D', 'decrescente')) if b + suf in grupos]
        for s, sentido in pistas or [(b, None)]:
            row = linha_sre(r, s, sentido, None, med, ref, grupos)
            sre_rows.append(row)
            geom_det[s] = []
    if sem_shape:
        log(f'AVISO: {len(sem_shape)} SREs elegiveis sem geometria no shape {os.path.basename(SHAPE_SRE)} '
            f'(ficam fora do mapa): {", ".join(sem_shape)}')
    sre = pd.DataFrame(sre_rows).replace({np.nan: None})
    sre['geom_detalhe'] = sre['sre'].map(geom_det)

    # km por classe na malha (regional 0) e por regional, com intervalos de 200 m
    reg = sre.set_index('sre')['regional']
    resumo = []
    base = intervalo.assign(comp=comp, regional=intervalo['sre'].map(reg))
    for p, col, ob in (('iri', 'iri', 'iri_obs'), ('igg', 'igg', 'igg_obs'), ('d0', 'd0', 'd0_obs')):
        cls = [classe_de(v, p) if o else 'Sem dado' for v, o in zip(base[col], base[ob])]
        b = base.assign(classe=cls)
        for regional, sub in [(0, b)] + list(b.groupby('regional')):
            for k, v in sub.groupby('classe')['comp'].sum().items():
                resumo.append({'parametro': p, 'regional': int(regional), 'classe': k, 'km': round(float(v), 3)})
    resumo_classes = pd.DataFrame(resumo)

    classe_limite = pd.DataFrame([{'parametro': p, 'ordem': i, 'classe': n, 'limite_sup': sup, 'cor': cor}
                                  for p, lst in CLASSES.items() for i, (n, sup, cor) in enumerate(lst)]
                                 + [{'parametro': p, 'ordem': len(CLASSES[p]), 'classe': 'Sem dado', 'limite_sup': None,
                                     'cor': '#9e9e9e'} for p in CLASSES])

    parametros = pd.DataFrame([
        {'parametro': k, 'valor': str(v)} for k, v in [
            ('INPUT_FILE', ns['INPUT_FILE']), ('SENS_ALVO', ns['SENS_ALVO']),
            ('SENS_FATORES', ', '.join(f'{f:g}' for f in FATORES)),
            ('beta de referencia (fator 1)', round(ns['PEN_REF'], 6)), ('SENS_TOL_KM', ns['SENS_TOL_KM']),
            ('MODEL_FUNC', ns['MODEL_FUNC']), ('MODEL_ESTRUT', f"{ns['MODEL_ESTRUT']} sobre d0 bruto (Biswas & Kuna, 2022)"),
            ('MODO_PENALIDADE', ns['MODO_PENALIDADE']), ('BETA_REDE', round(ns['BETA_REDE'], 4)),
            ('BETA_COTOVELO_REDE', round(ns['BETA_COTOVELO_REDE'], 4)), ('BETA_BIC_3lnN', round(ns['BETA_BIC'], 4)),
            ('BETA_MIN_EF', round(ns['BETA_MIN_EF'], 4)), ('ALPHA_KM_FUNC_OPT', round(ns['ALPHA_KM_FUNC_OPT'], 6)),
            ('MARGEM_PEN / N_CAND_PEN', f"{ns['MARGEM_PEN']} / {ns['N_CAND_PEN']}"),
            ('MIN_SIZE / JUMP', f"{ns['MIN_SIZE']} / {ns['JUMP']}"), ('VAR_FLOOR_FRAC', ns['VAR_FLOOR_FRAC']),
            ('FUNDIR_FUNC / ESTRUT / COMB', f"{ns['FUNDIR_FUNC']} / {ns['FUNDIR_ESTRUT']} / {ns['FUNDIR_COMB']}"),
            ('ALPHA_TESTE', ns['ALPHA_TESTE']), ('BUFFER_KM / MIN_COMP_COMB_KM', f"{ns['BUFFER_KM']} / {ns['MIN_COMP_COMB_KM']}"),
            ('CV_LIMITE', ns['CV_LIMITE']),
        ]])

    if str(ns['INPUT_FILE']).startswith('db:'):   # tabela do banco: hash do conteudo (ordenado) no lugar do hash do arquivo
        sys.path.insert(0, RAIZ)
        from entrada_dados import ler_entrada
        ent = ler_entrada(ns['INPUT_FILE']).sort_values(['sre_segmento', 'sentido']).reset_index(drop=True)
        entrada_sha = hashlib.sha256(pd.util.hash_pandas_object(ent, index=False).values.tobytes()).hexdigest()
    else:
        entrada = os.path.join(RAIZ, ns['INPUT_FILE'])
        entrada_sha = sha256(entrada)
    meta = {
        'gerado_em': datetime.now().isoformat(timespec='seconds'),
        'notebook': os.path.basename(NOTEBOOK), 'notebook_sha256': sha256(NOTEBOOK),
        'entrada': ns['INPUT_FILE'], 'entrada_sha256': entrada_sha,
        'shape_sre': os.path.basename(SHAPE_SRE),
        'fatores': FATORES, 'fator_referencia': 1.0,
        'beta_rede': round(ns['BETA_REDE'], 4), 'beta_min': round(ns['BETA_MIN_EF'], 4),
        'beta_bic': round(ns['BETA_BIC'], 4), 'alpha_km_func': round(ns['ALPHA_KM_FUNC_OPT'], 6),
        'min_size': ns['MIN_SIZE'], 'cv_limite': ns['CV_LIMITE'], 'sens_tol_km': ns['SENS_TOL_KM'],
        'n_sres': len(sres), 'n_intervalos': int(len(intervalo)),
        'n_pistas_duplicadas': int(sre['sentido'].notna().sum()),
        'pistas': 'duplicadas segmentadas por pista: sre = SRE + C (crescente) ou D (decrescente)', 'situacoes': list(SITUACOES), 'min_comp_km': MIN_COMP_KM, 'max_comp_km': MAX_COMP_KM, 'jurisdicao': JURISDICAO, 'principal': PRINCIPAL,
    }
    meta_df = pd.DataFrame([{'chave': k, 'valor': json.dumps(v)} for k, v in meta.items()])

    return {
        'sre': sre, 'intervalo': intervalo, 'segmento': segmento, 'cenario': cenario, 'auditoria': auditoria,
        'crops': crops, 'sens_fator': sens_fator, 'sens_sre': sens_sre, 'sens_rede': sens_rede,
        'diag_rede': diag_rede, 'calib_func': calib, 'resumo_classes': resumo_classes,
        'classe_limite': classe_limite, 'parametro': parametros, 'meta': meta_df,
    }, meta


# ── 3. Gravacao ───────────────────────────────────────────────────────────────
def limpar(v):
    """NaN/inf -> None e tipos numpy -> python, recursivo (para JSON)."""
    if isinstance(v, dict):
        return {k: limpar(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, np.ndarray)):
        return [limpar(x) for x in v]
    if isinstance(v, (np.bool_,)):
        return bool(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        return float(v) if np.isfinite(v) else None
    return v


def registros(df, sem=()):
    return [limpar({k: v for k, v in r.items() if k not in sem}) for r in df.to_dict('records')]


COLS_JSON = {'sre': ('geom_mapa', 'geom_detalhe'), 'sens_fator': ('quebras_km',), 'sens_rede': ('metricas',)}

# mesma ordem do ORDER BY das funcoes dados_rede()/dados_sre() (migracao *_api.sql)
ORDEM = {'sre': ['sre'], 'intervalo': ['sre', 'ordem'], 'segmento': ['sre', 'fator', 'tipo', 'seg_id'],
         'cenario': ['sre', 'fator'], 'auditoria': ['sre', 'fator'], 'crops': ['sre', 'k_quebras'],
         'sens_fator': ['sre', 'fator', 'tipo'], 'sens_rede': ['fator'], 'diag_rede': ['beta'],
         'calib_func': ['alpha_km'], 'resumo_classes': ['parametro', 'regional', 'classe'],
         'classe_limite': ['parametro', 'ordem'], 'parametro': ['parametro']}


def esvaziar(pasta):
    """Apaga os arquivos da pasta (recursivo) e mantem as pastas: o OneDrive bloqueia remover pastas sincronizadas."""
    os.makedirs(pasta, exist_ok=True)
    for raiz, _, arquivos in os.walk(pasta):
        for nome in arquivos:
            os.remove(os.path.join(raiz, nome))


def gravar_banco(tabs, meta):
    esvaziar(SAIDA_DB)
    for nome, t in tabs.items():
        t2 = t.copy()
        for c in COLS_JSON.get(nome, ()):   # listas/dicts vao como texto JSON (jsonb no banco)
            t2[c] = t2[c].map(lambda v: json.dumps(limpar(v), ensure_ascii=False) if isinstance(v, (list, dict)) else None)
        t2.to_parquet(os.path.join(SAIDA_DB, f'{nome}.parquet'), index=False)
    with open(os.path.join(SAIDA_DB, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump(limpar(meta), f, ensure_ascii=False, indent=1)
    log(f'banco: {len(tabs)} tabelas em {SAIDA_DB}')


def ler_banco():
    tabs = {}
    for f in os.listdir(SAIDA_DB):
        if f.endswith('.parquet'):
            nome = f[:-8]
            t = pd.read_parquet(os.path.join(SAIDA_DB, f))
            for c in COLS_JSON.get(nome, ()):
                t[c] = t[c].map(lambda v: json.loads(v) if isinstance(v, str) else None)
            tabs[nome] = t
    return tabs, json.load(open(os.path.join(SAIDA_DB, 'meta.json'), encoding='utf-8'))


def gravar_site(tabs, meta):
    """site/dados-local/: mesmo conteudo e ordem de dados_rede() e dados_sre()."""
    tabs = {k: (t.sort_values(ORDEM[k], kind='stable').reset_index(drop=True) if k in ORDEM else t) for k, t in tabs.items()}
    esvaziar(SAIDA_SITE)
    os.makedirs(os.path.join(SAIDA_SITE, 'sre'), exist_ok=True)
    rede = {
        'meta': limpar(meta),
        'sres': registros(tabs['sre'], sem=('geom_detalhe',)),
        'resumo_classes': registros(tabs['resumo_classes']),
        'classe_limite': registros(tabs['classe_limite']),
        'sens_rede': registros(tabs['sens_rede']),
        'diag_rede': registros(tabs['diag_rede']),
        'calib_func': registros(tabs['calib_func']),
        'parametros': registros(tabs['parametro']),
    }
    with open(os.path.join(SAIDA_SITE, 'rede.json'), 'w', encoding='utf-8') as f:
        json.dump(rede, f, ensure_ascii=False, separators=(',', ':'))
    # mesmo formato de segmentos_rede(p_tipo): segmentos do modelo atual da malha, para o zoom intermediario
    ref = tabs['segmento'][tabs['segmento']['fator'] == 1.0]
    for tipo, t in ref.groupby('tipo'):
        linhas = [limpar([r.sre, r.seg_id, r.km_inicial, r.km_final, r.d0_medio, r.igg_medio, r.iri_medio]) for r in t.itertuples()]
        with open(os.path.join(SAIDA_SITE, f'segmentos_{tipo}.json'), 'w', encoding='utf-8') as f:
            json.dump(linhas, f, ensure_ascii=False, separators=(',', ':'))
        # mesmo formato de segmentos_rede_completo(p_tipo): todas as estatisticas, para o download da malha
        campos = ['sre', 'seg_id', 'km_inicial', 'km_final', 'comprimento_km', 'n_intervalos', 'd0_medio', 'd0_desvio', 'd0_erro_padrao', 'd0_cv',
                  'd0_frac_medido', 'igg_medio', 'igg_desvio', 'igg_cv', 'iri_medio', 'iri_desvio', 'iri_cv', 'coerente',
                  'ciclo_iri', 'ciclo_igg', 'ciclo_d0', 'atr_medio', 'fc2_medio', 'fc3_medio', 'atr_desvio']
        completo = [limpar([getattr(r, c) for c in campos]) for r in t.itertuples()]
        with open(os.path.join(SAIDA_SITE, f'segmentos_completo_{tipo}.json'), 'w', encoding='utf-8') as f:
            json.dump(completo, f, ensure_ascii=False, separators=(',', ':'))
    por ={k: dict(tuple(tabs[k].groupby('sre', sort=False))) for k in
           ('intervalo', 'segmento', 'cenario', 'auditoria', 'crops', 'sens_fator')}
    sens_sre = tabs['sens_sre'].set_index('sre')
    vazio = pd.DataFrame()
    for _, r in tabs['sre'].iterrows():
        s = r['sre']
        pac = {'sre': limpar({k: v for k, v in r.items() if k != 'geom_mapa'})}
        for chave, tab in (('intervalos', 'intervalo'), ('segmentos', 'segmento'), ('cenarios', 'cenario'),
                           ('auditoria', 'auditoria'), ('crops', 'crops'), ('sens_fator', 'sens_fator')):
            pac[chave] = registros(por[tab].get(s, vazio), sem=('sre',))
        pac['sens_sre'] = limpar(sens_sre.loc[s].to_dict()) if s in sens_sre.index else None
        with open(os.path.join(SAIDA_SITE, 'sre', f'{s}.json'), 'w', encoding='utf-8') as f:
            json.dump(pac, f, ensure_ascii=False, separators=(',', ':'))
    log(f'site local: {len(tabs["sre"])} SREs em {SAIDA_SITE}')


if __name__ == '__main__':
    t0 = time.time()
    if '--so-site' in sys.argv:   # regrava site/dados-local/ a partir de supabase/dados/, sem rodar o modelo
        gravar_site(*ler_banco())
    else:
        ns = rodar_notebook()
        tabs, meta = montar_tabelas(ns)
        for k, t in tabs.items():
            log(f'  {k:15s} {len(t):>8d} linhas')
        gravar_banco(tabs, meta)
        gravar_site(tabs, meta)
    log(f'concluido em {time.time() - t0:.0f}s')
