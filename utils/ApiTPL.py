"""
Cliente da API REST da TPL (https://oms.tpl.com.br/doc/read).

Usado para não depender de a TPL gravar o rastreio e a etapa no Omie:
- get/ordererp  → pedidos do período, com o número do pedido no ERP/loja → id interno TPL
- get/orderdetail → URL de rastreio (trackerurl), data do embarque e status macro

Regra da TPL: get/auth entrega UM token por hora por chave. Uma segunda chamada
dentro da hora devolve code 400 sem token — aí esta execução segue sem a API.
"""
import os, json, time, logging
import requests

log = logging.getLogger(__name__)

TPL_BASE_URL = os.getenv("TPL_BASE_URL") or "https://oms.tpl.com.br/api"
TPL_APIKEY   = os.getenv("TPL_APIKEY")
TPL_TOKEN    = os.getenv("TPL_TOKEN")
TPL_EMAIL    = os.getenv("TPL_EMAIL")
# Página pública de rastreio: https://oms.tpl.com.br/tracking/<cliente>/-/<nº do pedido na TPL>
# (o nº do pedido na TPL é o campo "order" do get/ordererp)
TPL_CLIENTE_RASTREIO = os.getenv("TPL_CLIENTE_RASTREIO") or "341"
URL_RASTREIO = "https://oms.tpl.com.br/tracking/{cliente}/-/{numero}"

# order.code (situação macro) que só existem depois que o pacote saiu da TPL
CODIGOS_ENVIADO = {60, 70, 75, 80, 90, 100, 110, 300, 400, 411, 500, 510,
                   1010, 1020, 1040, 1100, 10004}


def credenciais_ok():
    return all([TPL_APIKEY, TPL_TOKEN, TPL_EMAIL])


def _post(metodo, payload, timeout=60, tentativas=3):
    url = f"{TPL_BASE_URL}/{metodo}"
    for tentativa in range(1, tentativas + 1):
        try:
            resp = requests.post(url, headers={"Content-Type": "application/json"},
                                 data=json.dumps(payload), timeout=timeout)
            try:
                return resp.json()
            except ValueError:
                log.warning(f"TPL {metodo}: resposta não-JSON (HTTP {resp.status_code}, "
                            f"{len(resp.text or '')} bytes) (tentativa {tentativa})")
        except requests.exceptions.RequestException as e:
            log.warning(f"TPL {metodo}: falha de conexão (tentativa {tentativa}): {e}")
        time.sleep(5 * tentativa)
    return None


def _primeiro(valor):
    """A doc mostra alguns blocos ora como objeto, ora como lista de um objeto."""
    if isinstance(valor, list):
        return valor[0] if valor and isinstance(valor[0], dict) else {}
    return valor if isinstance(valor, dict) else {}


def _texto(valor):
    return str(valor).strip() if valor not in (None, "") else ""


class SessaoTPL:
    def __init__(self, auth):
        self.auth = auth
        self.numero_por_id = {}  # id interno TPL -> nº do pedido na TPL ("order")

    @classmethod
    def abrir(cls):
        """Retorna a sessão, ou None se não for possível autenticar agora."""
        if not credenciais_ok():
            log.info("API TPL: credenciais não configuradas (TPL_APIKEY/TPL_TOKEN/TPL_EMAIL).")
            return None
        data = _post("get/auth", {"apikey": TPL_APIKEY, "token": TPL_TOKEN, "email": TPL_EMAIL},
                     timeout=30, tentativas=2)
        data = data if isinstance(data, dict) else {}
        auth = data.get("auth") or data.get("token")
        if auth:
            log.info("API TPL: autenticado.")
            return cls(auth)
        code = data.get("code")
        if str(code) == "400":
            log.warning("API TPL: token desta chave já foi emitido na última hora "
                        "(outra execução ou outro sistema com a mesma chave) — seguindo sem a API.")
        else:
            # só nomes de campos e mensagens de status: nunca valores de credencial
            log.warning(f"API TPL: falha na autenticação (code={code!r}, campos={sorted(data)}, "
                        f"message={str(data.get('message') or data.get('msg') or '')[:120]!r}) "
                        f"— seguindo sem a API.")
        return None

    def indice_pedidos(self, data_inicio, data_fim):
        """
        Lista os pedidos do período e monta os índices de casamento.
        Casamento só pelos campos que vêm do ERP/loja (erp.numeroloja, erp.numeropedido).
        O "order" é o número do pedido NA TPL: é usado para montar a URL pública, nunca
        para casar com o Omie (os dois são sequenciais na mesma faixa e podem coincidir).
        """
        data = _post("get/ordererp", {"auth": self.auth, "status": 2,
                                      "begin": data_inicio, "end": data_fim}, timeout=120)
        if not data or data.get("code") not in (200, None) or not isinstance(data.get("list"), list):
            log.warning(f"API TPL: get/ordererp sem lista (code={(data or {}).get('code')}).")
            return {}, []
        lista = data["list"]
        self.itens = {}
        indice = {}
        preenchidos = {"numeroloja": 0, "numeropedido": 0}
        for item in lista:
            id_tpl = item.get("id")
            if not id_tpl:
                continue
            self.itens[id_tpl] = item
            if _texto(item.get("order")):
                self.numero_por_id[id_tpl] = _texto(item.get("order"))
            erp = item.get("erp") or {}
            for campo in ("numeroloja", "numeropedido"):
                chave = _texto(erp.get(campo))
                if chave:
                    preenchidos[campo] += 1
                    indice.setdefault((campo, chave), id_tpl)
        log.info(f"API TPL: {len(lista)} pedidos no período {data_inicio}–{data_fim} "
                 f"(com erp.numeroloja: {preenchidos['numeroloja']}, "
                 f"com erp.numeropedido: {preenchidos['numeropedido']}).")
        return indice, lista

    @staticmethod
    def casar(indice, order_code, numero_omie):
        """
        (id_tpl, campo) do pedido da TPL que corresponde ao pedido do Omie, ou (None, None).
        Código da Vnda → erp.numeroloja ou erp.numeropedido; nº do Omie → erp.numeropedido.
        """
        order_code, numero_omie = _texto(order_code), _texto(numero_omie)
        for campo, chave in (("numeroloja", order_code), ("numeropedido", order_code),
                             ("numeropedido", numero_omie)):
            if chave and (campo, chave) in indice:
                return indice[(campo, chave)], f"{campo}={'vnda' if chave == order_code else 'omie'}"
        return None, None

    def detalhe(self, id_tpl):
        """
        {"url", "status", "status_msg", "embarque", "transportadora", "enviado"} ou None.
        """
        data = _post("get/orderdetail", {"auth": self.auth, "order": {"id": id_tpl}})
        if not data or not isinstance(data.get("order"), dict):
            log.warning(f"API TPL: get/orderdetail {id_tpl} sem dados (code={(data or {}).get('code')}).")
            return None
        pedido = data["order"]
        envio = _primeiro(pedido.get("shippment"))
        eventos = _primeiro(pedido.get("internalevents"))
        try:
            status = int(pedido.get("code"))
        except (TypeError, ValueError):
            status = None
        embarque = _texto(eventos.get("dispatched"))
        url = _texto(envio.get("trackerurl"))
        if not url and self.numero_por_id.get(id_tpl):
            # a API não devolve trackerurl: monta a URL pública com o nº do pedido na TPL
            url = URL_RASTREIO.format(cliente=TPL_CLIENTE_RASTREIO, numero=self.numero_por_id[id_tpl])
        return {
            "url": url,
            "status": status,
            "status_msg": _texto(pedido.get("message")),
            "embarque": embarque,
            "transportadora": _texto(envio.get("nick")),
            # só o status macro decide: a data de embarque sozinha já apareceu em pedido
            # com status de armazém (ex.: 20), então não basta
            "enviado": status in CODIGOS_ENVIADO,
        }
