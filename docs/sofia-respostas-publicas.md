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
