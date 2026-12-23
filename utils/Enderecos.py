"""Comparação do endereço de entrega da Vnda com o que está no Omie (nota ou cadastro)."""
import difflib
import re
import unicodedata

_TIPOS_RUA = {"r", "rua", "av", "avenida", "al", "alameda", "tv", "travessa", "rod", "rodovia",
              "est", "estr", "estrada", "pc", "pca", "praca", "lg", "largo"}
_COMPLEMENTO = {"apartamento": "ap", "apto": "ap", "apt": "ap", "bloco": "bl", "blc": "bl",
                "torre": "tr", "sala": "sl", "conjunto": "cj", "conj": "cj", "casa": "cs",
                "quadra": "qd", "lote": "lt", "andar": "and", "fundos": "fd"}
_SEM_NUMERO = {"", "sn", "snr", "semnumero"}
TAMANHO_MAX_NFE = 60  # xLgr e xCpl são cortados em 60 caracteres na NF-e


def _tokens(texto):
    texto = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    # separa letra de número: "apto101" e "apto 101" são iguais
    return re.findall(r"[a-z]+|\d+", texto)


def _cep(valor):
    return re.sub(r"\D", "", str(valor or "")).zfill(8)


def _numero(valor):
    n = "".join(_tokens(valor)).lstrip("0")
    return "" if n in _SEM_NUMERO else n


def _rua(valor):
    return "".join(t for t in _tokens(valor) if t not in _TIPOS_RUA)


def _complemento(valor):
    return "".join(_COMPLEMENTO.get(t, t) for t in _tokens(valor))


def _mesma_rua(a, b):
    a, b = _rua(a), _rua(b)
    if not a or not b or a.startswith(b) or b.startswith(a):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.75


def _mesmo_complemento(vnda, omie):
    a, b = _complemento(vnda), _complemento(omie)
    if a == b:
        return True
    # complemento longo chega cortado na nota
    return len(str(omie or "")) >= TAMANHO_MAX_NFE - 5 and bool(b) and a.startswith(b)


def comparar(vnda, omie):
    """
    Recebe dois dicts {cep, rua, numero, complemento} e devolve:
      None           -> iguais
      "endereco"     -> CEP, rua ou número diferentes (vai para outro lugar)
      "complemento"  -> mesmo lugar, complemento diferente
    """
    if (_cep(vnda.get("cep")) != _cep(omie.get("cep"))
            or _numero(vnda.get("numero")) != _numero(omie.get("numero"))
            or not _mesma_rua(vnda.get("rua"), omie.get("rua"))):
        return "endereco"
    if not _mesmo_complemento(vnda.get("complemento"), omie.get("complemento")):
        return "complemento"
    return None
