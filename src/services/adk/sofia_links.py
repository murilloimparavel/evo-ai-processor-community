"""Prevent a previous checkout being appended to a new informational answer."""
import re

_OFFER = re.compile(
    r"https://(?:www\.)?centraldereservascaldas\.com(?:\.br)?/"
    r"(?:customer/pt/booking\?|apartamento/|pt/apartment/)[^\s<>\]*)]+", re.I,
)
_REQUEST = re.compile(
    r"\b(?:links?|url|site|checkout|cotaç[aã]o|cotacao|orçamento|disponibilidade|"
    r"reservar|fechar|pagamento|preços?|valores?|valor|diárias?)\b", re.I,
)
_ASK = re.compile(r"\b(?:envia|enviar|manda|mandar|mande|envie|passa|passar|quero|reenvie|reenviar|cadê|qual|abre|abrir)\b.{0,42}\b(?:link|site|url|checkout)\b",re.I)
_INFO = re.compile(r"enxoval|roupas? de cama|toalhas?|garagem|estacionamento|piscina|comodidades?|wi-?fi|inclu[ís]|permitid|animais|pets?\b", re.I)
_CAPTION = re.compile(
    r"^(?:aqui (?:está|vai)|segue|confira|acesse|link|checkout|para (?:acessar|reservar|conferir|consultar)|"
    r"se (?:quiser|desejar|preferir))\b", re.I,
)


def without_old_offer(context, message, reply):
    invocation = getattr(context, "invocation_id", None)
    if not invocation or not _OFFER.search(reply):
        return reply
    question = _OFFER.sub("", message)
    if _ASK.search(question) or not _INFO.search(question):
        return reply
    # A pasted URL is a reference. A fresh commercial request keeps its links.
    if _REQUEST.search(re.sub(r"\b(?:no link|sem reservar|na diária)\b", "", question, flags=re.I)):
        return reply

    history = set()
    details = False
    for event in reversed(context.session.events):
        if not event.content or getattr(event, "partial", False):
            continue
        for part in event.content.parts or []:
            if event.invocation_id == invocation:
                tool = part.function_response
                if tool and tool.name == "consultar_detalhes_acomodacao_crcn":
                    details = True
                if tool and tool.name in {"buscar_disponibilidade_crcn", "consultar_imovel_escolhido_crcn",
                                           "criar_cotacao_painel", "consultar_reserva_crcn"}:
                    return reply
            elif event.author not in {"user", "system", "human_agent"} and part.text and not part.thought:
                history.update(url.rstrip(".,;!") for url in _OFFER.findall(part.text))
    repeated = history.intersection(url.rstrip(".,;!") for url in _OFFER.findall(reply))
    if not details or not repeated:
        return reply

    lines = []
    for line in reply.splitlines():
        clean = _OFFER.sub(lambda m: "" if m[0].rstrip(".,;!") in repeated else m[0], line)
        if clean != line:
            caption = clean.strip(" *:.,[]()")
            if not caption or (_CAPTION.match(caption) and len(caption) < 160 and not _INFO.search(caption) and "https://" not in clean):
                if lines and _CAPTION.match(lines[-1].strip(" *")) and not _INFO.search(lines[-1]) and "https://" not in lines[-1]:
                    lines.pop()
                continue
        lines.append(clean)
    return "\n".join(lines).strip() or "Qual detalhe dessa acomodação você gostaria de confirmar?"


def detail_action(agent, message, actions):
    """Route a single unambiguous property question, once per invocation."""
    if any(getattr(p.function_call or p.function_response, "name", None) != "transfer_to_agent"
           for e in actions for p in e.content.parts or []):
        return None
    urls = _OFFER.findall(message)
    if len(urls) != 1 or len(re.findall(r"https?://", message, re.I)) != 1:
        return None
    match = re.fullmatch(r"https://(?:www\.)?centraldereservascaldas\.com(?:\.br)?/"
                         r"(?:apartamento|pt/apartment)/([A-Z0-9]{5})(?:[/?#][^\s]*)?", urls[0].rstrip(".,;!"))
    if not match or match[1].isdigit():
        return None
    question = _OFFER.sub("", message)
    if not _INFO.search(question) or _ASK.search(question):
        return None
    if re.search(r"human[oa]|atendente|equipe|pag|contrat|cheguei|hospedad|recebi|faltando|"
                 r"defeito|quebrad|funciona|voucher|reembolso|reserva existente|outr[oa] apart", question, re.I):
        return None
    if _REQUEST.search(re.sub(r"\b(?:no link|sem reservar|na diária)\b", "", question, flags=re.I)):
        return None
    if agent.name == "subagent_manutencao_crcn" and not actions:
        parent = getattr(agent, "parent_agent", None)
        if getattr(parent, "name", None) == "subagent_posvenda_crcn" and not agent.disallow_transfer_to_parent:
            return "transfer_to_agent", {"agent_name": parent.name}
    name = "consultar_detalhes_acomodacao_crcn"
    if any(getattr(tool, "name", None) == name for tool in agent.tools):
        return name, {"listingId": match[1]}
    return None
