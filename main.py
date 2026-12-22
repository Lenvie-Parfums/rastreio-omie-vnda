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
    from utils.ConsultaOmie import listar_pedidos_com_rastreio, DATA_INICIO, DATA_FIM
    from utils.EnviaVnda import enviar_rastreio, marcar_enviado_pela_tpl, ETAPAS_ENVIADO
    from utils.RastreioTPL import eh_url_tpl, consultar_eventos, evento_de_envio
    from utils.ApiTPL import SessaoTPL, _texto, _primeiro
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

# API REST da TPL (URL de rastreio + embarque sem depender do Omie):
#   desligado | simular (padrão: só loga) | ativo
TPL_API_MODO = (os.getenv("TPL_API_MODO") or "simular").strip().lower()
# Tempo máximo de processamento por run (min). Ao estourar, para, salva o progresso e
# deixa o resto para o próximo run — o job tem timeout e, se for cortado, nada é salvo.
TEMPO_MAX_MIN = int(os.getenv("TEMPO_MAX_MIN") or 35)
TPL_API_MAX_POR_RUN = int(os.getenv("TPL_API_MAX_POR_RUN") or 1500)  # o tempo máximo também limita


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


def _abrir_api_tpl():
    if TPL_API_MODO == "desligado":
        return None, {}
    sessao = SessaoTPL.abrir()
    if not sessao:
        return None, {}
    indice, lista = sessao.indice_pedidos(DATA_INICIO, DATA_FIM)
    if lista:
        exemplo = lista[0]
        log.info(f"API TPL: campos do pedido={sorted(exemplo)}; erp={sorted(exemplo.get('erp') or {})}; "
                 f"exemplo id={exemplo.get('id')!r} order={exemplo.get('order')!r} "
                 f"numeropedido={(exemplo.get('erp') or {}).get('numeropedido')!r} "
                 f"numeroloja={(exemplo.get('erp') or {}).get('numeroloja')!r}")
    return sessao, indice


def sincronizar_rastreios():
    pedidos = listar_pedidos_com_rastreio()
    total = len(pedidos)
    log.info(f"Pedidos a processar: {total}")

    estado = _carregar_estado()
    log.info(f"Estado carregado: {len(estado)} pedidos já sincronizados.")
    # Prioridade: pedidos ainda não enviados e consultados na TPL há mais tempo vêm primeiro.
    # Sem isso, o limite de consultas por run (TPL_API_MAX_POR_RUN) e o tempo máximo
    # gastam-se sempre nos mesmos pedidos do início da lista e os do fim nunca são vistos.
    def _prioridade(p):
        reg = estado.get(str(_order_code_da_vnda(p)).strip(), {})
        tem_url = bool(p.get("url_rastreio") or reg.get("url"))
        # sem URL primeiro (cliente sem link nenhum), depois não enviados, depois o mais antigo
        return (tem_url, bool(reg.get("enviado")), reg.get("tpl_checado", 0))
    pedidos.sort(key=_prioridade)
    log.info(f"Envio pela página TPL: modo={SHIP_TPL_MODO}, intervalo={SHIP_TPL_INTERVALO_MIN} min, "
             f"máx {SHIP_TPL_MAX_POR_RUN} páginas/execução. API TPL: modo={TPL_API_MODO}.")
    novo_estado = {}
    agora = time.time()

    ok = falhas = sem_order_code = ja_sincronizados = sem_url = 0
    candidatos_tpl = []
    api = {"casados": 0, "consultas": 0, "url_nova": 0, "url_diferente": 0,
           "enviados": 0, "simulados_url": 0, "simulados_envio": 0, "por_campo": {}, "rejeitados": 0,
           "cancelados": 0}

    sessao_tpl, indice_tpl = _abrir_api_tpl()
    if sessao_tpl:
        # diagnóstico: quantos nº do Omie existem como "order" na TPL (casar ainda confere a data)
        ordens_tpl = set(getattr(sessao_tpl, "numero_por_id", {}).values())
        coincid = sum(1 for p in pedidos if _texto(p.get("numero_pedido")) in ordens_tpl)
        log.info(f"API TPL: nº do Omie igual a algum 'order' da TPL: {coincid}/{len(pedidos)} (só diagnóstico).")

    interrompido = 0
    for i, pedido in enumerate(pedidos):
        if time.time() - agora > TEMPO_MAX_MIN * 60:
            # guarda o estado anterior dos que faltaram, para não perdê-lo
            for resto in pedidos[i:]:
                oc = str(_order_code_da_vnda(resto)).strip()
                if oc and oc in estado:
                    novo_estado.setdefault(oc, estado[oc])
            interrompido = total - i
            log.warning(f"Tempo máximo de {TEMPO_MAX_MIN} min atingido: {interrompido} pedidos "
                        f"ficam para o próximo run.")
            break
        order_code = str(_order_code_da_vnda(pedido)).strip()
        if not order_code:
            log.warning(f"Pedido {pedido.get('numero_pedido')} sem order_code Vnda. Pulando.")
            sem_order_code += 1
            continue

        etapa = pedido.get("etapa", "")
        anterior = estado.get(order_code, {})
        # sem rastreio no Omie, vale a URL que a sincronização já gravou na Vnda (vinda da TPL);
        # sem isso, pedido já resolvido aparecia como "Sem URL" no resumo
        url = pedido.get("url_rastreio", "") or anterior.get("url") or ""
        registro = {
            "url": url, "etapa": etapa,
            "enviado": bool(anterior.get("enviado")),
            "tpl_checado": anterior.get("tpl_checado", 0),
        }
        novo_estado[order_code] = registro

        # --- API TPL: URL de rastreio e embarque direto da TPL ---
        detalhe = None
        id_tpl, campo_tpl = (sessao_tpl.casar(indice_tpl, order_code, pedido.get("numero_pedido"),
                                               pedido.get("data_inclusao"), pedido.get("data_faturamento"))
                             if sessao_tpl else (None, None))
        if not id_tpl and campo_tpl:
            api["rejeitados"] += 1
            if api["rejeitados"] <= 3:
                item = getattr(sessao_tpl, "itens", {}).get(indice_tpl.get(("order", _texto(pedido.get("numero_pedido"))))) or {}
                log.info(f"[{order_code}] NÃO casado ({campo_tpl}): Omie nº {pedido.get('numero_pedido')!r} "
                         f"incluído {pedido.get('data_inclusao')!r}, faturado {pedido.get('data_faturamento')!r}, "
                         f"TPL insert {item.get('insert')!r}")
        if id_tpl:
            api["casados"] += 1
            api["por_campo"][campo_tpl] = api["por_campo"].get(campo_tpl, 0) + 1
            if api["casados"] <= 5 and sessao_tpl:
                item = getattr(sessao_tpl, "itens", {}).get(id_tpl) or {}
                erp = item.get("erp") or {}
                log.info(f"[{order_code}] casado na TPL por {campo_tpl}: Omie nº {pedido.get('numero_pedido')!r} "
                         f"incluído {pedido.get('data_inclusao')!r}, TPL order {item.get('order')!r} "
                         f"insert {item.get('insert')!r}, erp.numeroloja {erp.get('numeroloja')!r}, "
                         f"erp.numeropedido {erp.get('numeropedido')!r}, "
                         f"NF {(_primeiro(item.get('invoice')) or {}).get('number')!r}")
        precisa_api = (sessao_tpl and id_tpl and not registro["enviado"]
                       and agora - registro["tpl_checado"] >= SHIP_TPL_INTERVALO_MIN * 60)
        if precisa_api and api["consultas"] < TPL_API_MAX_POR_RUN:
            api["consultas"] += 1
            detalhe = sessao_tpl.detalhe(id_tpl)
            if detalhe:
                registro["tpl_checado"] = int(time.time())
            time.sleep(0.5)

        # sem consulta nesta execução (intervalo/limite), vale o cancelamento já visto antes
        cancelado = detalhe.get("cancelado") if detalhe else anterior.get("cancelado")
        if cancelado:
            # gravar o link dispararia e-mail de rastreio para quem cancelou
            registro["cancelado"] = True
            api["cancelados"] += 1
            registro["url"], registro["etapa"] = anterior.get("url"), anterior.get("etapa")
            if detalhe:
                log.info(f"[{order_code}] Cancelado na TPL (status {detalhe['status']} "
                         f"{detalhe['status_msg']!r}) — não grava link nem envio.")
            continue

        if detalhe and detalhe["url"]:
            if url and url != detalhe["url"]:
                api["url_diferente"] += 1
                log.warning(f"[{order_code}] URL no Omie difere da API TPL "
                            f"({url} x {detalhe['url']}) — mantida a do Omie.")
            elif not url:
                if TPL_API_MODO == "ativo":
                    url = detalhe["url"]
                    registro["url"] = url
                    api["url_nova"] += 1
                    log.info(f"[{order_code}] URL de rastreio obtida na API TPL (sem rastreio no Omie).")
                else:
                    api["simulados_url"] += 1
                    log.info(f"[{order_code}] [SIMULAÇÃO API TPL] gravaria URL {detalhe['url']} "
                             f"(TPL id {id_tpl}, status {detalhe['status']} {detalhe['status_msg']!r}, "
                             f"embarque {detalhe['embarque'] or '-'}, {detalhe['transportadora'] or '-'})")

        if not url and etapa not in ETAPAS_ENVIADO:
            sem_url += 1
            registro["url"] = anterior.get("url")
            if detalhe and detalhe["enviado"]:  # só em simulação chega aqui com sinal de envio
                api["simulados_envio"] += 1
                log.info(f"[{order_code}] [SIMULAÇÃO API TPL] marcaria como enviado "
                         f"(status {detalhe['status']} {detalhe['status_msg']!r}, "
                         f"embarque {detalhe['embarque'] or '-'})")
            continue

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

        # --- Enviado pela API TPL (embarque/status) ---
        if detalhe and detalhe["enviado"] and not registro["enviado"]:
            sinal = (detalhe["embarque"] or "-", f"API TPL status {detalhe['status']} {detalhe['status_msg']}")
            if TPL_API_MODO == "ativo":
                if marcar_enviado_pela_tpl(order_code, sinal, simular=False):
                    registro["enviado"] = True
                    api["enviados"] += 1
            else:
                api["simulados_envio"] += 1
                marcar_enviado_pela_tpl(order_code, sinal, simular=True)
            continue
        if detalhe:
            continue  # a API já respondeu por este pedido; não precisa ler a página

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
    log.info(f"  Pedidos processados:     {total - interrompido} de {total}")
    log.info(f"  Já sincronizados (pulo): {ja_sincronizados}")
    log.info(f"  Sucesso:                 {ok}")
    log.info(f"  Falhas:                  {falhas}")
    log.info(f"  Sem order_code Vnda:     {sem_order_code}")
    log.info(f"  Sem URL (Omie nem TPL):  {sem_url}")
    if sessao_tpl:
        log.info(f"  API TPL: casados {api['casados']}/{total} {api['por_campo']}, "
                 f"rejeitados por data {api['rejeitados']}, cancelados na TPL {api['cancelados']}, "
                 f"consultas {api['consultas']}, URL diferente do Omie {api['url_diferente']}")
        if TPL_API_MODO == "ativo":
            log.info(f"  API TPL: URLs novas {api['url_nova']}, marcados enviado {api['enviados']}")
        else:
            log.info(f"  API TPL (simulação, nada gravado): URLs que gravaria {api['simulados_url']}, "
                     f"enviados que marcaria {api['simulados_envio']}")
    log.info(f"  Página TPL a consultar:  {len(candidatos_tpl)} (lidos {tpl_lidos}, falhas {tpl_falhas})")
    if SHIP_TPL_MODO == "ativo":
        log.info(f"  Marcados enviado (TPL):  {tpl_enviados}")
    else:
        log.info(f"  Enviados detectados (simulação, nada gravado): {tpl_simulados}")
    log.info("=" * 60)


if __name__ == "__main__":
    sincronizar_rastreios()
