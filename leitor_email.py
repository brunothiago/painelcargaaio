"""
Leitura dos e-mails de AIO da Caixa (GEPAC), em qualquer das formas em que chegam:

  - encaminhados no corpo, um a um (formato antigo: "Instrumento / TC / Município beneficiado");
  - anexados (.eml) num só e-mail, ex. "AIO - lote 15/12";
  - formato do SIARG (dez/2026): "Instrumento / Operação / Recebedor", sem TC nem objeto, às vezes
    com marcadores "·", ou "Instrumento: Termo de Compromisso (7AACEM)".

Cada mensagem é classificada pelo que vem PRIMEIRO no texto (o resto é histórico citado):
  PEDIDO        pedido de AIO
  COMPLEMENTO   resposta a pendência de um pedido anterior (não é pedido novo). Os dados e a data
                vêm do pedido original citado no fim da mensagem
  EXCLUSAO      "Solicitamos desconsiderar a mensagem abaixo": anula o pedido citado

Instrumentos novos do Transferegov têm letras (7AACEM). Mesma regra de norm_instrumento no painelAIO
(python/comum.py, sql/02_triggers_rpc.sql e docs/js/caixa.js): mudou aqui, mude lá.
"""

import email
import email.policy
import html as html_module
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

TZ_BR = ZoneInfo("America/Sao_Paulo")
MESES = {m: i for i, par in enumerate((
    ("janeiro", "january"), ("fevereiro", "february"), ("março", "marco", "march"), ("abril", "april"),
    ("maio", "may"), ("junho", "june"), ("julho", "july"), ("agosto", "august"),
    ("setembro", "september"), ("outubro", "october"), ("novembro", "november"), ("dezembro", "december"),
), 1) for m in par}

RE_EXCLUSAO = re.compile(r"desconsiderar\s+a\s+mensagem|exclus[ãa]o\s+d[ea]\s+mensagem", re.I)
RE_COMPLEMENTO = re.compile(
    r"esclarecimentos\s+complementares|documenta[çc][ãa]o\s+complementar|"
    r"pend[êe]ncias?\s+(?:anteriormente\s+)?apontadas?[\s\S]{0,200}?(?:atendidas?|sanadas?)", re.I)
RE_INSTRUMENTO = re.compile(r"Instrumento\s*:\s*(?:Termo de Compromisso\s*)?\(?\s*([0-9][0-9A-Z]{5})\b", re.I)
RE_REFERENCIA = re.compile(r"Refer[êe]ncia\s*[:\-]\s*([0-9][0-9A-Z]{5})\b", re.I)
RE_CABECALHO = re.compile(r"(?:^|\n)[ \t>]*(?:De|From)\s*:\s*([^\n]+)\n(?:[^\n]*\n){0,3}?"
                          r"[ \t>]*(?:Enviad[ao](?:\s+em)?|Data|Date|Sent)\s*:\s*([^\n]+)", re.I)

# texto até o fim da linha
_LINHA = r"\s*:[ \t]*([^\n]+)"
CAMPOS = {
    "tc": r"\bTC\s*:\s*(\d+)",
    "operacao": r"Opera[çc][ãa]o\s*:\s*0*(\d+)",
    "recebedor": r"Recebedor(?:/Tomador)?" + _LINHA,
    "municipio_beneficiado": r"Munic[íi]pio beneficiado" + _LINHA,
    "data_assinatura": r"Data de assinatura\s*:\s*(\d{2}/\d{2}/\d{4})",
    "data_retirada_suspensiva": r"Data de Retirada da Suspensiva\s*:\s*(\d{2}/\d{2}/\d{4})",
    "data_vigencia": r"Data de vig[êe]ncia\s*:\s*(\d{2}/\d{2}/\d{4})",
    "valor_investimento": r"Valor de Investimento\s*:\s*(?:R\$)?\s*([\d.,]+)",
    "valor_repasse": r"Valor de repasse\s*:\s*(?:R\$)?\s*([\d.,]+)",
    "objeto": r"Objeto\s*:\s*([\s\S]+?)(?=\n\s*Programa|\n\s*A[çc][ãa]o)",
    "programa": r"Programa" + _LINHA,
    "acao_orcamentaria": r"A[çc][ãa]o Or[çc]ament[áa]ria" + _LINHA,
}


@dataclass
class Mensagem:
    id: str                       # id do Gmail, ou Message-ID do anexo
    assunto: str
    remetente: str
    data: datetime | None
    texto: str
    origem: str = "corpo"         # corpo | anexo


@dataclass
class Leitura:
    tipo: str                     # PEDIDO | COMPLEMENTO | EXCLUSAO | OUTRO
    msg: Mensagem
    instrumento: str | None = None
    campos: dict = field(default_factory=dict)
    data_pedido: datetime | None = None


def norm_instrumento(v):
    """'985333/2025' -> '985333'; '7aacem' -> '7AACEM'; 'TC 985333' -> '985333'."""
    s = re.sub(r"[^0-9A-Z]", "", str(v or "").split("/")[0].upper())
    if re.fullmatch(r"[0-9][0-9A-Z]{5}", s):
        return s
    return re.sub(r"\D", "", s) or None


# ---------------------------------------------------------------- texto e datas
def html_para_texto(h):
    h = re.sub(r"(?is)<(style|script|head)\b.*?</\1\s*>", "", h)
    h = re.sub(r"[\r\n]+", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(?:p|div|tr|li|h\d)\s*>", "\n", h)
    return html_module.unescape(re.sub(r"<[^>]+>", "", h))


def limpar(t):
    t = re.sub(r"[ \t\xa0​]+", " ", t.replace("\r\n", "\n").replace("\r", "\n"))
    t = re.sub(r"\n[ ]*[·•\-\*][ ]+", "\n", t)      # marcador de lista
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def ler_data(t):
    """Data de cabeçalho citado, em português ou inglês, convertida para Brasília."""
    t = re.sub(r"\s+", " ", t).strip()
    dia = mes = ano = None
    m = re.search(r"(\d{1,2})(?: de)? ([a-zç]+)(?: de)? (\d{4})", t, re.I)
    if m and m.group(2).lower() in MESES:
        dia, mes, ano = int(m.group(1)), MESES[m.group(2).lower()], int(m.group(3))
    else:
        m = re.search(r"([a-z]+) (\d{1,2}),? (\d{4})", t, re.I)
        if m and m.group(1).lower() in MESES:
            dia, mes, ano = int(m.group(2)), MESES[m.group(1).lower()], int(m.group(3))
        else:
            m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", t)
            if not m:
                return None
            dia, mes, ano = (int(x) for x in m.groups())
    h = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?", t[m.end():], re.I)
    hora, minuto, seg = (int(h.group(1)), int(h.group(2)), int(h.group(3) or 0)) if h else (0, 0, 0)
    if h and h.group(4):
        hora = hora % 12 + (12 if h.group(4).upper() == "PM" else 0)
    fuso = re.search(r"\((?:UTC|GMT)\s*([+-])(\d{1,2}):?(\d{2})\)", t, re.I)
    try:
        dt = datetime(ano, mes, dia, hora, minuto, seg, tzinfo=TZ_BR)
    except ValueError:
        return None
    if fuso:
        d = timedelta(hours=int(fuso.group(2)), minutes=int(fuso.group(3)))
        dt = dt.replace(tzinfo=timezone(d if fuso.group(1) == "+" else -d)).astimezone(TZ_BR)
    return dt


def _data_cab(v):
    try:
        return parsedate_to_datetime(str(v)).astimezone(TZ_BR)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- abrir mensagens
def _corpo(m):
    b = m.get_body(("html", "plain"))
    if b is None:
        return ""
    t = b.get_content()
    return limpar(html_para_texto(t) if b.get_content_type() == "text/html" else t)


def abrir(raw, id_gmail):
    """Devolve a mensagem e, se houver, os e-mails anexados a ela."""
    m = email.message_from_bytes(raw, policy=email.policy.default)
    saida = [Mensagem(id_gmail, str(m["subject"] or ""), str(m["from"] or ""), _data_cab(m["date"]), _corpo(m))]
    for parte in m.iter_attachments():
        if parte.get_content_type() == "message/rfc822":
            anexo = parte.get_payload(0)
        elif (parte.get_filename() or "").lower().endswith(".eml"):
            anexo = email.message_from_bytes(parte.get_payload(decode=True) or b"", policy=email.policy.default)
        else:
            continue
        mid = re.sub(r"\s+", "", str(anexo["message-id"] or "")).strip("<>")
        saida.append(Mensagem((mid or f"{id_gmail}#{len(saida)}")[:200], str(anexo["subject"] or ""),
                              str(anexo["from"] or ""), _data_cab(anexo["date"]), _corpo(anexo), "anexo"))
    return saida


# ---------------------------------------------------------------- interpretar
def _municipio_uf(v):
    v = re.sub(r"\s+", " ", v).strip(" .;")
    v = re.sub(r"^(?:prefeitura municipal|munic[íi]pio)\s+d[eoa]s?\s+", "", v, flags=re.I)
    m = re.match(r"(.+?)\s*[/\-–]\s*([A-Z]{2})$", v)
    return (m.group(1).strip(), m.group(2)) if m else (v, None)


def _valor(v):
    try:
        return float(v.rstrip(".,").replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _data(v):
    try:
        return datetime.strptime(v, "%d/%m/%Y").date()
    except ValueError:
        return None


def _blocos(texto):
    """Trechos que começam em 'Instrumento:' e acabam no próximo cabeçalho citado."""
    for ini in RE_INSTRUMENTO.finditer(texto):
        bloco = texto[ini.start():ini.start() + 3000]
        prox = RE_CABECALHO.search(bloco)
        yield ini, bloco[:prox.start()] if prox else bloco


def extrair_campos(texto, assunto=""):
    """Campos do primeiro bloco com TC ou operação (sem nenhum, do primeiro bloco). '_pos' = onde começa."""
    blocos = list(_blocos(texto))
    if not blocos:
        return {}
    ini, bloco = next((x for x in blocos if re.search(CAMPOS["tc"], x[1], re.I)
                       or re.search(CAMPOS["operacao"], x[1], re.I)), blocos[0])
    b = {}
    for campo, padrao in CAMPOS.items():
        m = re.search(padrao, bloco, re.I)
        if m:
            b[campo] = re.sub(r"\s+", " ", m.group(1)).strip()
    c = {"_pos": ini.start(), "instrumento": norm_instrumento(ini.group(1)), "tc": b.get("tc") or b.get("operacao")}
    for k in ("recebedor", "municipio_beneficiado", "objeto", "programa", "acao_orcamentaria"):
        c[k] = b.get(k)
    for k in ("data_assinatura", "data_retirada_suspensiva", "data_vigencia"):
        c[k] = _data(b[k]) if k in b else None
    for k in ("valor_investimento", "valor_repasse"):
        c[k] = _valor(b[k]) if k in b else None
    c["municipio"], c["uf"] = _municipio_uf(b.get("municipio_beneficiado") or b.get("recebedor") or "")
    c["municipio"] = c["municipio"] or None
    m = re.match(r"(\d+)\s*-\s*(.+)", c["programa"] or "")
    c["programa_codigo"], c["programa_descricao"] = m.groups() if m else (None, c["programa"])
    if not c["programa"] and re.search(r"FNHIS\s*Sub\s*50", assunto, re.I):
        c["programa_descricao"] = "Minha Casa, Minha Vida - MCMV FNHIS Sub 50"
    return c


def interpretar(msg):
    t = msg.texto
    inst = RE_INSTRUMENTO.search(t)
    pos = inst.start() if inst else len(t)
    antes = t[:pos]
    campos = extrair_campos(t, msg.assunto)
    cabecalhos = [(m.group(1), ler_data(m.group(2))) for m in RE_CABECALHO.finditer(t[:campos.pop("_pos", len(t))])]
    da_gepac = [d for de, d in cabecalhos if re.search(r"gepac", de, re.I) and d]
    ref = RE_REFERENCIA.search(msg.assunto)
    instrumento = campos.get("instrumento") or (norm_instrumento(ref.group(1)) if ref else None)

    exc, com = RE_EXCLUSAO.search(antes), RE_COMPLEMENTO.search(antes)
    if exc and com and com.start() < exc.start():   # exclusão só citada no histórico
        exc = None
    if exc or RE_EXCLUSAO.search(msg.assunto):
        tipo, data = "EXCLUSAO", (da_gepac[-1] if da_gepac else msg.data)
    elif com:
        tipo, data = "COMPLEMENTO", (da_gepac[-1] if da_gepac else None)
    elif inst and campos.get("tc"):
        tipo = "PEDIDO"
        # anexo: a data é a do próprio e-mail; encaminhado no corpo: a do cabeçalho citado da GEPAC
        data = msg.data if msg.origem == "anexo" else (da_gepac[-1] if da_gepac else msg.data)
    else:
        tipo, data = "OUTRO", msg.data
    return Leitura(tipo, msg, instrumento, campos, data)
