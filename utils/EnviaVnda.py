import os, json, time, logging, requests
from dotenv import load_dotenv
load_dotenv()
log = logging.getLogger(__name__)

VNDA_BASE_URL  = os.getenv("VNDA_BASE_URL", "https://api.vnda.com.br")
VNDA_TOKEN     = os.getenv("VNDA_TOKEN")
VNDA_SHOP_HOST = os.getenv("VNDA_SHOP_HOST", "www.lenvieparfums.com")

# Etapas que indicam que a transportadora confirmou a coleta
ETAPAS_ENVIADO = {"70", "80"}


def _headers():
    return {
        "accept":        "application/json",
        "content-type":  "application/json",
        "authorization": f"Bearer {VNDA_TOKEN}",
        "x-shop-host":   VNDA_SHOP_HOST,
    }


def buscar_package_code(order_code, max_retries=3):
    pacote = buscar_pacote(order_code, max_retries)
    return pacote.get("code") if pacote else None


def buscar_pacote(order_code, max_retries=3):
    """
    Busca o primeiro pacote do pedido na Vnda (dict completo).
    Tenta primeiro GET /packages, depois GET /orders/{code} como fallback.
    """
    url = f"{VNDA_BASE_URL}/api/v2/orders/{order_code}/packages"
    for tentativa in range(1, max_retries + 1):
        try:
            resp = requests.get(url, headers=_headers(), timeout=30)
            if resp.status_code == 200:
                pacotes = resp.json()
                if isinstance(pacotes, list) and pacotes:
                    log.info(f"[{order_code}] Pacote encontrado via /packages: {pacotes[0].get('code')}")
                    return pacotes[0]
                break  # lista vazia — tenta fallback
            elif resp.status_code == 404:
                log.warning(f"[{order_code}] Pedido não encontrado na Vnda.")
                return None
            else:
                log.warning(f"[{order_code}] Erro {resp.status_code}: {resp.text[:100]}")
        except requests.exceptions.RequestException as e:
            log.warning(f"[{order_code}] Falha (tentativa {tentativa}): {e}")
        time.sleep(5)

    # Fallback via GET /orders/{order_code}
    log.info(f"[{order_code}] Tentando buscar pacote via GET /orders/{order_code}...")
    try:
        resp2 = requests.get(
            f"{VNDA_BASE_URL}/api/v2/orders/{order_code}",
            headers=_headers(), timeout=30)
        log.info(f"[{order_code}] GET order status={resp2.status_code} retorno={resp2.text[:300]}")
        if resp2.status_code == 200:
            pacotes = resp2.json().get("packages", [])
            if pacotes:
                log.info(f"[{order_code}] Pacote encontrado via /orders: {pacotes[0].get('code')}")
                return pacotes[0]
            log.warning(f"[{order_code}] Nenhum pacote no pedido.")
    except requests.exceptions.RequestException as e:
        log.warning(f"[{order_code}] Erro fallback: {e}")

    return None


def rastreios_na_vnda(order_code, package_code, max_retries=3):
    """
    Lista os códigos de rastreio já gravados no pacote (apenas leitura).
    Retorna None se não for possível confirmar — nesse caso o chamador NÃO deve gravar,
    senão um timeout vira rastreio duplicado.
    """
    url = f"{VNDA_BASE_URL}/api/v2/orders/{order_code}/packages/{package_code}/trackings"
    for tentativa in range(1, max_retries + 1):
        try:
            resp = requests.get(url, headers=_headers(), timeout=30)
            log.info(f"[{order_code}] GET trackings status={resp.status_code} retorno={resp.text[:200]}")
            if resp.status_code == 200:
                trackings = resp.json()
                if not isinstance(trackings, list):
                    return []
                return [
                    (t.get("tracking_code") or t.get("code") or "").strip()
                    for t in trackings
                    if t.get("tracking_code") or t.get("code")
                ]
            log.warning(f"[{order_code}] GET trackings {resp.status_code} (tentativa {tentativa})")
        except requests.exceptions.RequestException as e:
            log.warning(f"[{order_code}] Erro ao verificar rastreio (tentativa {tentativa}): {e}")
        time.sleep(5 * tentativa)
    return None


def marcar_como_enviado(order_code, package_code):
    """
    PATCH /ship — muda status do pedido na Vnda e dispara e-mail ao cliente.
    Só deve ser chamado quando a transportadora confirmou a coleta (etapa 70/80).
    """
    endpoint = f"{VNDA_BASE_URL}/api/v2/orders/{order_code}/packages/{package_code}/ship"
    try:
        resp = requests.patch(endpoint, headers=_headers(), timeout=30)
        log.info(f"[{order_code}] PATCH ship status={resp.status_code}")
        if resp.status_code == 204:
            log.info(f"[{order_code}] ✅ Pacote marcado como enviado.")
            return True
        log.warning(f"[{order_code}] ⚠️ ship retornou {resp.status_code}: {resp.text[:200]}")
        return False
    except requests.exceptions.RequestException as e:
        log.warning(f"[{order_code}] Erro ao chamar ship: {e}")
        return False


def marcar_enviado_pela_tpl(order_code, sinal, simular=True):
    """
    Marca o pacote como enviado na Vnda a partir do evento de envio lido na página da TPL.
    Retorna True quando o pacote está (ou já estava) enviado; em simulação, nunca grava.
    """
    data, evento = sinal
    pacote = buscar_pacote(order_code)
    if not pacote:
        return False
    ja_enviado = pacote.get("shipped_at")
    if simular:
        log.info(f"[{order_code}] [SIMULAÇÃO] TPL '{evento}' em {data} — marcaria como enviado. "
                 f"Pacote {pacote.get('code')}: shipped_at={ja_enviado!r}, campos={sorted(pacote)}")
        return False
    if ja_enviado:
        log.info(f"[{order_code}] Pacote já consta como enviado na Vnda ({ja_enviado}) — não chama /ship.")
        return True
    log.info(f"[{order_code}] TPL '{evento}' em {data} — acionando /ship.")
    return marcar_como_enviado(order_code, pacote.get("code"))


def incluir_rastreio(order_code, package_code, codigo, url="", company=""):
    """
    POST tracking na Vnda.
    Não aciona /ship — quem decide isso é enviar_rastreio() com base na etapa.
    """
    endpoint = f"{VNDA_BASE_URL}/api/v2/orders/{order_code}/packages/{package_code}/trackings"
    body = {"code": codigo}
    if url:     body["url"]     = url
    if company: body["company"] = company

    log.info(f"[{order_code}] POST trackings")
    log.info(f"[{order_code}]   URL: {endpoint}")
    log.info(f"[{order_code}]   Body: {json.dumps(body)}")

    try:
        resp = requests.post(endpoint, headers=_headers(), data=json.dumps(body), timeout=30)
        log.info(f"[{order_code}]   Status: {resp.status_code}")
        log.info(f"[{order_code}]   Retorno: {resp.text[:300]}")
        if resp.status_code in (200, 201):
            log.info(f"[{order_code}] ✅ Rastreio incluído com sucesso!")
            return True
        log.warning(f"[{order_code}] ❌ Falha {resp.status_code}: {resp.text[:200]}")
        return False
    except requests.exceptions.RequestException as e:
        log.warning(f"[{order_code}] Erro: {e}")
        return False


def enviar_rastreio(order_code, codigo_rastreio, url_rastreio="", transportadora="", etapa=""):
    """
    Orquestra o envio de rastreio e a marcação de enviado na Vnda.

    Regras:
    - Etapa 60: registra rastreio (se tiver URL e ainda não registrou), NÃO marca como enviado.
    - Etapa 70/80: registra rastreio (se ainda não tem) E marca como enviado via /ship.
    - Se já tem rastreio e etapa subiu pra 70/80: só chama /ship.
    - Se etapa 70/80 mas sem URL ainda: marca como enviado mesmo assim.
    """
    codigo = codigo_rastreio or url_rastreio
    deve_marcar_enviado = etapa in ETAPAS_ENVIADO

    package_code = buscar_package_code(order_code)
    if not package_code:
        return False

    existentes = rastreios_na_vnda(order_code, package_code)
    if existentes is None:
        log.warning(f"[{order_code}] Não foi possível consultar os rastreios na Vnda — "
                    f"não grava agora para não duplicar; tenta no próximo ciclo.")
        return False

    tem_rastreio = bool(existentes)
    if tem_rastreio:
        if codigo and codigo.strip() in existentes:
            log.info(f"[{order_code}] Mesma URL já gravada na Vnda — não regrava.")
        else:
            log.warning(f"[{order_code}] Vnda já tem outro rastreio ({', '.join(existentes)}); "
                        f"Omie tem {codigo or '(vazio)'} — mantido o da Vnda, não sobrescreve.")

    if not tem_rastreio:
        if codigo:
            sucesso = incluir_rastreio(order_code, package_code, codigo, url_rastreio, transportadora)
            if not sucesso:
                return False
            log.info(f"[{order_code}] Rastreio registrado (etapa {etapa}).")
        else:
            # Sem URL ainda — se a coleta já foi confirmada, marca enviado assim mesmo
            if deve_marcar_enviado:
                log.info(f"[{order_code}] Etapa {etapa} sem URL de rastreio — marcando como enviado.")
                return marcar_como_enviado(order_code, package_code)
            else:
                log.info(f"[{order_code}] Sem URL de rastreio (etapa {etapa}). Aguardando TPL.")
                return False

    # Aciona /ship somente se a coleta foi confirmada (etapa 70/80)
    if deve_marcar_enviado:
        log.info(f"[{order_code}] Etapa {etapa} — acionando /ship.")
        return marcar_como_enviado(order_code, package_code)
    else:
        log.info(f"[{order_code}] Etapa {etapa} — rastreio OK, aguardando coleta para /ship.")
        return True
