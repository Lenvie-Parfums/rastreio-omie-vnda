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
        {chave: id_tpl} com todos os números pelos quais o pedido pode ser achado:
        número na loja, número no ERP e número do pedido na TPL.
        """
        data = _post("get/ordererp", {"auth": self.auth, "status": 2,
                                      "begin": data_inicio, "end": data_fim}, timeout=120)
        if not data or data.get("code") not in (200, None) or not isinstance(data.get("list"), list):
            log.warning(f"API TPL: get/ordererp sem lista (code={(data or {}).get('code')}).")
            return {}, []
        lista = data["list"]
        indice = {}
        for item in lista:
            id_tpl = item.get("id")
            if not id_tpl:
                continue
            erp = item.get("erp") or {}
            for chave in (erp.get("numeroloja"), erp.get("numeropedido"), item.get("order")):
                chave = _texto(chave)
                if chave:
                    indice.setdefault(chave, id_tpl)
        log.info(f"API TPL: {len(lista)} pedidos no período {data_inicio}–{data_fim}.")
        return indice, lista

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
        return {
            "url": _texto(envio.get("trackerurl")),
            "status": status,
            "status_msg": _texto(pedido.get("message")),
            "embarque": embarque,
            "transportadora": _texto(envio.get("nick")),
            "enviado": bool(embarque) or status in CODIGOS_ENVIADO,
        }
