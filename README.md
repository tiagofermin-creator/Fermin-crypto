# Fermin Crypto Bot
O Docker inicia live.py, um serviço Binance Spot para pares em BRL. /health informa o estado. WAITING_FOR_ACTIVATION indica que o processo está disponível e não envia ordens. A versão local em bot.py permanece um simulador separado.
 
## Operação
Use uma réplica, um volume persistente em /data e mantenha a mesma conta e o mesmo volume entre implantações. O registro live.sqlite controla apenas as compras feitas pelo robô. O orçamento parte de R$ 100, com uma posição de até R$ 25. O alvo é +3% e o stop é -1,5% em relação ao preço médio de compra. Uma queda de 3% sobre o patrimônio de abertura do dia UTC bloqueia novas compras e solicita a saída da posição. O patrimônio de abertura é observado no primeiro ciclo do dia. As saídas são ordens a mercado disparadas pelo processo, sujeitas a indisponibilidade, intervalo entre consultas, taxas e variação do preço.
 
## Ativação pelo titular
Nas variáveis privadas do serviço, configure BINANCE_API_KEY e BINANCE_API_SECRET de uma chave HMAC Spot sem saque. Desative o pagamento de taxas em BNB para este fluxo. Ative LIVE_TRADING_ENABLED=true somente após conferir os parâmetros e as permissões. Salvar e implantar com a chave e a ativação presentes permite ordens reais automaticamente. Para parar, desative a variável e reimplante. A parada deixa posições existentes sob responsabilidade do titular. Nunca coloque valores secretos no GitHub.
 
## Reconciliação
Cada intenção é salva antes do envio. Após timeout ou reinício, o robô consulta a ordem pelo identificador original e reconcilia os preenchimentos. Uma intenção cujo recebimento pela Binance não pode ser confirmado bloqueia novas ordens. Confira ordens, taxas, saldo e registro persistente antes de qualquer intervenção. Resíduos abaixo do mínimo negociável podem permanecer na carteira. O serviço não oferece garantia de preço de saída ou de limite máximo de perda.
