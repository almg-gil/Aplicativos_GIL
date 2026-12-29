"""Extrator do Diario do Executivo (HTML), separado da integracao com planilhas.

O parser offline foi validado com o HTML renderizado de 29/12/2026.
A navegacao por data ainda deve ser validada no Streamlit com o portal real.
"""
from datetime import date
import json
import re
import unicodedata
from urllib.parse import urlencode, urlparse

import pandas as pd
from lxml import html

DATA_TRANSICAO = date(2026, 12, 29)
BASE = "https://www.jornalminasgerais.mg.gov.br/edicao-do-dia"
COLUNAS = ["Página", "Coluna", "Sanção", "Tipo", "Número", "Alterações",
           "Observação", "Ano"]
MESES = ("janeiro fevereiro marco abril maio junho julho agosto setembro "
         "outubro novembro dezembro").split()
TIPOS = {"lei": "LEI", "lei complementar": "LCP", "decreto": "DEC",
         "decreto ne": "DNE"}
TIPO = r"LEI\s+COMPLEMENTAR|DECRETO\s+NE|LEI|DECRETO"
NUM = r"\d+(?:\.\d{3})*"
DATA = r"(\d{1,2})(?:º)?\s+DE\s+([A-ZÇÃÉÍÓÔÚ]+)\s+DE\s+(\d{4})"
EPIGRAFE = re.compile(
    rf"^\s*(\*)?\s*({TIPO})\s+N\s*[.º°o]*\s*({NUM})\s*,?\s*DE\s+{DATA}\s*[.\s]*$",
    re.I)
REFERENCIA = re.compile(
    rf"\b({TIPO})\s+N\s*[.º°o]*\s*({NUM})(?![\d.])"
    rf"(?:\s*/\s*(\d{{4}})|\s*,?\s*de\s+{DATA})?",
    re.I)
COMANDO = re.compile(
    r"\b(?:revog\w*|alter(?:a|am|ad[oa]s?)|acrescent\w*|acrescid[oa]s?|"
    r"d[áã]o?\s+nova\s+redação|passa[m]?\s+a\s+vigorar|"
    r"torna[m]?\s+sem\s+efeito|prorrog\w*)\b", re.I)
# A orientação é identificar alterações expressas. Casos ambíguos exigem revisão.


def normalizar(texto):
    return " ".join("".join(
        c for c in unicodedata.normalize("NFD", str(texto))
        if unicodedata.category(c) != "Mn"
    ).lower().split())


def texto(elemento):
    return " ".join(elemento.text_content().split())


def classe(nome):
    return f"contains(concat(' ',normalize-space(@class),' '),' {nome} ')"


def montar_url_edicao(data_jornal):
    """Usa somente a data; o portal deve resolver os IDs da edição/caderno."""
    dados = {"dataPublicacaoSelecionada": f"{data_jornal:%Y-%m-%d}T03:00:00.000Z"}
    return BASE + "?" + urlencode({"dados": json.dumps(dados, separators=(",", ":"))})


def _cabecalho_valido(doc, data_jornal):
    cab = doc.xpath(f"//header[{classe('jornal-html__cabecalho')}]")
    if len(cab) != 1:
        raise ValueError("Não foi encontrado o cabeçalho do jornal HTML.")
    h2 = cab[0].xpath("./h2")
    if not h2 or normalizar(texto(h2[0])) != "diario do executivo":
        raise ValueError("O caderno carregado não é o Diário do Executivo.")
    ed = cab[0].xpath(f".//p[{classe('jornal-html__edicao')}]")
    if not ed:
        raise ValueError("O cabeçalho não informa a data da edição.")
    data_texto = normalizar(texto(ed[0]))
    esperado = f"{data_jornal.day} de {MESES[data_jornal.month - 1]} de {data_jornal.year}"
    if not re.search(r"(?<!\d)0?" + re.escape(esperado) + r"(?!\d)", data_texto):
        raise ValueError(f"A edição carregada não corresponde a {data_jornal:%d/%m/%Y}.")


def _secoes(doc):
    return [(a, normalizar(texto(a.xpath(f"./h4[{classe('materia-html__secao')}]")[0]))
             if a.xpath(f"./h4[{classe('materia-html__secao')}]") else "")
            for a in doc.xpath(f"//article[{classe('materia-html')}]")]


def _blocos(doc):
    """Retém apenas o conteúdo das matérias da seção Leis e Decretos."""
    secoes = _secoes(doc)
    blocos = []
    iniciou = False
    terminou = False
    for a, secao in secoes:
        if secao == "leis e decretos":
            iniciou = True
            blocos.extend(a.xpath(f".//div[{classe('materia-html__conteudo')}]"))
        elif iniciou:
            terminou = True
            break
    return blocos, terminou


def _paragrafos(bloco):
    # text_content preserva palavras separadas por spans; não concatena
    # parágrafos distintos. Títulos em p/h1..h6 são reconhecidos.
    return [t for e in bloco.xpath(".//p|.//h1|.//h2|.//h3|.//h4|.//h5|.//h6")
            if (t := texto(e))]


def _alteracoes(paragrafos, tipo, numero):
    encontrados = []
    for p in paragrafos:
        comandos = list(COMANDO.finditer(p))
        if not comandos:
            continue
        # Delimita por cláusula, sem atravessar referências de fundamento.
        for trecho in re.split(r";|(?<!\d)\.\s+(?=[A-ZÁÉÍÓÚ])", p):
            comandos = list(COMANDO.finditer(trecho))
            if not comandos:
                continue
            if re.search(r"\b(?:nos termos|tendo em vista|considerando|em conformidade)\b", trecho, re.I):
                # Evita confundir fundamento jurídico e norma alterada.
                continue
            candidatos = list(REFERENCIA.finditer(trecho))
            if not candidatos:
                continue
            revoga = any(m.group().lower().startswith("revog") for m in comandos)
            if not revoga:
                candidatos = [min(candidatos, key=lambda m: min(abs(m.start()-c.start()) for c in comandos))]
            for m in candidatos:
                sigla = TIPOS[normalizar(m.group(1))]
                n = m.group(2).replace(".", "")
                ano = m.group(3) or m.group(6) or ""
                if sigla == tipo and n == numero:
                    continue
                if sigla == "DEC" and n == "48589" and not ano:
                    ano = "2023"  # regra já existente na GIL
                chave = f"{sigla} {n}" + (f" {ano}" if ano else "")
                if chave not in encontrados:
                    encontrados.append(chave)
    return encontrados


def parse_html(conteudo, data_jornal):
    """Transforma um HTML renderizado completo da seção em DataFrame GIL."""
    doc = html.fromstring(conteudo)
    _cabecalho_valido(doc, data_jornal)
    blocos, terminou = _blocos(doc)
    mais = doc.xpath(f"//button[@data-test-id='btn-carregar-mais']")
    if not blocos:
        raise ValueError("Seção Leis e Decretos não encontrada; confira a edição manualmente.")
    if mais and not terminou:
        raise ValueError("Seção possivelmente incompleta: ainda há matérias a carregar.")
    registros = []
    for bloco in blocos:
        paras = _paragrafos(bloco)
        matches = [(i, EPIGRAFE.fullmatch(p)) for i, p in enumerate(paras)]
        matches = [(i, m) for i, m in matches if m]
        if not matches:
            raise ValueError("Matéria da seção Leis e Decretos sem epígrafe reconhecida.")
        # Se houver epígrafes parecidas mas fora do formato, não omitir silenciosamente.
        pos_validas = {i for i, _ in matches}
        for i, p in enumerate(paras):
            if i not in pos_validas and re.match(r"^\*?\s*(?:LEI|DECRETO)\s+(?:COMPLEMENTAR\s+|NE\s+)?N[º°.]?\s*\d", p):
                raise ValueError("Epígrafe normativa não reconhecida: " + p[:180])
        for j, (i, m) in enumerate(matches):
            fim = matches[j+1][0] if j+1 < len(matches) else len(paras)
            estrela, tipo_raw, num_raw, dia, mes, ano = m.groups()
            tipo, numero = TIPOS[normalizar(tipo_raw)], num_raw.replace(".", "")
            mes_num = MESES.index(normalizar(mes)) + 1
            sancao = date(int(ano), mes_num, int(dia)).strftime("%d/%m/%Y")
            alts = _alteracoes(paras[i+1:fim], tipo, numero)
            registros.append({"Página": 1, "Coluna": 1, "Sanção": sancao,
                              "Tipo": tipo, "Número": numero, "Ano": ano,
                              "Alterações": alts[0] if alts else "",
                              "Observação": "*Retificação" if estrela else ""})
            for alt in alts[1:]:
                registros.append(dict.fromkeys(COLUNAS, "") | {"Página": 1, "Coluna": 1, "Alterações": alt})
    if not registros:
        raise ValueError("Nenhuma norma reconhecida. Não grave uma planilha vazia automaticamente.")
    return pd.DataFrame(registros, columns=COLUNAS)


def coletar_executivo_html(data_jornal, url_edicao=None, timeout_ms=30000):
    """Retorna (DataFrame, URL final válida). Requer Playwright já instalado.

    A URL completa pode ser fornecida manualmente se o portal não resolver
    os IDs quando recebe só a data. O cabeçalho é validado antes da extração.
    """
    from playwright.sync_api import sync_playwright
    url = url_edicao or montar_url_edicao(data_jornal)
    u = urlparse(url)
    if u.scheme != "https" or u.netloc != "www.jornalminasgerais.mg.gov.br" or u.path != "/edicao-do-dia":
        raise ValueError("Utilize a URL oficial da edição do dia.")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(locale="pt-BR")
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.locator("header.jornal-html__cabecalho").wait_for(timeout=timeout_ms)
            page.locator("article.materia-html .materia-html__conteudo").first.wait_for(timeout=timeout_ms)
            # Carrega novas matérias só quando necessário para concluir a seção.
            for _ in range(50):
                conteudo = page.content()
                doc = html.fromstring(conteudo)
                _cabecalho_valido(doc, data_jornal)
                blocos, terminou = _blocos(doc)
                botao = page.locator('[data-test-id="btn-carregar-mais"]')
                if terminou or not botao.count() or not botao.is_visible():
                    return parse_html(conteudo, data_jornal), page.url
                n = page.locator("article.materia-html").count()
                botao.click(timeout=timeout_ms)
                page.wait_for_function(
                    "(n) => document.querySelectorAll('article.materia-html').length > n || !document.querySelector('[data-test-id=btn-carregar-mais]')",
                    arg=n, timeout=timeout_ms)
            raise RuntimeError("Limite de paginação atingido; seção não confirmada como completa.")
        finally:
            browser.close()


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, help="AAAA-MM-DD")
    parser.add_argument("--html", help="Arquivo local com HTML renderizado")
    parser.add_argument("--url", help="URL completa da edição oficial")
    parser.add_argument("--csv", default="resultado_executivo.csv")
    args = parser.parse_args()
    data_jornal = date.fromisoformat(args.data)
    if args.html:
        df = parse_html(Path(args.html).read_text(encoding="utf-8-sig"), data_jornal)
    else:
        df, url = coletar_executivo_html(data_jornal, args.url)
        print("URL:", url)
    print(df.to_string(index=False))
    df.to_csv(args.csv, sep=";", index=False, encoding="utf-8-sig")
