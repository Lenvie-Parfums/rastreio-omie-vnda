"""
Confere o endereço de entrega dos pedidos da Vnda contra o que está no Omie e avisa no Slack.

Por que existe: a integração Vnda -> Omie grava o endereço só no CADASTRO do cliente. Quando o
mesmo cliente faz pedidos para endereços diferentes, a nota pode sair com o endereço de outro pedido.

  - pedido ainda sem nota  -> compara com o cadastro do cliente (dá para corrigir antes de faturar)
  - pedido com nota        -> compara com o destinatário da NF-e (segurar a expedição)

Somente leitura: não altera nada no Omie nem na Vnda.
O repositório é público: o log traz só códigos e contagens, NUNCA endereço ou nome.
"""
import datetime
import html
import json
import logging
import os
import re
import sys
import time

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%d/%m/%Y %H:%M:%S")
log = logging.getLogger(__name__)

from utils.ConsultaOmie import APP_KEY, APP_SECRET, DATA_FIM, DATA_INICIO, _buscar_pagina
from utils.EnviaVnda import VNDA_BASE_URL, _headers
from utils.Enderecos import comparar

OMIE_URL = "https://app.omie.com.br/api/v1/"
ARQUIVO_ESTADO = os.getenv("ARQUIVO_ESTADO_ENDERECOS", "estado_enderecos.json")
# simular (padrão): só registra no log quantos avisaria | ativo: envia ao Slack
MODO = (os.getenv("ALERTA_ENDERECO_MODO") or "simular").strip().lower()
WEBHOOK = (os.getenv("SLACK_WEBHOOK_ENDERECOS") or "").strip()
ETAPAS = ["10", "20", "50", "60", "70"]
CODIGO_VNDA = re.compile(r"[0-9A-F]{10}")  # marketplace (S-..., 2000...) não existe na Vnda
DIAS_ESTADO = 30


class FalhaConsulta(Exception):
    pass


def _omie(caminho, metodo, parametros, tentativas=5):
    corpo = {"call": metodo, "app_key": APP_KEY, "app_secret": APP_SECRET, "param": [parametros]}
    erro = ""
    for t in range(1, tentativas + 1):
        try:
            dados = requests.post(OMIE_URL + caminho + "/", json=corpo, timeout=60).json()
        except (requests.exceptions.RequestException, ValueError) as e:
            erro = type(e).__name__
            time.sleep(5 * t)
            continue
        erro = dados.get("faultstring") or ""
        if not erro:
            return dados
        if "Não existem registros" in erro:
            return {}
        if "MISUSE" in erro or "bloqueada" in erro:
            log.error("Omie bloqueou a chave por consumo. Encerrando sem insistir.")
            sys.exit(1)
        espera = re.search(r"Aguarde (\d+)", erro)
        time.sleep(int(espera.group(1)) + 2 if espera else 5 * t)
    raise FalhaConsulta(f"{metodo}: {erro[:100]}")


def endereco_vnda(codigo, tentativas=3):
    """Endereço de entrega do pedido na Vnda, ou None se o pedido não existe lá."""
    url = f"{VNDA_BASE_URL}/api/v2/orders/{codigo}/shipping_address"
    erro = ""
    for t in range(1, tentativas + 1):
        try:
            r = requests.get(url, headers=_headers(), timeout=30)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                e = r.json()
                if not e.get("zip"):
                    raise FalhaConsulta("Vnda: endereço sem CEP")
                return {"cep": e.get("zip"), "rua": e.get("street_name"),
                        "numero": e.get("street_number"), "complemento": e.get("complement")}
            erro = f"HTTP {r.status_code}"
        except (requests.exceptions.RequestException, ValueError) as e:
            erro = type(e).__name__
        time.sleep(3 * t)
    raise FalhaConsulta(f"Vnda: {erro}")


def endereco_nota(id_nf):
    xml = html.unescape(str(_omie("produtos/dfedocs", "ObterNfe", {"nIdNfe": id_nf}).get("cXmlNfe") or ""))
    # se a nota trouxer local de entrega próprio, é ele que vale
    bloco = (re.search(r"<entrega>(.*?)</entrega>", xml, re.S)
             or re.search(r"<enderDest>(.*?)</enderDest>", xml, re.S))
    if not bloco:
        raise FalhaConsulta("nota sem XML disponível")
    c = {k: html.unescape(v) for k, v in re.findall(r"<(\w+)>([^<]*)</\1>", bloco.group(1))}
    return {"cep": c.get("CEP"), "rua": c.get("xLgr"), "numero": c.get("nro"),
            "complemento": c.get("xCpl"), "cidade": f"{c.get('xMun', '')}/{c.get('UF', '')}"}


def endereco_cadastro(id_cliente):
    c = _omie("geral/clientes", "ConsultarCliente", {"codigo_cliente_omie": id_cliente})
    if not c.get("cep"):
        raise FalhaConsulta("cadastro sem CEP")
    return {"cep": c.get("cep"), "rua": c.get("endereco"), "numero": c.get("endereco_numero"),
            "complemento": c.get("complemento"), "cidade": str(c.get("cidade") or "")}


def endereco_do_pedido(pedido):
    """Local de entrega informado no próprio pedido (é o que a Olist deve passar a enviar)."""
    od = (pedido.get("informacoes_adicionais") or {}).get("outros_detalhes") or {}
    if not od.get("cCEPOd"):
        return None
    return {"cep": od.get("cCEPOd"), "rua": od.get("cEnderecoOd"), "numero": od.get("cNumeroOd"),
            "complemento": od.get("cComplementoOd"),
            "cidade": f"{od.get('cCidadeOd', '')}/{od.get('cEstadoOd', '')}"}


def listar_pedidos():
    pedidos = {}
    for etapa in ETAPAS:
        pagina = total = 1
        while pagina <= total:
            dados = _buscar_pagina(etapa, pagina)
            if dados is None:
                raise FalhaConsulta(f"listagem da etapa {etapa} incompleta")
            total = dados.get("total_de_paginas", 1) or 1
            for p in dados.get("pedido_venda_produto", []):
                cab, info = p.get("cabecalho") or {}, p.get("infoCadastro") or {}
                codigo = (cab.get("codigo_pedido_integracao") or "").strip()
                if (CODIGO_VNDA.fullmatch(codigo) and info.get("cancelado") != "S"
                        and info.get("devolvido") != "S"):
                    pedidos[codigo] = {
                        "id": str(cab.get("codigo_pedido")), "cliente": cab.get("codigo_cliente"),
                        "numero": str(cab.get("numero_pedido") or "").lstrip("0"),
                        "data_faturamento": info.get("dFat") or "", "entrega": endereco_do_pedido(p)}
            pagina += 1
            time.sleep(0.5)
    return pedidos


def listar_notas():
    """{id do pedido: (id da nota, número da nota)}: fica a nota válida mais recente."""
    notas, pagina, total = {}, 1, 1
    while pagina <= total:
        d = _omie("produtos/nfconsultar", "ListarNF", {
            "pagina": pagina, "registros_por_pagina": 100, "apenas_importado_api": "N",
            "dEmiInicial": DATA_INICIO, "dEmiFinal": DATA_FIM, "tpNF": "1"})
        total = d.get("total_de_paginas", 1) or 1
        for n in d.get("nfCadastro", []):
            ide, compl = n.get("ide") or {}, n.get("compl") or {}
            if ide.get("dCan") or ide.get("dInut") or not compl.get("nIdNF"):
                continue
            chave = str(compl.get("nIdPedido"))
            if chave not in notas or compl["nIdNF"] > notas[chave][0]:
                notas[chave] = (compl["nIdNF"], str(ide.get("nNF") or "").lstrip("0"))
        pagina += 1
        time.sleep(0.5)
    return notas


def _cep_fmt(valor):
    d = re.sub(r"\D", "", str(valor or "")).zfill(8)
    return f"{d[:5]}-{d[5:]}"


def montar_mensagem(casos):
    def linha(c):
        nota = f" · NF {c['nota']}" if c["nota"] else ""
        certo, errado = _cep_fmt(c["vnda"]["cep"]), _cep_fmt(c["omie"]["cep"])
        if c["tipo"] == "complemento":
            detalhe = "complemento diferente do pedido"
        elif certo == errado:
            detalhe = "mesmo CEP, rua ou número diferente"
        else:
            detalhe = f"CEP do pedido {certo}, no Omie {errado} ({c['omie']['cidade']})"
        return f"• *{c['numero']}* ({c['codigo']}){nota}: {detalhe}"

    grupos = (
        ("*SEM NOTA: corrigir ANTES de faturar*", [c for c in casos if not c["nota"]]),
        ("*NOTA COM ENDEREÇO ERRADO: SEGURAR a expedição*",
         [c for c in casos if c["nota"] and c["tipo"] == "endereco"]),
        ("*NOTA COM COMPLEMENTO ERRADO: conferir*",
         [c for c in casos if c["nota"] and c["tipo"] == "complemento"]),
    )
    partes = [f":rotating_light: *Endereço de entrega: {len(casos)} pedido(s) pra conferir*"]
    for titulo, lista in grupos:
        if lista:
            partes.append(titulo + "\n" + "\n".join(linha(c) for c in sorted(lista, key=lambda x: x["numero"])))
    partes.append("O endereço CERTO é o da Vnda.")
    return "\n\n".join(partes)


def enviar_slack(texto):
    try:
        r = requests.post(WEBHOOK, json={"text": texto}, timeout=30)
        if r.status_code == 200:
            return True
        log.error(f"Slack recusou o aviso: HTTP {r.status_code}")
    except requests.exceptions.RequestException as e:
        # só o tipo: a mensagem do erro traz a URL do webhook, que é secreta
        log.error(f"Falha ao enviar ao Slack: {type(e).__name__}")
    return False


def _faturado_antes_do_periodo(data):
    """Pedido antigo alterado agora: a nota é de antes do período, não falta nota."""
    try:
        formato = "%d/%m/%Y"
        return datetime.datetime.strptime(data, formato) < datetime.datetime.strptime(DATA_INICIO, formato)
    except ValueError:
        return False


def _carregar_estado():
    try:
        with open(ARQUIVO_ESTADO, encoding="utf-8") as f:
            estado = json.load(f)
    except (OSError, ValueError):
        return {}
    limite = (datetime.date.today() - datetime.timedelta(days=DIAS_ESTADO)).isoformat()
    return {k: v for k, v in estado.items() if v >= limite}


def main():
    if MODO == "ativo" and not WEBHOOK:
        log.error("ALERTA_ENDERECO_MODO=ativo, mas falta o secret SLACK_WEBHOOK_ENDERECOS.")
        return 1
    estado, hoje = _carregar_estado(), datetime.date.today().isoformat()
    log.info(f"Conferindo endereços de {DATA_INICIO} a {DATA_FIM} (modo {MODO})...")
    pedidos, notas = listar_pedidos(), listar_notas()

    casos, conferidos, falhas, fora_vnda = [], 0, 0, 0
    for codigo, p in pedidos.items():
        id_nf, numero_nf = notas.get(p["id"], (None, None))
        chave = f"nota:{id_nf}" if id_nf else f"cadastro:{codigo}"
        if chave in estado or (not id_nf and _faturado_antes_do_periodo(p["data_faturamento"])):
            continue
        try:
            vnda = endereco_vnda(codigo)
            if vnda is None:
                fora_vnda += 1
                continue
            omie = endereco_nota(id_nf) if id_nf else (p["entrega"] or endereco_cadastro(p["cliente"]))
        except FalhaConsulta as e:
            falhas += 1
            log.warning(f"[{codigo}] não conferido: {e}")
            continue
        conferidos += 1
        tipo = comparar(vnda, omie)
        if tipo:
            casos.append({"codigo": codigo, "numero": p["numero"], "nota": numero_nf, "tipo": tipo,
                          "vnda": vnda, "omie": omie, "chave": chave})
            log.info(f"[{codigo}] pedido {p['numero']} "
                     f"{'NF ' + numero_nf if numero_nf else 'sem nota'}: {tipo} diferente")
        elif id_nf:
            estado[chave] = hoje  # nota certa não muda; sem nota, o cadastro ainda pode mudar
        time.sleep(0.35)

    enviado = False
    if casos and MODO == "ativo":
        enviado = enviar_slack(montar_mensagem(casos))
        if enviado:
            estado.update({c["chave"]: hoje for c in casos})
    with open(ARQUIVO_ESTADO, "w", encoding="utf-8") as f:
        json.dump(estado, f)

    log.info(f"Pedidos no período: {len(pedidos)} | conferidos agora: {conferidos} | "
             f"com diferença: {len(casos)} | fora da Vnda: {fora_vnda} | falhas: {falhas}")
    if casos:
        log.info("Aviso enviado ao Slack." if enviado
                 else "Aviso NÃO enviado" + (" (modo simular)." if MODO != "ativo" else "."))
    # sai com erro para o GitHub avisar: aviso perdido ou conferência que não funcionou
    if (casos and MODO == "ativo" and not enviado) or falhas > max(3, conferidos):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FalhaConsulta as e:
        log.error(f"Conferência interrompida: {e}")
        sys.exit(1)
