import json
import logging
import os
import time
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%d/%m/%Y %H:%M:%S",
)
log = logging.getLogger(__name__)

log.info("Iniciando sincronizacao de rastreio Omie -> Vnda...")

try:
    from utils.ConsultaOmie import listar_pedidos_com_rastreio
    from utils.EnviaVnda import enviar_rastreio, marcar_enviado_pela_tpl, ETAPAS_ENVIADO
    from utils.RastreioTPL import eh_url_tpl, consultar_eventos, evento_de_envio
    log.info("Modulos importados OK")
except Exception as e:
    log.error(f"Falha ao importar modulos: {e}")
    sys.exit(1)


def _order_code_da_vnda(pedido):
    """
    Descobre o order_code da Vnda a partir do pedido do Omie.
    O número do pedido da Vnda costuma estar no codigo_pedido_integracao.
    """
    return (
        pedido.get("codigo_pedido_integracao")
        or pedido.get("numero_pedido")
        or ""
    )


ARQUIVO_ESTADO = os.getenv("ARQUIVO_ESTADO", "estado_rastreio.json")

# Marcar "enviado" na Vnda pelo histórico da página de rastreio da TPL:
#   desligado | simular (só loga o que faria — padrão) | ativo
SHIP_TPL_MODO = (os.getenv("SHIP_TPL_MODO") or "simular").strip().lower()
# Cada pedido pendente é reconsultado na TPL no máximo a cada N minutos (página ~2,7 MB)
SHIP_TPL_INTERVALO_MIN = int(os.getenv("SHIP_TPL_INTERVALO_MIN") or 120)
# Limite de páginas TPL lidas por execução (as mais antigas primeiro)
SHIP_TPL_MAX_POR_RUN = int(os.getenv("SHIP_TPL_MAX_POR_RUN") or 150)


def _carregar_estado():
    try:
        with open(ARQUIVO_ESTADO, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        log.warning(f"Estado ilegível ({e}); começando do zero.")
        return {}


def _salvar_estado(estado):
    with open(ARQUIVO_ESTADO, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=0, sort_keys=True)


def sincronizar_rastreios():
    pedidos = listar_pedidos_com_rastreio()
    total = len(pedidos)
    log.info(f"Pedidos com rastreio a processar: {total}")

    estado = _carregar_estado()
    log.info(f"Estado carregado: {len(estado)} pedidos já sincronizados.")
    log.info(f"Envio pela TPL: modo={SHIP_TPL_MODO}, intervalo={SHIP_TPL_INTERVALO_MIN} min, "
             f"máx {SHIP_TPL_MAX_POR_RUN} páginas/execução.")
    novo_estado = {}
    agora = time.time()

    ok = falhas = sem_order_code = ja_sincronizados = 0
    candidatos_tpl = []

    for pedido in pedidos:
        order_code = str(_order_code_da_vnda(pedido)).strip()
        if not order_code:
            log.warning(f"Pedido {pedido.get('numero_pedido')} sem order_code Vnda. Pulando.")
            sem_order_code += 1
            continue

        etapa = pedido.get("etapa", "")
        url = pedido.get("url_rastreio", "")
        anterior = estado.get(order_code, {})
        registro = {
            "url": url, "etapa": etapa,
            "enviado": bool(anterior.get("enviado")),
            "tpl_checado": anterior.get("tpl_checado", 0),
        }
        novo_estado[order_code] = registro

        if anterior.get("url") == url and anterior.get("etapa") == etapa:
            ja_sincronizados += 1
            if etapa in ETAPAS_ENVIADO:
                registro["enviado"] = True  # /ship já foi chamado pela etapa do Omie
        else:
            log.info(
                f"Processando pedido Vnda {order_code} | "
                f"etapa={etapa} | "
                f"rastreio={pedido.get('codigo_rastreio') or url or '(sem URL)'}"
            )
            sucesso = enviar_rastreio(
                order_code,
                pedido.get("codigo_rastreio", ""),
                url,
                pedido.get("transportadora", ""),
                etapa,  # propaga etapa para controle do /ship
            )
            if sucesso:
                ok += 1
                if etapa in ETAPAS_ENVIADO:
                    registro["enviado"] = True  # /ship já foi chamado pela etapa do Omie
            else:
                falhas += 1
                # mantém a assinatura anterior para tentar de novo no próximo ciclo
                registro["url"], registro["etapa"] = anterior.get("url"), anterior.get("etapa")
                time.sleep(1)
                continue
            time.sleep(1)

        if (SHIP_TPL_MODO != "desligado" and not registro["enviado"] and eh_url_tpl(url)
                and agora - registro["tpl_checado"] >= SHIP_TPL_INTERVALO_MIN * 60):
            candidatos_tpl.append(order_code)

    # Pedidos com rastreio mas ainda não enviados: consulta o histórico da TPL
    candidatos_tpl.sort(key=lambda c: novo_estado[c]["tpl_checado"])
    tpl_lidos = tpl_enviados = tpl_simulados = tpl_falhas = 0
    for order_code in candidatos_tpl[:SHIP_TPL_MAX_POR_RUN]:
        registro = novo_estado[order_code]
        eventos = consultar_eventos(registro["url"])
        if eventos is None:
            tpl_falhas += 1
            continue
        tpl_lidos += 1
        registro["tpl_checado"] = int(time.time())
        sinal = evento_de_envio(eventos)
        if not sinal:
            continue
        if SHIP_TPL_MODO == "ativo":
            if marcar_enviado_pela_tpl(order_code, sinal, simular=False):
                registro["enviado"] = True
                tpl_enviados += 1
        else:
            marcar_enviado_pela_tpl(order_code, sinal, simular=True)
            tpl_simulados += 1
        time.sleep(1)

    # só guarda pedidos ainda na janela do Omie, para o arquivo não crescer sem limite
    _salvar_estado(novo_estado)

    log.info("=" * 60)
    log.info("RESUMO (Omie -> Vnda)")
    log.info(f"  Pedidos processados:     {total}")
    log.info(f"  Já sincronizados (pulo): {ja_sincronizados}")
    log.info(f"  Sucesso:                 {ok}")
    log.info(f"  Falhas:                  {falhas}")
    log.info(f"  Sem order_code Vnda:     {sem_order_code}")
    log.info(f"  TPL a consultar:         {len(candidatos_tpl)} (lidos {tpl_lidos}, falhas {tpl_falhas})")
    if SHIP_TPL_MODO == "ativo":
        log.info(f"  Marcados enviado (TPL):  {tpl_enviados}")
    else:
        log.info(f"  Enviados detectados (simulação, nada gravado): {tpl_simulados}")
    log.info("=" * 60)


if __name__ == "__main__":
    sincronizar_rastreios()
