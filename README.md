# Fermin Crypto Bot — Mercado Bitcoin

O serviço monitora BTC-BRL, ETH-BRL e LTC-BRL. O modo padrão é somente leitura. O endpoint /health mostra o estado do monitor e execution_status, sem chaves, identificadores de conta ou saldo.

## Conta e ativação

No Railway, use variáveis privadas MB_API_ID (identificador da chave de API do MB) e MB_API_SECRET (segredo). Mantenha MB_LIVE_ENABLED=false. Ative MB_CHECK_ACCOUNT=true e aplique o deploy para uma consulta única a contas e saldos. ACCOUNT_READ_VERIFIED confirma leitura. Se a chave listar várias contas, informe MB_ACCOUNT_ID. A verificação de leitura não testa permissão de negociação. Use chave sem saques.

Configure OTHER_COST_PER_TRADE_BRL com o custo adicional em reais por ciclo completo de compra e venda, incluindo a parcela de hospedagem. Sem esse valor o monitor não indica uma entrada. O sinal pressupõe valorização de 3% e manutenção do livro observado. A taxa de mercado adotada é de 0,70% por lado. Confira a tarifa efetiva antes de operar.

MB_LIVE_ENABLED=true autoriza o envio automático de ordens quando os requisitos forem atendidos. Aplique somente por decisão do titular. Uma posição por vez, banca inicial de R$ 20, até R$ 5 por compra e 25% do patrimônio da estratégia. Saídas a mercado por alvo de 3%, stop de 1,5% e trava diária de 3% sobre patrimônio no primeiro ciclo do dia UTC. Preço e execução dependem da corretora. Desligar o processo interrompe o acompanhamento de posições.

## Estado persistente

Mantenha uma réplica e o volume /data. O livro de operações do MB usa mb-live.sqlite, separado do simulador e da Binance. Não troque a conta ou remova o volume durante a operação. Cada intenção é registrada antes do POST. A confirmação compara a ordem com a variação dos saldos; operações manuais simultâneas podem exigir revisão. CHECK_ORDER_RECEIPT significa que um envio não teve confirmação inequívoca: confira a ordem na corretora, não tente reenviá-la. Resíduos abaixo do mínimo podem exigir tratamento manual.

O módulo histórico da Binance não é iniciado pelo serviço MB.
