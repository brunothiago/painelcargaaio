#!/usr/bin/env python3
"""
=============================================================================
PIPELINE AIO — Gmail (GEPAC07) → PostgreSQL
=============================================================================

Lê emails de Autorização de Início de Execução (AIO) encaminhados para
cgpac.mcid@gmail.com, extrai os dados do corpo do email da Caixa (GEPAC07)
e grava na tabela se_cgpac.aio_solicitacoes.

Comandos:
    python3 aio_pipeline.py                  # busca últimos 2 dias e grava
    python3 aio_pipeline.py --dias 7         # busca últimos 7 dias
    python3 aio_pipeline.py --dry-run          # só mostra o que leu (não grava)
    python3 aio_pipeline.py --dias 7 --atualizar   # atualiza registros já importados

Configuração: arquivo config.env (banco + token Gmail).
Manual para leigos: MANUAL.md
=============================================================================
"""

import argparse
import base64
import logging
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from leitor_email import abrir, interpretar, norm_instrumento

# =============================================================================
# 1. CONFIGURAÇÃO — lê config.env na pasta do projeto
# =============================================================================

_SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(_SCRIPT_DIR / "config.env")

DB_SCHEMA = os.getenv("DB_SCHEMA", "se_cgpac")

LOG_DIR = Path.home() / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_DIR / "aio_pipeline.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("aio_pipeline")

# Escopos e regex usados no pipeline
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
GMAIL_TOKEN_URI = "https://oauth2.googleapis.com/token"
# Cota do Gmail por minuto: a biblioteca espera e tenta de novo (429/403 rateLimitExceeded)
GMAIL_RETRIES = 8
_TZ_BR = ZoneInfo("America/Sao_Paulo")


# =============================================================================
# 2. AUTENTICAÇÃO GMAIL — usa refresh token salvo no config.env
#    (gerado uma vez com gerar_token.py)
# =============================================================================

def get_gmail_service():
    """Conecta ao Gmail usando GMAIL_REFRESH_TOKEN do config.env."""
    refresh = os.getenv("GMAIL_REFRESH_TOKEN", "").strip()
    client_id = os.getenv("GMAIL_CLIENT_ID", "").strip()
    client_secret = os.getenv("GMAIL_CLIENT_SECRET", "").strip()

    faltando = [k for k, v in (
        ("GMAIL_REFRESH_TOKEN", refresh),
        ("GMAIL_CLIENT_ID", client_id),
        ("GMAIL_CLIENT_SECRET", client_secret),
    ) if not v]
    if faltando:
        log.error(
            "Faltam no config.env: %s\nRode uma vez: python3 gerar_token.py",
            ", ".join(faltando),
        )
        sys.exit(1)

    creds = Credentials(
        token=None,
        refresh_token=refresh,
        client_id=client_id,
        client_secret=client_secret,
        token_uri=GMAIL_TOKEN_URI,
        scopes=GMAIL_SCOPES,
    )
    try:
        if not creds.valid or creds.expired:
            creds.refresh(Request())
    except Exception as e:
        log.error("Falha ao renovar token Gmail: %s", e)
        sys.exit(1)

    return build("gmail", "v1", credentials=creds)


def _valid_schema(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ValueError(f"DB_SCHEMA inválido: {name!r}")
    return name


def _require_db_config():
    missing = [k for k in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD") if not os.getenv(k)]
    if missing:
        log.error(
            "Variáveis ausentes no config.env: %s\n"
            "Preencha DB_HOST, DB_NAME, DB_USER e DB_PASSWORD em config.env.",
            ", ".join(missing),
        )
        sys.exit(1)
    _valid_schema(DB_SCHEMA)


_AIO_BODY_COLUMNS = (
    "instrumento", "tc", "recebedor", "municipio_beneficiado", "municipio", "uf",
    "data_assinatura", "data_retirada_suspensiva", "data_vigencia",
    "valor_investimento", "valor_repasse", "objeto",
    "programa_codigo", "programa_descricao", "programa", "acao_orcamentaria",
)


# =============================================================================
# 5. BANCO DE DADOS — PostgreSQL (tabela se_cgpac.aio_solicitacoes)
# =============================================================================

def get_db_connection():
    return psycopg2.connect(
        host=os.getenv("DB_HOST"),
        port=int(os.getenv("DB_PORT", 5432)),
        dbname=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        connect_timeout=10,
    )


def _insert_sql(schema: str, atualizar: bool = False) -> str:
    cols = (
        "instrumento", "tc", "recebedor", "municipio_beneficiado", "municipio", "uf",
        "data_assinatura", "data_retirada_suspensiva", "data_vigencia",
        "valor_investimento", "valor_repasse", "objeto",
        "programa_codigo", "programa_descricao", "programa", "acao_orcamentaria",
        "email_remetente", "email_assunto", "data_aio_recebido", "email_id",
    )
    col_list = ", ".join(cols)
    val_list = ", ".join(f"%({c})s" for c in cols)
    conflict = "DO NOTHING"
    if atualizar:
        upd = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != "email_id")
        conflict = f"DO UPDATE SET {upd}"
    return f"""
    INSERT INTO {schema}.aio_solicitacoes ({col_list})
    VALUES ({val_list})
    ON CONFLICT (email_id) {conflict}
    RETURNING id;
    """


def list_gmail_messages(service, query: str) -> list[dict]:
    messages: list[dict] = []
    page_token = None
    while True:
        kwargs = {"userId": "me", "q": query, "maxResults": 100}
        if page_token:
            kwargs["pageToken"] = page_token
        result = service.users().messages().list(**kwargs).execute(num_retries=GMAIL_RETRIES)
        messages.extend(result.get("messages", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return messages


def insert_aio(conn, record: dict, atualizar: bool = False) -> int | None:
    schema = _valid_schema(DB_SCHEMA)
    with conn.cursor() as cur:
        cur.execute(_insert_sql(schema, atualizar=atualizar), record)
        row = cur.fetchone()
        conn.commit()
        return row[0] if row else None


# =============================================================================
# 6. PIPELINE PRINCIPAL — busca Gmail, extrai, grava
# =============================================================================

# Filtro amplo de propósito: quem decide o que é pedido é o leitor_email, pelo texto.
QUERY = ('{{subject:AIO subject:"Autorização de Início" subject:"Autorização para Início" '
         'subject:"Início de Execução" subject:"Início do Objeto" subject:SIARG subject:SIDEX from:gepac}} '
         'newer_than:{dias}d')

SQL_SACI = """
select distinct on (trim(num_convenio)) trim(num_convenio), ltrim(trim(cod_operacao), '0'), trim(txt_municipio),
       trim(txt_uf), dsc_objeto_instrumento, vlr_investimento
  from se_saci.view_mat_carteira_investimento
 where trim(num_convenio) = any(%s)
 order by trim(num_convenio), (bln_carteira_ativa_mcid = 'SIM') desc
"""


def ler_gmail(service, dias):
    """Baixa os candidatos e devolve uma Leitura por e-mail (inclusive os anexados em lote)."""
    refs = list_gmail_messages(service, QUERY.format(dias=dias))
    log.info("Candidatos encontrados: %s", len(refs))
    leituras, erros = [], 0
    for ref in refs:
        try:
            raw = service.users().messages().get(userId="me", id=ref["id"], format="raw").execute(
                num_retries=GMAIL_RETRIES)["raw"]
            leituras += [interpretar(m) for m in abrir(base64.urlsafe_b64decode(raw + "=="), ref["id"])]
        except Exception as e:
            log.error("[%s] Erro ao ler: %s", ref["id"], e, exc_info=True)
            erros += 1
    return leituras, erros


def decidir(leituras, existentes, ids_existentes):
    """
    Separa o que entra no banco. existentes: {instrumento: [datas dos pedidos já gravados]}.
    Devolve (novos, avisos, contagem); avisos = casos que alguém precisa olhar.
    """
    dia = timedelta(days=1)
    exclusoes = [l for l in leituras if l.tipo == "EXCLUSAO" and l.instrumento]
    n = {"repetidos": 0, "complementos": 0, "excluidos": 0, "ignorados": 0}
    novos, avisos = [], []
    vistos = {k: list(v) for k, v in existentes.items()}
    ordem = {"PEDIDO": 0, "COMPLEMENTO": 1}
    for l in sorted(leituras, key=lambda l: (ordem.get(l.tipo, 2), l.data_pedido or datetime.max.replace(tzinfo=_TZ_BR))):
        if l.tipo not in ordem:
            n["ignorados"] += l.tipo == "OUTRO"
            continue
        if l.msg.id in ids_existentes:
            n["repetidos"] += 1
            continue
        datas = vistos.get(l.instrumento, [])
        if l.tipo == "COMPLEMENTO":
            # resposta a pendência: só vira registro se o pedido original nunca foi gravado
            n["complementos"] += 1
            if l.instrumento in vistos:
                continue
            if not l.campos.get("tc") or not l.data_pedido:
                avisos.append(f"{l.instrumento}: resposta a pendência de um pedido que não está no banco, sem os dados dele")
                continue
        else:
            if any(x.instrumento == l.instrumento and x.msg.data and l.msg.data
                   and timedelta(0) <= x.msg.data - l.msg.data <= dia for x in exclusoes):
                n["excluidos"] += 1
                avisos.append(f"{l.instrumento}: pedido de {l.msg.data:%d/%m/%Y %H:%M} anulado pela própria Caixa")
                continue
            if any(l.data_pedido and d and abs(l.data_pedido - d) <= dia for d in datas):
                n["repetidos"] += 1
                continue
        vistos.setdefault(l.instrumento, []).append(l.data_pedido)
        novos.append(l)
    anulados = {l.instrumento for l in exclusoes} & set(existentes)
    avisos += [f"{i}: a Caixa pediu para desconsiderar um pedido, e já há registro no banco" for i in sorted(anulados)]
    return novos, list(dict.fromkeys(avisos)), n


def completar_com_saci(conn, novos):
    """O formato do SIARG não traz objeto nem investimento; o nome do município vem sem acento."""
    if not novos:
        return
    with conn.cursor() as cur:
        cur.execute(SQL_SACI, ([l.instrumento for l in novos],))
        saci = {r[0]: r[1:] for r in cur.fetchall()}
    for l in novos:
        if l.instrumento not in saci:
            log.warning("[%s] Instrumento não encontrado no SACI: confira o número.", l.instrumento)
            continue
        oper, mun, uf, objeto, investimento = saci[l.instrumento]
        c = l.campos
        if oper and c.get("tc") and oper != c["tc"]:
            log.warning("[%s] Operação do e-mail (%s) difere da do SACI (%s).", l.instrumento, c["tc"], oper)
        if not c.get("municipio_beneficiado"):
            c["municipio"], c["uf"] = mun or c.get("municipio"), uf or c.get("uf")
        c["objeto"] = c.get("objeto") or objeto
        c["valor_investimento"] = c.get("valor_investimento") or investimento


def run_pipeline(dias: int = 2, dry_run: bool = False, atualizar: bool = False):
    log.info("=" * 60)
    log.info("PIPELINE AIO | dry_run=%s | dias=%s | schema=%s", dry_run, dias, DB_SCHEMA)
    log.info("=" * 60)
    _require_db_config()
    try:
        conn = get_db_connection()
    except Exception as e:
        log.error("Falha ao conectar ao PostgreSQL: %s", e)
        sys.exit(1)
    log.info("PostgreSQL conectado.")

    log.info("Conectando ao Gmail (refresh token)...")
    leituras, erros = ler_gmail(get_gmail_service(), dias)

    with conn.cursor() as cur:
        cur.execute(f"SELECT instrumento, data_aio_recebido, email_id FROM {_valid_schema(DB_SCHEMA)}.aio_solicitacoes")
        linhas = cur.fetchall()
    existentes = {}
    for instr, data, _ in linhas:
        existentes.setdefault(norm_instrumento(instr), []).append(data)
    novos, avisos, n = decidir(leituras, existentes, set() if atualizar else {x[2] for x in linhas})
    completar_com_saci(conn, novos)

    inseridos = 0
    for l in novos:
        record = {col: l.campos.get(col) for col in _AIO_BODY_COLUMNS}
        record.update(instrumento=l.instrumento, email_remetente=l.msg.remetente[:300],
                      email_assunto=l.msg.assunto[:500], data_aio_recebido=l.data_pedido, email_id=l.msg.id)
        log.info("[%s] %s | TC=%s | %s/%s | pedido em %s", l.instrumento, l.tipo, record["tc"],
                 record["municipio"], record["uf"], l.data_pedido and l.data_pedido.strftime("%d/%m/%Y %H:%M"))
        if dry_run:
            inseridos += 1
            continue
        try:
            if insert_aio(conn, record, atualizar=atualizar):
                inseridos += 1
            else:
                n["repetidos"] += 1
        except Exception as e:
            conn.rollback()
            log.error("[%s] Erro ao gravar: %s", l.instrumento, e, exc_info=True)
            erros += 1
    conn.close()

    for a in avisos:
        log.warning("REVISAR | %s", a)
    log.info("RESUMO | %s=%s | duplicatas=%s | respostas a pendência=%s | anulados pela Caixa=%s | descartados=%s | erros=%s",
             "entrariam" if dry_run else "inseridos", inseridos, n["repetidos"], n["complementos"], n["excluidos"],
             n["ignorados"], erros)


# =============================================================================
# 7. LINHA DE COMANDO
# =============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pipeline AIO — Gmail → PostgreSQL")
    parser.add_argument("--dry-run", action="store_true", help="Extrai sem gravar no banco.")
    parser.add_argument(
        "--dias",
        type=int,
        default=int(os.getenv("DIAS_RETROATIVOS", 2)),
        help="Dias retroativos para buscar emails (padrão: 2).",
    )
    parser.add_argument(
        "--atualizar",
        action="store_true",
        help="Atualiza registros existentes (mesmo email_id) com dados reprocessados.",
    )
    args = parser.parse_args()
    run_pipeline(
        dias=args.dias,
        dry_run=args.dry_run,
        atualizar=args.atualizar,
    )
