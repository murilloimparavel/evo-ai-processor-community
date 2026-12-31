# Sofia e a separação entre eventos internos e mensagens públicas

A fila é confirmada pelo CRM. Um texto gerado pelo modelo não concede atendimento humano. O contrato atual do CRM para a fila compartilhada exige estado aberto sem atendente nem equipe. O processador não altera as regras de atribuição nem conclui conversas.

## Fluxo

1. Agentes CRCN subordinados a um LLM não recebem exit_loop. Agentes de loop explícitos mantêm a configuração própria. O pós-venda principal já excluía essa ferramenta.
2. O callback do ADK preserva chamadas e resultados de ferramentas sem comentários misturados. Uma confirmação de fila só vale na execução atual.
3. Na falta de confirmação da escrita, o processador faz uma consulta. Exige o mesmo identificador, estado aberto, campos de atribuição explicitamente nulos e marcador sofia_queue_since. Não repete o POST. Sem prova, registra sofia.queue_unverified e não promete transferência.
4. O fluxo CRCN de streaming usa a mesma execução do fluxo normal e emite apenas a resposta final. Isso adia o primeiro texto até a conclusão. A memória complementar recebe a resposta final uma vez por execução elegível. O histórico técnico do ADK continua separado e pode conter ferramentas.
5. O filtro textual é uma defesa complementar. Paráfrases inéditas podem escapar. O tratamento de voucher sem consulta confirmada reconhece alguns códigos na mensagem atual, sem comprovar o conteúdo de uma reserva. Não há garantia de reconhecimento de todo código do histórico.

## Validação local

75 testes direcionados do processador e 26 exemplos Rails passaram. Na suíte unitária Python ampliada, 307 passaram e um foi pulado. A importação de generic_exception_handler impede a coleta de test_exception_handlers.py. Sem esse arquivo, falha a captura de log em test_processor_event_uses_only_hashed_batch_reference. Ambas as falhas foram reproduzidas separadamente no commit anterior b663124.

Antes da promoção, testar com o modelo configurado e destinatário controlado. Conferir reabertura após humano, voucher com código em turno anterior, fila sem atribuição, perda de confirmação, resposta única e ausência de texto interno no canal. Não reprocessar conversas reais nesta validação.

## S1 local em 31/12/2026

Base 5fd734b. Para transferir, use somente a ferramenta vinculada ao contato e à conversa do turno. Um pedido inequívoco em Booking ou Datas pode subir uma vez ao agente pai autorizado. Um pedido negado, hipotético ou condicional não aciona essa rota direta. O retorno de sucesso da fila requer abertura sem atendente e sem equipe. O CRM valida a identidade na operação atômica e normalmente devolve apenas esses três campos. Uma identidade conflitante na resposta exige releitura. Uma escrita com resultado incerto nunca é repetida pelo processador.

Na indisponibilidade transitória de leitura, preserve o sinal de recuperação para o CRM. O aviso de horário comercial não confirma entrada na fila. O trabalho posterior só pode atuar se as condições do CRM continuarem válidas. Erros de autenticação, recusa e conflito de identidade não autorizam assumir a conversa.

Para liberar o link de cadastro, o cliente confirma a pergunta gerada com os dados da consulta anterior. A tolerância de dez minutos continua em vigor. A reserva precisa estar apta, paga e com datas e URL válidas. As respostas afirmativas podem incluir o pedido de link. Pergunta, negativa, mudança de reserva ou intervenção humana interrompem esse caminho. A consulta de unidade continua exigindo imóvel, datas, ocupação, preço e URL consistentes. Uma recuperação sem ferramentas não tem autorização para criar links.

Verificação local com Python e dependências do processador instaladas, usando dados sintéticos e CRM simulado.

```sh
PYTHONPATH=. python -m pytest -q tests/unit/test_sofia_*.py tests/unit/test_transfer_handoff_contract.py tests/unit/test_agent_reply_extraction.py
```

Na consulta por unidade, o nome curto só corresponde quando o título do anúncio comprova o mesmo nome e número, com uma única opção compatível. Se faltar o preço, o link validado serve apenas para consulta solicitada, com aviso explícito de que preço e disponibilidade ainda dependem de confirmação. Valores inválidos, datas diferentes, divergência de hóspedes ou URL inesperada bloqueiam a oferta.
