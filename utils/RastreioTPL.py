"""
Lê o histórico público da página de rastreio da TPL (oms.tpl.com.br/tracking/...)
para saber se o pedido já saiu do armazém — sem depender da TPL mover a etapa no Omie.

A URL de rastreio existe desde a integração do pedido (dias antes da coleta), então
ter URL NÃO significa enviado. O sinal de envio é um evento no histórico:
- "Embarque Confirmado" (evento da própria TPL, aparece para Loggi, Correios e demais)
- ou eventos de transportadora que só existem depois da coleta (postado, em trânsito,
  saiu para entrega, entregue...), caso a TPL não registre o embarque.
"""
import re, html, time, logging, unicodedata
import requests

log = logging.getLogger(__name__)

PREFIXO_TPL = "oms.tpl.com.br/tracking/"
MARCADOR_HISTORICO = "HISTORICO DE ATUALIZA"

# Comparados com o texto normalizado (sem acento, maiúsculo, só ASCII).
# Eventos de armazém ("pronto para a coleta", "solicitação de coleta enviada",
# "volume preparado"...) NÃO entram: acontecem antes do pacote sair.
SINAIS_ENVIO = [
    r"EMBARQUE CONFIRMADO",
    r"COLETA DO PACOTE FOI FEITA",
    r"OBJETO POSTADO",
    r"EM TRA?NSITO",
    r"TRANSFERE?NCIA",
    r"SAIU PARA ENTREGA",
    r"ENTREGUE",
    r"DESTINO FINAL",
]
_RE_SINAL = re.compile("|".join(SINAIS_ENVIO))
_RE_DATA = re.compile(r"\d\d/\d\d/\d{4} \d\d:\d\d")


def eh_url_tpl(url):
    return bool(url) and PREFIXO_TPL in url


def _normalizar(texto):
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return sem_acento.upper()


def extrair_eventos(pagina_html):
    """Lista de (data_hora, evento) do histórico, do mais recente para o mais antigo."""
    inicio = pagina_html.find(MARCADOR_HISTORICO)
    if inicio < 0:
        return []
    trecho = pagina_html[inicio:inicio + 300_000]
    texto = html.unescape(re.sub(r"<[^>]+>", "\n", trecho))
    linhas = [l.strip() for l in texto.splitlines() if l.strip()]
    return [(a, b) for a, b in zip(linhas, linhas[1:]) if _RE_DATA.fullmatch(a)]


def evento_de_envio(eventos):
    """Primeiro evento (mais antigo) que indica que o pacote saiu, ou None."""
    for data, evento in reversed(eventos):
        if _RE_SINAL.search(_normalizar(evento)):
            return data, evento
    return None


def consultar_eventos(url, max_retries=2):
    """Retorna a lista de eventos, ou None se não foi possível ler a página."""
    for tentativa in range(1, max_retries + 1):
        try:
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
            if resp.status_code == 200:
                pagina = resp.content.decode("utf-8", "replace")
                if MARCADOR_HISTORICO not in pagina:
                    log.warning(f"Página TPL sem histórico: {url}")
                    return None
                return extrair_eventos(pagina)
            log.warning(f"TPL {resp.status_code} em {url} (tentativa {tentativa})")
        except requests.exceptions.RequestException as e:
            log.warning(f"Falha ao ler TPL {url} (tentativa {tentativa}): {e}")
        time.sleep(5 * tentativa)
    return None
